"""api.py's chat routes: what reaches the graph."""

from fastapi.testclient import TestClient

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
