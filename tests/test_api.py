import asyncio

"""api.py's chat routes: what reaches the graph."""

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from r_assist import api
from r_assist.graph import BotState


class FakeGraph:
    def __init__(self):
        self.inputs = []

    async def ainvoke(self, state):
        self.inputs.append(state)
        return {"answer": "ok"}

    async def astream(self, state, stream_mode=None):
        self.inputs.append(state)
        yield "values", {"answer": "ok"}


def test_client_state_reaches_the_graph(monkeypatch):
    # what the client sends back about itself (the web client: the forms it was offered), for config nodes
    g = FakeGraph()
    monkeypatch.setattr(api, "graph", g)
    monkeypatch.setattr(api, "extra_fields", [], raising=False)
    monkeypatch.setattr(api, "mcp_errors", [], raising=False)
    state = {"offered_forms": [{"id": "get-help", "question": "Who fixes my login loop?"}]}
    c = TestClient(api.app)
    assert c.post("/chat", json={"input": "q", "chat_history": [], "client_state": state}).status_code == 200
    assert '"type": "done"' in c.post("/chat/stream", json={"input": "q", "client_state": state}).text
    assert [i["client_state"] for i in g.inputs] == [state, state]
    c.post("/chat", json={"input": "q"})
    assert g.inputs[-1]["client_state"] == {}  # an older client sends none
    assert "client_state" in BotState.__annotations__  # else the graph drops it before the nodes see it


def test_history_roles_and_sizes_are_checked(monkeypatch):
    # "system" would inject a system message, "tool" or another role fail the chat (a 500); an oversized input or
    # history message gets a 422 before any LLM call
    g = FakeGraph()
    monkeypatch.setattr(api, "graph", g)
    monkeypatch.setattr(api, "extra_fields", [], raising=False)
    monkeypatch.setattr(api, "mcp_errors", [], raising=False)
    c = TestClient(api.app)

    def post(input="q", history=()):
        return c.post("/chat", json={"input": input, "chat_history": list(history)}).status_code

    turn = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
    assert post(history=turn) == 200
    for role in ("system", "tool", "banana"):
        assert post(history=[{"role": role, "content": "x"}]) == 422, role
    assert post(input="x" * api.MAX_CHARS) == 200 and post(input="x" * (api.MAX_CHARS + 1)) == 422
    assert post(history=[{"role": "user", "content": "x" * (api.MAX_CHARS + 1)}]) == 422
    assert len(g.inputs) == 2  # only the accepted ones reached the graph


def test_a_long_history_keeps_its_last_messages(monkeypatch):
    # the web client sends the whole conversation: past MAX_HISTORY messages the chat goes on with the latest ones,
    # in order, on both routes, rather than a 422
    g = FakeGraph()
    monkeypatch.setattr(api, "graph", g)
    monkeypatch.setattr(api, "extra_fields", [], raising=False)
    monkeypatch.setattr(api, "mcp_errors", [], raising=False)
    c = TestClient(api.app)
    history = [{"role": ("user", "assistant")[n % 2], "content": f"m{n}"} for n in range(250)]
    assert c.post("/chat", json={"input": "q", "chat_history": history}).status_code == 200
    assert c.post("/chat/stream", json={"input": "q", "chat_history": history}).status_code == 200
    kept = [(m["role"], m["content"]) for m in history[-api.MAX_HISTORY:]]
    assert api.MAX_HISTORY == 200 and [i["chat_history"] for i in g.inputs] == [kept, kept]


class TitleLLM:
    def __init__(self, reply="x"):
        self.reply, self.prompts = reply, []

    async def ainvoke(self, messages):
        self.prompts.append(messages)
        if isinstance(self.reply, Exception):
            raise self.reply
        return AIMessage(content=self.reply)


def _title(monkeypatch, llm, history):
    monkeypatch.setattr(api, "get_llm", lambda fast=False: llm)
    return TestClient(api.app).post("/title", json={"chat_history": history})


def test_title_is_cleaned(monkeypatch):
    # quotes, a trailing period, stray whitespace and over-long output are fixed on the server
    turn = [{"role": "user", "content": "Why does login loop?"}]
    r = _title(monkeypatch, TitleLLM('  "Login   loop:\n who to contact."  '), turn)
    assert (r.status_code, r.json()) == (200, {"title": "Login loop: who to contact"})
    r = _title(monkeypatch, TitleLLM("word " * 30 + "."), turn)
    assert len(r.json()["title"]) <= 60 and r.json()["title"] == r.json()["title"].strip()


def test_title_needs_a_history(monkeypatch):
    llm = TitleLLM("t")
    assert _title(monkeypatch, llm, []).status_code == 422
    assert _title(monkeypatch, llm, [{"role": "system", "content": "x"}]).status_code == 422
    assert llm.prompts == []


def test_title_model_failure_is_a_503(monkeypatch):
    turn = [{"role": "user", "content": "q"}]
    r = _title(monkeypatch, TitleLLM(RuntimeError("gateway down")), turn)
    assert r.status_code == 503 and "gateway down" not in r.json()["detail"]
    assert _title(monkeypatch, TitleLLM('" "'), turn).status_code == 503  # nothing left after cleaning


def test_title_does_not_take_a_chat_slot(monkeypatch):
    monkeypatch.setattr(api, "admission", api.Admission(1, 0))
    api.admission.busy = 1  # a chat running, no line: /chat would get a 503
    assert _title(monkeypatch, TitleLLM("Ok"), [{"role": "user", "content": "q"}]).status_code == 200


def test_title_trim_keeps_the_first_question_and_the_latest():
    history = [("user", "FIRST")] + [("assistant" if n % 2 else "user", f"m{n:03}" + "x" * 996) for n in range(40)]
    text = api.title_conversation(history, budget=5000)
    assert text.startswith("User: FIRST") and "m039" in text and "m000" not in text
    assert text.index("m038") < text.index("m039")  # original order
    assert len(text) <= 5000 + len("User: FIRST") + 2
    short = [("user", "a"), ("assistant", "b")]
    assert api.title_conversation(short) == "User: a\n\nAssistant: b"
    assert len(api.title_conversation([("user", "x" * 20_000)], budget=100)) <= 100 + len("User: ")


class SlowLLM:
    async def ainvoke(self, messages):
        await asyncio.sleep(5)
        return AIMessage(content="too late")


def test_title_gives_up_on_a_hung_model(monkeypatch):
    # a provider that never answers must not hold the request (and a model call) open forever
    monkeypatch.setattr(api, "TITLE_TIMEOUT", 0.05)
    r = _title(monkeypatch, SlowLLM(), [{"role": "user", "content": "q"}])
    assert r.status_code == 503


def test_title_refuses_at_once_when_too_many_are_running(monkeypatch):
    # titles have their own small cap, so a flood can't run unbounded model calls next to the chats
    monkeypatch.setattr(api, "title_slots", asyncio.Semaphore(0))
    llm = TitleLLM("t")
    r = _title(monkeypatch, llm, [{"role": "user", "content": "q"}])
    assert r.status_code == 503 and llm.prompts == []
