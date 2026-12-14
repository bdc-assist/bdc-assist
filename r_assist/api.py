"""FastAPI wrapper: POST /chat runs the graph. Stateless — history comes from the client."""

import asyncio
import json
import logging
import time
from collections import deque
from contextlib import aclosing, asynccontextmanager
from typing import Literal

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import prompts
from .agent import build_agent, close_sessions, recheck
from .config import CORS_ORIGINS, LOG_LEVEL, MAX_RUNNING_CHATS, MAX_WAITING_CHATS, MCP_RETRY_SECONDS, get_llm
from .graph import build_graph, load_nodes, node_fields
from .prompts import load_predefined_responses


# generous caps (a pasted log fits; a pasted book doesn't): every message goes to the LLM, contextualize sends them all
MAX_CHARS = 20_000  # the input, and each chat_history message
MAX_HISTORY = 200  # chat_history messages kept, the last ones: the web client sends every earlier turn


class Message(BaseModel):
    role: Literal["user", "assistant"]  # "system" would inject a system message; another role fails the chat
    content: str = Field(max_length=MAX_CHARS)


class ChatRequest(BaseModel):
    input: str = Field(max_length=MAX_CHARS)
    chat_history: list[Message] = []
    # what the client sends back about itself, for config nodes (the web client: the forms it was offered); the
    # server is stateless, so this is the only memory they get beyond the chat history
    client_state: dict = {}

    @field_validator("chat_history")
    @classmethod
    def _recent(cls, history):
        # a long conversation goes on with its latest turns, not a 422 (the client can't trim it)
        return history[-MAX_HISTORY:]


class TitleRequest(BaseModel):
    chat_history: list[Message] = Field(min_length=1)

    @field_validator("chat_history")
    @classmethod
    def _recent(cls, history):
        return history[-MAX_HISTORY:]


class TitleResponse(BaseModel):
    title: str


class ChatResponse(BaseModel):
    model_config = ConfigDict(extra="allow")  # and the config nodes' fields, see final()
    answer: str
    blocked: str | None = None     # "input" (question refused) or "output" (answer rejected)
    topics: list[str] = []
    followups: list[str] = []
    sources: dict = {}             # {sources_key: [{title, link, type}]}, deduplicated (project.yaml)
    sources_md: str = ""           # the same as a markdown list
    kg: list = []                  # knowledge graphs attached to tool results, one per tool call
    mcp_errors: list[str] = []     # "server: error" per MCP server currently unavailable (retried)


log = logging.getLogger(__name__)


class Full(Exception):
    """No free chat slot and no place left in line."""


class Admission:
    """At most `running` chats at once; up to `waiting` more wait in line, first come first served, and
    hear their place in it; beyond that a chat is refused. Sized to the slowest backend: a chat let in
    beyond what that serves only waits there instead, where nobody can tell it how long. 0 running =
    no cap."""

    def __init__(self, running: int, waiting: int):
        self.running, self.waiting = running, waiting
        self.busy, self.line = 0, deque()
        self.avg = None  # moving average of the seconds a chat holds its slot: the wait estimate

    def full(self) -> bool:
        return bool(self.running) and self.busy >= self.running and len(self.line) >= self.waiting

    def eta(self, place: int) -> float | None:
        """Seconds until the chat at this place in line starts: a slot frees every avg/running seconds."""
        return None if self.avg is None else place * self.avg / self.running

    async def wait_turn(self):
        """Ends holding a slot (hand it back with release); until then, yields the place in line
        whenever it changes. Raises Full if the line is full: checked as it joins, with no await in
        between, so a burst of requests can't all pass a check made before any of them joined."""
        if not self.running:
            return
        if self.busy < self.running and not self.line:
            self.busy += 1
            return
        if len(self.line) >= self.waiting:
            raise Full
        turn = asyncio.get_running_loop().create_future()
        self.line.append(turn)
        try:
            shown = None
            while not turn.done():
                place = self.line.index(turn) + 1
                if place != shown:
                    shown = place
                    yield place
                await asyncio.wait({turn}, timeout=1)
        except BaseException:  # gave up waiting (client gone): leave the line, or pass on a slot just handed over
            if turn.done():
                self.release()
            else:
                self.line.remove(turn)
            raise

    def release(self, held: float | None = None):
        if not self.running:
            return
        if held is not None:
            self.avg = held if self.avg is None else 0.8 * self.avg + 0.2 * held
        if self.line:
            self.line.popleft().set_result(None)  # the slot passes straight to the next in line
        else:
            self.busy -= 1


def _busy():
    eta = admission.eta(admission.waiting + 1)  # about when the line's next place would start
    return HTTPException(503, "busy: every chat slot and place in line is taken; try again shortly",
                         headers={"Retry-After": str(round(eta or 30))})


async def in_turn(events):
    """The SSE lines of events, once a chat slot is free; until then, status events with the place in line."""
    try:
        async with aclosing(admission.wait_turn()) as places:
            async for place in places:
                eta = admission.eta(place)
                text = f"Busy: you're number {place} in line" + (f", about {eta:.0f} s" if eta else "")
                yield f"data: {json.dumps({'type': 'status', 'text': text})}\n\n"
    except Full:  # one of a burst that got past chat_stream's check: the 200 is sent, so say it here
        yield f"data: {json.dumps({'type': 'error', 'busy': True})}\n\n"
        return
    start = time.monotonic()
    try:
        async for event in events:
            yield event
    finally:
        admission.release(time.monotonic() - start)


graph = None
mcp_errors: list[str] = []  # from build_agent: startup, then each re-check
extra_fields: list[str] = []  # the config nodes' fields (project.yaml extra_nodes), returned with the answer
admission = Admission(MAX_RUNNING_CHATS, MAX_WAITING_CHATS)


async def retry_mcp(llm, predefined, nodes):
    """Rebuild the agent from whichever MCP servers answer, every MCP_RETRY_SECONDS or as soon as
    a tool call fails twice (recheck): a server that was down gets its tools back, one that went
    down mid-session is dropped and listed in mcp_errors, all without a restart. Each rebuild is
    swapped in, so graph and mcp_errors always agree; running requests keep the graph they had."""
    global graph, mcp_errors
    while True:
        try:
            await asyncio.wait_for(recheck.wait(), MCP_RETRY_SECONDS)
        except TimeoutError:
            pass
        recheck.clear()
        try:
            agent, tools, errors = await build_agent(llm)
        except Exception:  # e.g. mcp_servers.yaml edited into a broken state: keep what runs
            log.exception("MCP reload failed, keeping the current tools")
            continue
        back = {e.split(":")[0] for e in mcp_errors} - {e.split(":")[0] for e in errors}
        if back:
            # warning, not info: the default LOG_LEVEL must show the "unavailable" lines end
            log.warning("MCP server back, its tools loaded: %s", ", ".join(sorted(back)))
        graph, mcp_errors = build_graph(llm, agent, predefined, tools, nodes), errors


@asynccontextmanager
async def lifespan(app: FastAPI):
    global graph, mcp_errors, extra_fields
    llm, predefined, nodes = get_llm(), load_predefined_responses(), load_nodes()  # once: a rebuild can't fail on them
    extra_fields = check_extra_fields(node_fields(nodes))
    agent, tools, mcp_errors = await build_agent(llm)
    graph = build_graph(llm, agent, predefined, tools, nodes)
    retry = asyncio.create_task(retry_mcp(llm, predefined, nodes))
    yield
    retry.cancel()
    close_sessions()


# app loggers (e.g. MCP tool failures in agent.py) print alongside uvicorn's own lines
logging.basicConfig(level=LOG_LEVEL, format="%(levelname)s:     %(name)s: %(message)s")

app = FastAPI(title=prompts.PROJECT.get("assistant_name", "r-assist"), version="0.2.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=CORS_ORIGINS, allow_methods=["*"], allow_headers=["*"])


@app.get("/health")
async def health():
    return {"status": "ok", "mcp_errors": mcp_errors}


def check_extra_fields(names: list[str]) -> list[str]:
    """The config nodes' fields, if none is already in the response; startup fails otherwise."""
    if clash := sorted(set(names) & (set(ChatResponse.model_fields) | {"type"})):
        raise ValueError(f"project.yaml [extra_nodes]: fields {', '.join(clash)} are the response's own")
    return names


def final(state) -> dict:
    """What both chat endpoints return of the final state: ChatResponse's fields, then the config
    nodes' fields (None when no node set one)."""
    return {"answer": state.get("answer", ""), "blocked": state.get("blocked"),
            "topics": state.get("topics", []), "followups": state.get("followups", []),
            "sources": state.get("sources", {}), "sources_md": state.get("sources_md", ""),
            "kg": state.get("kg", []), "mcp_errors": mcp_errors,
            **{f: state.get(f) for f in extra_fields}}


async def stream_chat(graph, input: str, chat_history: list, client_state: dict | None = None):
    """SSE events, one JSON object each:
      {"type": "node", "node", "label"?}  a graph node started (progress); label: a config node's
                                  "label" in project.yaml, if any
      {"type": "status", "text"}  what the agent is doing (tool calls); before the run, if it waits
                                  for a slot (see Admission), its place in line
      {"type": "token", "text"}   one token of the agent's provisional answer
      {"type": "reset"}           new model turn — discard tokens so far
      {"type": "sources", sources, sources_md, kg}  the agent finished; its doc sources and graphs
      {"type": "done", answer, blocked, topics, followups, sources, sources_md, kg, mcp_errors, <the config nodes' fields>}
        final state — the done answer is authoritative (blocks, disclaimers, canned replies).
      {"type": "error"}           the run failed (details in the server log); last event, no done.
                                  "busy": true: never ran, the line was full (see in_turn)
    Custom-stream events come only from graph.py nodes, so guardrail/classifier
    LLM chatter never leaks."""
    state = {}
    try:
        async for mode, chunk in graph.astream(
            {"input": input, "chat_history": chat_history, "client_state": client_state or {}},
            stream_mode=["custom", "values"],
        ):
            if mode == "values":
                state = chunk
            elif isinstance(chunk, dict):
                yield f"data: {json.dumps(chunk)}\n\n"
    except Exception:
        # an LLM/gateway error or recursion limit mid-answer: say so, rather than cut the stream,
        # which a browser reports as a network error
        log.exception("chat run failed")
        yield f"data: {json.dumps({'type': 'error'})}\n\n"
        return
    yield f"data: {json.dumps({'type': 'done', **final(state)})}\n\n"


@app.post("/chat/stream")
async def chat_stream(req: ChatRequest):
    if admission.full():
        raise _busy()
    history = [(m.role, m.content) for m in req.chat_history]
    return StreamingResponse(in_turn(stream_chat(graph, req.input, history, req.client_state)),
                             media_type="text/event-stream")


@app.post("/chat", response_model=ChatResponse)
async def chat(req: ChatRequest) -> ChatResponse:
    try:
        async with aclosing(admission.wait_turn()) as places:
            async for _ in places:
                pass
    except Full:
        raise _busy()
    start = time.monotonic()
    try:
        state = await graph.ainvoke({
            "input": req.input,
            "chat_history": [(m.role, m.content) for m in req.chat_history],
            "client_state": req.client_state,
        })
    finally:
        admission.release(time.monotonic() - start)
    return ChatResponse(**final(state))


TITLE_BUDGET = 12_000  # characters of conversation sent for a title: a cost cap, not a model limit
TITLE_MAX = 60
TITLE_TIMEOUT = 20  # seconds; the client falls back to the first question, so a slow model isn't waited on
# titles at once: no chat slot (a title shouldn't queue behind a chat), but not unbounded either
title_slots = asyncio.Semaphore(8)


def title_conversation(history, budget: int = TITLE_BUDGET) -> str:
    """The conversation as text, trimmed to the budget: the first user question, then as many of the latest
    messages as fit (one that doesn't fit ends it)."""
    lines = [f"{role.capitalize()}: {text}" for role, text in history]
    first = next((i for i, (role, _) in enumerate(history) if role == "user"), 0)
    kept, used = {first}, min(len(lines[first]), budget)
    for i in range(len(lines) - 1, -1, -1):
        if i in kept:
            continue
        if used + len(lines[i]) + 2 > budget:
            break
        kept.add(i)
        used += len(lines[i]) + 2
    lines[first] = lines[first][:budget]  # a first question longer than the whole budget
    return "\n\n".join(lines[i] for i in sorted(kept))


def clean_title(raw: str) -> str:
    title = " ".join(raw.split()).strip(" \"'`“”‘’").rstrip(".")
    return title[:TITLE_MAX].rstrip(" .\"'")


@app.post("/title", response_model=TitleResponse)
async def title(req: TitleRequest) -> TitleResponse:
    # no admission slot: one short call with reasoning off, not a chat run
    if title_slots.locked():
        raise HTTPException(503, "title unavailable: busy; try again")
    prompt = prompts.TITLE_HUMAN.format(conversation=title_conversation([(m.role, m.content) for m in req.chat_history]))
    try:
        async with title_slots:
            reply = await asyncio.wait_for(get_llm(fast=True).ainvoke([("human", prompt)]), TITLE_TIMEOUT)
        text = clean_title(reply.text)
    except Exception:
        log.exception("title failed")  # never the conversation itself
        raise HTTPException(503, "title unavailable: the model failed; try again")
    if not text:
        raise HTTPException(503, "title unavailable: the model returned nothing")
    return TitleResponse(title=text)
