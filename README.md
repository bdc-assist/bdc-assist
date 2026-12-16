# r-assist

A template for an agentic chat system. An agent answers from your docs and tools over MCP,
and a LangGraph workflow around it keeps its behavior within your policy and guidelines:
input and output guardrails, canned answers and disclaimers for scripted topics, and
follow-up suggestions. Everything project-specific lives in four yaml files under `config/`
(`examples/bdc/` configures it for NHLBI BioData Catalyst, `examples/fastapi/` for the FastAPI docs).

Sibling repos: **r-doc-mcp** (the doc search MCP server) and **r-doc-builder** (builds its content).

## Architecture

![r-assist workflow](docs/workflow_general.png)

General purpose: each slot holds a placeholder for nodes of a config's own (`before_agent_nodes`,
`after_agent_nodes`, `after_finish_nodes`; see "nodes of your own" below), and the optional steps are
on. [docs/workflow_general_detailed.png](docs/workflow_general_detailed.png) also draws inside
`main_agent`: the agent's own `model ⇄ tools` loop and the MCP servers its tools call (the template's
`r_doc_mcp`, and a placeholder for more). The BDC config, with its own nodes and servers:
[docs/workflow_bdc.png](docs/workflow_bdc.png) and
[docs/workflow_bdc_detailed.png](docs/workflow_bdc_detailed.png). Green (not in workflow_bdc.png):
what the config alone defines, its own nodes and MCP servers. Their mermaid source, renderable,
is in [docs/workflow.md](docs/workflow.md). Redraw all five with `uv run python docs/draw_workflow.py`
(the pictures are rendered by mermaid.ink). Not drawn: deepagents'
middleware hooks, per-call tool wrappers (one retry, stand-ins for a server that is down), admission
and the MCP re-check loop in `api.py`.

- `contextualize` rewrites follow-ups into standalone questions using `chat_history` (no LLM call
  without history)
- `input_guardrail` yes/no LLM check of the raw message against the policy checklist in
  `config/prompts.yaml` (on-topic only, no jailbreaks/abuse/etc.); blocked → canned refusal. When
  `contextualize` rewrote the message, the rewrite (what the agent answers) is checked too, side by side
  (one more LLM call): after a refusal, "do it anyway" can be rewritten into the refused request
- `classify` sends flag-r topics straight to a canned response; flag-a topics get a disclaimer appended after the answer
- `input_guardrail` and `classify` run side by side, one LLM round trip instead of two (about 1.6 s
  off every chat); `gate` joins them, and a blocked input gets the refusal whatever `classify` matched.
  A provider content filter that rejects `contextualize` or `classify` (e.g. on a jailbreak) is left to
  the guardrail, whose check is filtered too, to report as a block
- `main_agent` calls tools on the MCP servers in `mcp_servers.yaml` (MCP over HTTP; BDC: docs, Dug,
  publications)
- `output_guardrail` self-checks the answer against the question; a hard block like the input
  guardrail (a "No" or a provider content filter, on the check or on the agent's own call → canned reject reply, `blocked: "output"`, no
  disclaimers, follow-ups or `after_finish` steps; drawn as `finish`'s "done or blocked" edge)
- `suggest_followups` decides if follow-up questions would help and suggests as many as
  `followups` in `config/project.yaml` (default 3; list of strings in the `followups` response
  field; skipped on refusals/canned answers, dropped on rejects). Optional: `followups: 0` leaves the step out
- nodes of your own (optional): `project.yaml`'s `extra_nodes` maps a slot to its nodes, each a
  factory in `<config dir>/nodes.py` with its settings under its name:

  ```yaml
  extra_nodes:
    before_agent:
      detect_language:                  # a function in nodes.py
        label: Checking your language…  # what a web client shows while it runs
        fields: [user_lang]             # state fields of its own
        min_words: 3                    # anything else is the node's own
  ```

  A factory is `(llm, tools, settings) -> async node(state)` (returning a state update) or `None`
  for no step; `settings` is its mapping above (`{}` if none). Slots: `before_agent` (in order, between `gate` and `main_agent`,
  on a regular question only; e.g. rewrite `question`, which is what the agent gets; one that
  returns an `answer` ends the chat with it, like a canned answer: no agent, output check,
  follow-ups or disclaimers, and `sources` `{}` unless it returns its own),
  `after_agent` (side by side with the two above; each returns only the `fields` it lists: any
  other key could clash with a step beside it, so it is logged and dropped. Two `after_agent` nodes
  listing one field, or one listing a field the workflow already has, fail at startup) and `after_finish` (in order, after `finish` on an answer that passed, before
  `append_disclaimer`; e.g. reshape `answer`, or add to `sources` what an `after_agent` node
  found). A node that raises
  is logged and skipped, and so is one taking longer than its slot's `node_timeout` (a mapping of
  slot to seconds, 30 for a slot not set); an unknown slot, a name missing from `nodes.py`, or
  settings that aren't a mapping fail at startup. Several nodes in a slot all go under its one key
  (`after_agent`'s then run side by side): a key written twice in a config YAML fails at startup,
  rather than YAML's silent last-one-wins. `label` goes with the node's start event (a step
  without one gets the client's own text, or its name); `builtin_nodes` labels the built-in steps
  the same way, e.g. `builtin_nodes: {main_agent: {label: Thinking…}}`. A field in a node's `fields` (e.g.
  `user_lang`, set by one node and read by a later one) is passed along to your later nodes and
  returned with the answer (`null` if no node set it, and an `after_agent` node's on a rejected
  answer); a state field the response leaves out, e.g.
  `question`, can be listed too. A field a node returns that is neither in some node's `fields` nor
  the workflow's own is logged and dropped
- BDC's extra nodes (`examples/bdc/nodes.py`): `related_work` (`after_agent`; runs only when the tool its `tool`
  setting names is loaded: `search_publications`) finds related papers, asked for or not, and decides twice. Search: the LLM
  picks 1 to 3 search terms from the question and answer, or "- none" when papers wouldn't help
  (BDC: questions about using BDC itself; `related_keywords_human` in prompts.yaml), and the tool
  is called with `{"keywords": [...]}`. Show: the LLM sees the found titles, numbered, and keeps
  those that clearly fit, best first, or none (`related_filter_human`); up to 3, none the answer
  already cites, go in its field `related` (the attached sources of the tool's result). `done` and
  `/chat` return it beside `sources`, not in it: the answer isn't based on them (`null` if none were
  found, and on a rejected answer). A failure or an 8 s timeout means no papers
  (logged as a warning); a server down at startup (its stand-in loaded) means no `related_work`
  step until it is back, and a `tool` not among the tools is logged as a warning.
  `form_offer` (`after_agent`) offers a BDC site form for the web client to prefill in its side panel
  (bdc-side-panel, a service of its own): the forms are bdc-side-panel's `GET /tools`, at its
  `side_panel_url` setting (or `SIDE_PANEL_URL`). One form at most: a form whose page the answer links in its
  text is offered with no LLM call; when it links or cites several (a search about one form brings back all
  of them), one LLM call (`form_offer_pick_human`) picks the one the question is about; when it cites none, or
  one only among its sources (retrieved, not linked: a login problem can bring back Contact BDC's page), one
  LLM call (`form_offer_human`) names the form the user explicitly needs, usually none. A form offered
  before in the conversation (the web client sends them back as `client_state.offered_forms`,
  `[{id, question}]`) is offered again only when one more LLM call (`form_offer_again_human`) says the user
  needs it for a new request, not for one it was offered for (it gets the last 3 such questions, each cut to
  300 characters). Its field `form_offer` is `{question, forms: [{id, title, url}]}`, the question being the
  contextualized one the side panel drafts from (`null` with no offer, on a rejected answer, and while
  bdc-side-panel is down: a 3 s timeout, logged as a warning).
- `output_guardrail`, `suggest_followups` and the `after_agent` nodes run side by side; `finish` joins them
- `append_disclaimer` appends the flag-a disclaimers to an answer that passed (only when a flag-a
  topic matched). Optional: `append_disclaimer: false` leaves the step out (the texts stay in the
  state's `disclaimers` for an `after_finish` node of your own)

All guardrail/classifier checks use the single completion LLM.

```
r_assist/config.py   env-driven get_llm(), same var names as r-doc-mcp/r-doc-builder
r_assist/prompts.py  loads config/*.yaml, fills the ${project} placeholders and dynamic pieces
r_assist/graph.py    the LangGraph workflow
r_assist/agent.py    deep agent + MCP client (servers listed in config/mcp_servers.yaml)
r_assist/api.py      FastAPI: POST /chat, POST /chat/stream, POST /title, GET /health
config/project.yaml              name, short_name, assistant_name — fills the placeholders below
config/prompts.yaml              all prompt texts but the per-server tool guidance, a ${placeholder} template (editable without touching code)
config/predefined_responses.yaml topic → {response, flag: r|a, link}
config/mcp_servers.yaml          MCP servers the agent calls and how to use each one's tools (add a block per extra tool server)
<config dir>/interceptors.py     optional: tool-call interceptors, named per server in mcp_servers.yaml
<config dir>/nodes.py            optional: extra workflow nodes, named in project.yaml's extra_nodes
examples/bdc/                    the four files as used for NHLBI BioData Catalyst, plus interceptors.py (Dug knowledge graphs), nodes.py (related_work, form_offer),
                                 sample_questions.yaml, sample_responses.md (what the API returned for them) and
                                 sample_mcp_responses.md (the raw MCP tool results behind those answers)
examples/fastapi/                the four files for a FastAPI docs bot (the doc server only, no interceptors),
                                 plus sample_questions.yaml
```

## Setup

```bash
uv sync
cp .env.example .env    # fill the completion provider + key
```

Optional: CORS_ORIGINS (comma-separated browser origins, default *) and API_PORT (default 8010, read by the demo scripts and notebook).
Also optional: COMPLETION_TEMPERATURE (default 0), COMPLETION_REASONING_EFFORT (unset for
non-reasoning models like gpt-4o-mini, which reject it; `none`/`low`/`medium`/`high` for reasoning models like
gpt-6-luna; above `none` the temperature is not sent and calls go through the Responses API, the only one where
gpt-6-luna calls tools while reasoning), LOG_LEVEL (default WARNING), MCP_RETRY_SECONDS (default 300, at least 5: how often
unavailable MCP servers are retried and live ones re-checked), and — for the demo scripts — DOC_MCP_DIR (default ../bdc-doc-mcp), SIDE_PANEL_DIR (default
../bdc-side-panel) and START_TIMEOUT (default 30 seconds per service).

Optional, Microsoft Decision-1: `USE_DECISION_MODEL=true` has it make the yes/no and pick-one decisions in
place of the chat model: `input_guardrail` (one yes/no per rule in `prompts.yaml`'s
`decision_input_guardrail`, any yes blocks), `classify` (one pick among the topics and "other", so a
question gets at most one topic), `output_guardrail` (`decision_output_guardrail`, a no rejects), and the
BDC example's `related_work` (whether to search, and a yes/no per paper found; the chat model still writes
the search terms). A yes is a probability above 0.5. The chat model still rewrites follow-ups, answers and
suggests follow-ups. Default `false`: the chat model decides everything, as before. `DECISION_MODEL` is the
Azure deployment (default `Decision-1`), `DECISION_URL` the resource (default: the host of `COMPLETION_URL`
or `OPENAI_BASE_URL`); its key is the Azure one. A `decision_*` question missing from `prompts.yaml` fails
startup; the input rules exist twice (for the chat model and for Decision-1), so keep them in step.

## Run

Start the model endpoints first; the scripts don't: the embedding endpoint in r-doc-mcp's `.env`
(default local Ollama: `ollama serve`) and the completion endpoint in this `.env` (nothing to start
for hosted OpenAI). Neither is checked at startup — a missing one fails at the first chat.

Everything at once (doc MCP server, artie-mcp when `<CONFIG_DIR>/mcp_servers.yaml` lists `artie_mcp`,
bdc-side-panel when `SIDE_PANEL_DIR` is checked out, and r-assist; Ctrl-C stops what it started):

```bash
./demo_services.sh       # Linux / Git Bash
.\demo_services.ps1      # PowerShell (powershell -ExecutionPolicy Bypass -File .\demo_services.ps1 if blocked)
```

Or by hand:

```bash
# 1. doc MCP server, port 8001
cd ../bdc-doc-mcp && uv run python -m r_doc_mcp.mcp_server --http

# 2. artie-mcp, port 8002 (only for a config that lists artie_mcp, e.g. examples/bdc)
cd ../artie-mcp && uv run python -m artie_mcp.server --http

# 3. r-assist, port API_PORT (default 8010)
uv run uvicorn r_assist.api:app --port "${API_PORT:-8010}"
```

Minimal browser UI for `/chat/stream` (see [API](#api)), rendering the answer and sources as markdown and warning about unavailable MCP servers: open `tests/ui/demo.html` (point it at another server
with `?api=http://host:port`). `tests/ui/kg_demo.html` asks one question and draws the answer's `kg` graphs, a tab per
tool call, coloured by category (hover a node for its details), with the same MCP warning. To try it without any real services:
`uv run python tests/_stub_stream_server.py` serves a fake slow agent on :8011.

### Container image

CI builds `ghcr.io/bdc-assist/bdc-assist:sha-<commit>` on every push to `main` (`.github/workflows/ci.yml`).
It runs `uvicorn r_assist.api:app` on `$PORT` (default `8000`) as UID `10001`; health: `GET /health`.
The config folders ship in the image and `CONFIG_DIR` picks one (default `config/`; the BDC bot:
`/app/examples/bdc`). To change what a deployment runs:

- **Addresses:** `<SERVER>_URL` env vars replace that server's `url` in `mcp_servers.yaml`;
  `SIDE_PANEL_URL` replaces the BDC bot's `side_panel_url` in `project.yaml`.
- **Server list:** mount your own `mcp_servers.yaml` over the image's copy (it carries each server's tool
  `prompt:` too).
- **A different assistant** made only of YAML (like `examples/fastapi`): mount its folder and point
  `CONFIG_DIR` at it.

Python files (`nodes.py`, `interceptors.py`) only ever come from the image, so they are scanned and signed.

A merge whose PR title is `feat:`, `fix:` or breaking (`!`) is also released: tag `vX.Y.Z`, a GitHub Release,
image tags `X.Y.Z` / `X.Y` on the same digest, and the Helm chart in `chart/` (on the bdc-assist/ci `common`
chart; `env` / `secretEnv` / `configFiles` carry the settings above) as
`oci://ghcr.io/bdc-assist/charts/bdc-assist`. Environments live in the private `bdc-assist/deploy` repo.

```bash
docker run -p 8010:8000 --env-file .env -e CONFIG_DIR=/app/examples/bdc \
  -e R_DOC_MCP_URL=http://doc-mcp:8001/mcp <image>                                      # BDC bot, new address
docker run -p 8010:8000 --env-file .env -e CONFIG_DIR=/app/examples/bdc \
  -v "$PWD/mcp_servers.yaml:/app/examples/bdc/mcp_servers.yaml:ro" <image>              # BDC bot, own server list
docker run -p 8010:8000 --env-file .env -e CONFIG_DIR=/config -v "$PWD/my-bot:/config:ro" <image>   # YAML-only bot
```

## Configure for your project

1. `config/project.yaml`: set `name`, `short_name`, `assistant_name`, and `followups` (how many follow-up questions to suggest);
   `doc_search_tool`/`sources_key` only if your doc server's tool or your client's sources key differ;
   `append_disclaimer: false` and `followups: 0` turn those steps off; `extra_nodes` (optional) adds
   steps of your own, in `nodes.py`, each with its settings (see examples/bdc: `related_work`, with
   its `label` and `tool` here and `related_keywords_human`/`related_filter_human` in prompts.yaml).
2. `config/prompts.yaml`: read through once; the policy checklist and the agent's house rules
   are where projects differ most. Keep the `{input}`/`{answer}`/`{topics}`/`{date}`/`{tools}` slots; in a
   prompt that has them, a literal `{` or `}` (e.g. a JSON example) is written twice, `{{`/`}}`, or startup fails.
   `agent_system`'s `{tools}` gets each server's `prompt:` from `mcp_servers.yaml` (step 4); with none,
   the whole line holding `{tools}` is left out, so put the sentence introducing the tools on it.
3. `config/predefined_responses.yaml`: add canned answers (`flag: r`) and disclaimers (`flag: a`), each with an optional `link`
   (any other flag, or none, fails startup).
4. `config/mcp_servers.yaml`: point `r_doc_mcp.url` at your r-doc-mcp server; add a block for
   every other MCP server the bot may call. Its `prompt: |` tells the agent when and how to use the
   server's tools (same `${placeholders}` as prompts.yaml); it goes into `agent_system` at `{tools}`
   inside `<tools server="name">`, in this file's order, so removing a server removes its instructions too.
   Optional per server: `interceptors: [fn, ...]` names functions in `interceptors.py` (same
   folder; langchain-mcp-adapters tool interceptors, `async (request, handler)`) that wrap that
   server's tool calls, so a project can reshape a server's results without changing the server
   or r-assist. `examples/bdc` sets `interceptors: [dug_kg]` on `dug_mcp` to turn its rows into
   the `kg` graphs. A name missing from `interceptors.py` fails at startup.
   Optional `stand_ins: [tool, ...]`: while that server is unreachable, each named tool answers with
   an error, so the agent prompt's "if a tool returns an error" rule applies. Without them the
   agent just has fewer tools, and when the prompt names the missing ones it answers from the rest
   (BDC with dug down: release-note study lists presented as catalog results); a system-prompt
   note did not stop that with gpt-4o-mini. List the server's tools your prompt names.
   Optional `keep_session: true`: call that server over one MCP session kept open instead of a new
   session per call. Only for a stateless server (r-doc-mcp is): a stateful one forgets the session
   when it restarts. A call that fails on the kept session is retried on a fresh one.
5. Declare the doc types in r-doc-mcp's `config/doc_types.yaml` and list the sources in
   r-doc-builder's `config/sources.yaml`.

Unfilled `${...}` placeholders fail at startup with the offending key. To run the BDC
example as-is: `CONFIG_DIR=examples/bdc` (the FastAPI one: `CONFIG_DIR=examples/fastapi`).

## From clone to chat (the BDC example)

Three sibling repos, each with its own `.env`. Everything project-specific lives in yaml under
each repo's `examples/bdc/`, selected by `CONFIG_DIR=examples/bdc`; leave `CONFIG_DIR` unset and
edit each repo's `config/*.yaml` for your own project.

1. **Prerequisites.** Python 3.12 and [uv](https://docs.astral.sh/uv/), git, an OpenAI-compatible
   completion model (OpenAI, Azure, vLLM or Ollama), and an embedding model served by Ollama:
   `ollama serve` and `ollama pull bge-m3` locally, or a remote Ollama tunnelled to
   `localhost:11434`. The builder and the doc service must use the same embedding model.
2. **Configure.** In each repo `cp .env.example .env`, then fill:
   - `r-doc-builder/.env`: `COMPLETION_*` (the chunk contextualizer), `EMBEDDING_URL`/`EMBEDDING_MODEL`,
     `DOC_MCP_URL=http://127.0.0.1:8001` (r-doc-mcp's `MCP_PORT`), `INGEST_TOKEN`, `CONFIG_DIR=examples/bdc`.
   - `r-doc-mcp/.env`: `EMBEDDING_URL`/`EMBEDDING_MODEL` (same as the builder), the same `INGEST_TOKEN`,
     `CONFIG_DIR=examples/bdc`.
   - `r-assist/.env`: `COMPLETION_*` (the bot), `CONFIG_DIR=examples/bdc`.
3. **Start the doc service.** One process on `MCP_PORT` (8001) serves both sides: `/mcp` for the
   bot, and `/ingest/*` plus `/search` for the builder.
   ```bash
   cd r-doc-mcp && uv run python -m r_doc_mcp.mcp_server --http
   ```
   Keep it to this one process. Chroma isn't process-safe, so the standalone API
   (`uvicorn r_doc_mcp.api:app`, port 8000) must not write the same database while this runs.
4. **Build and push the content** (progress bars per source, file, document and chunk):
   ```bash
   cd r-doc-builder && uv run python -m r_doc_builder.ingest --build --reset
   ```
   With contextualizing this takes about 30 minutes for the BDC sources; `--no-contextualize`
   finishes in about a minute. The build writes `data/bdc/<doc_type>.pkl` (named after `CONFIG_DIR`); to push again without
   rebuilding: `uv run python -m r_doc_builder.ingest data/bdc/ --reset`.
5. **Start the bot.**
   ```bash
   cd r-assist && bash demo_services.sh        # PowerShell: .\demo_services.ps1
   ```
   This reuses the doc service from step 3 on `MCP_PORT` (8001), or starts it if it isn't up. It
   also starts artie-mcp on 8002 (from
   `ARTIE_MCP_DIR`, default `../artie-mcp`; only when the config lists `artie_mcp`, as
   `examples/bdc` does), bdc-side-panel on its `SIDE_PANEL_PORT` (8012; from `SIDE_PANEL_DIR`, default
   `../bdc-side-panel`, skipped without a checkout: it backs the web client's form side panel, which looks
   for it on 8012; on another port, run the client with `VITE_SIDE_PANEL_URL`; the r-assist it starts gets
   `SIDE_PANEL_URL` for it, so `form_offer` lists that panel's forms) and the r-assist API on `API_PORT` (8010), reuses any already up, and stops what it started on Ctrl-C. The bot connects to
   every server listed in `<CONFIG_DIR>/mcp_servers.yaml` at startup; one that is unreachable is
   logged as a warning and skipped (its `stand_ins` take its place), then retried every
   `MCP_RETRY_SECONDS` until its tools load. One that goes down mid-session is dropped the same way:
   the tool call that hits it hands the agent an error instead of failing the request, and triggers an
   immediate re-check. See `mcp_errors` below.
6. **Chat.** Open `tests/ui/demo.html` in a browser (it talks to `http://localhost:8010`;
   append `?api=http://host:port` for another address), run `demo.ipynb`, or:
   ```bash
   curl -X POST http://localhost:8010/chat -H "Content-Type: application/json" \
        -d '{"input": "How do I cite BDC?", "chat_history": []}'
   ```

**The FastAPI example** runs the same way with `CONFIG_DIR=examples/fastapi` in all three `.env` files;
it needs no server besides r-doc-mcp. Each example keeps its own data, named after the `CONFIG_DIR`
folder (`data/fastapi/` in r-doc-builder, the `fastapi` collection in r-doc-mcp), so switching back
and forth never overwrites the other's; switch by editing the three `.env` files and restarting.

If something is already listening on 8001, 8002, 8012 or 8010 (another stack, an old run), stop it
first: `demo_services` would silently reuse it. Content re-pushed while the doc service runs is
served at once: the push goes through that same process, so no restart is needed.

## API

`POST /chat` with `{"input": "...", "chat_history": [{"role": "user|assistant", "content": "..."}]}`, and
optionally `"client_state": {...}`, what the client sends back about itself for your nodes (state
`client_state`; the BDC web client: the forms it was offered), returns `{"answer", "blocked", "topics", "followups", "sources", "sources_md", "kg", "mcp_errors"}`, plus the
`fields` your nodes list in `project.yaml`, if any. The server is stateless —
the client keeps history. `input` and each history message may be up to 20,000 characters, each role `user` or
`assistant`; anything else is a `422`. Of a longer history than 200 messages, only the last 200 are used. `sources` is the distinct documents behind the agent's `search_docs` chunks,
`{"r-doc": [{title, link, type}]}`, deduplicated on link and in relevance order (empty for canned,
blocked replies), plus any sources an interceptor attaches to tool results (structured content
`"sources"`, `{key: [{title, link, type}]}`; BDC: the studies Dug's results name, with their dbGaP links, under `"dug"`, and papers
from artie-mcp, under `"artie"`, when the agent searched them; `related_work`'s are in `related`, and
`form_offer`'s offered forms in `form_offer`), listed under
their key and deduplicated on link, plus the predefined responses shown (canned answer or disclaimers)
under `"predefined"` (`type: "predefined"`, `title` and `link` from predefined_responses.yaml; title
defaults to the topic, link may be empty; none for blocked replies); `sources_md` is all of them as one
markdown list, worded by `sources`/`sources_item` in prompts.yaml (`sources_item_no_link` for an empty link). `kg` lists the knowledge graphs attached to the agent's
tool results, one per tool call: `[{tool, args, label, seeds?, attributes?, nodes: [{id, name, type, category?, description?, attributes?}],
edges: [{subject, object, predicate?, attributes?}]}]` (empty unless a server or interceptor attaches them, and
for blocked replies). A tool result carries one as its structured content `"kg"`; the LLM never sees it.
A node's `type` is its role, set by the interceptor (BDC: `concept`, `variable`, or `study`); `category` is
the source's own, verbatim, where it gives one. `attributes`, on the graph, a node or an edge, holds other
fields worth keeping, under the source's own names (BDC: below).
`label` names the graph in the user's terms ("asthma studies"), for a UI to show instead of a tool name.
`seeds` (optional) lists the ids of the nodes the call asked about, for a view to centre on (BDC: the concepts
a search's terms resolved to, the concept of `explain_concept`, the variable of `get_variable`).

BDC's graphs (`dug_kg` in examples/bdc/interceptors.py) keep Dug's fields verbatim, only those a view uses:

- Graph `attributes`: `total` (all the results, of which the graph shows some), `warnings`, `terms`
  (`[{term, group?, concepts: [{id, name, match: {method, field}, n_variables, hub}]}]`: what each search
  term resolved to; `group` for `find_cohort`), `partial_studies` (`find_cohort`: `[{id, name, groups_covered}]`),
  `relationships` (`explain_concept`: `[{predicate, direction, total}]`, the graph showing a few of `total`).
- Node `attributes`: variable `relevance_score`, `dug_id`; study `link`, `programs`, `n_variables` (on the
  search's concepts together), `n_tier1`, `about_concept` (`find_studies`), `per_group`
  (`find_cohort`: `[{group, n_variables, best_tier}]`), `title_match: true` (found by its title, whether or
  not its variables or description matched too); concept `n_variables`, `hub`; a text match (a variable found by its text only) `text_match: {score, fts_terms}`.
- Edges: variable → study; variable → concept and study → concept carry `attributes.via`, how Dug matched them:
  `mentions` (the variable's own text) and `study_mentions` (the study's description), each with
  `matched_spans`, `span_fields`, `lexical_support`, `confidence_tier`, `score`; `title_match` (a study by its
  title) and `text_match` (a variable by its text, with `score`, `fts_terms`), to the concepts the search's `query`
  itself resolved to (not those of its `concepts`: the matches are the query's words); with none, the node
  stays, unlinked to a concept. concept → concept (`explain_concept`): `predicate`, and
  `attributes` with Dug's edge fields (`negated`, `primary_knowledge_source`, `knowledge_level`, `agent_type`,
  `publications`, `n_publications`, …). Negated edges are sent: a view shows them as "not".
`mcp_errors` lists the MCP servers currently unavailable (re-checked every `MCP_RETRY_SECONDS`), `"name: error"` each (e.g.
`"dug_mcp: HTTPStatusError: Client error '403 Forbidden' ..."`); the agent answers without their tools.

`POST /chat/stream` takes the same body and answers as SSE, one JSON object per event:

- `{"type": "node", "node", "label"?}` — a workflow node started (progress); `input_guardrail` and `classify`
  run side by side and start together, in either order. `label`: that node's `label` in
  `project.yaml`, when set
- `{"type": "status", "text"}` — what the agent is doing (tool calls)
- `{"type": "token", "text"}` — one token of the agent's provisional answer
- `{"type": "reset"}` — new model turn: discard the tokens streamed so far
- `{"type": "sources", sources, sources_md, kg}` — the agent finished; its documentation sources and graphs
  (sent early so a UI can show them while the guardrail and follow-up steps still run; `done`
  has the final values: cleared if the answer is blocked, plus anything an `after_finish` node adds)
- `{"type": "done", answer, blocked, topics, followups, sources, sources_md, kg, mcp_errors, <your nodes' fields>}` — final state; the done answer is
  authoritative (an output-guardrail block, disclaimers, canned replies may replace the streamed text;
  `blocked` says which guardrail stopped it: `"input"` (the question was refused) or `"output"` (the
  streamed answer was rejected and replaced), else `null`)
- `{"type": "error"}` — the run failed (an LLM or gateway error mid-answer); the last event, no `done`
  follows, the server log has the details. Discard the streamed text and say so. With `"busy": true`
  it never ran: the server was over capacity (see below); try again shortly.

`GET /health` returns `{"status": "ok", "mcp_errors"}`, so a UI can warn before the first question.

`POST /title` with `{"chat_history": [{"role": "user|assistant", "content": "..."}]}` (at least one message) returns
`{"title": "..."}`: at most 60 characters of plain text naming the conversation, from its first question and latest
messages (about 12,000 characters at most are sent). `503` if the model fails. It takes no chat slot (`MAX_RUNNING_CHATS`) and
runs the model with reasoning off; the prompt is `title_human` in `prompts.yaml` (a built-in default if absent).

**Over capacity.** With `MAX_RUNNING_CHATS` set (`.env`; 0 = no cap), at most that many chats run at
once and up to `MAX_WAITING_CHATS` more wait in line, first come first served. A waiting `/chat/stream`
gets `{"type": "status", "text": "Busy: you're number 3 in line, about 4 s"}` events as it moves up (the
wait estimate appears once a chat has finished); `/chat` just waits. Beyond that, both answer `503` with a
`Retry-After` header at once (a stream from a burst that got past that check ends with
`{"type": "error", "busy": true}` instead). Size the cap with the load test below: the most chats that still run
about as fast as one alone, on the real backends (`.env.server.example` has the measured values).

## Web UI

The web chat client, with the knowledge graph views, lives in its own repository:
[bdc-assist-client](https://github.com/bdc-assist/bdc-assist-client). It talks to this server's
`/chat/stream` (API on :8010 by default; see [API](#api) for the contract it relies on).

To work on it without real services, run the stub (`uv run python tests/_stub_stream_server.py`,
port 8011) and start the client with `VITE_API_URL=http://127.0.0.1:8011`. A keyword in the
question picks a path: `block` (input guardrail refuses), `reject` (output guardrail replaces the
draft), `canned` (predefined reply), `nosources`, `crash` (the stream ends with an error),
`get_help` (an answer citing the BDC Get Help page, for the form prefill). Paper keywords add a
related_work step and combine with the others: `publications` (3 related papers),
`cited_publications` (2 papers in `sources.artie`, plus 2 related). Graph
keywords replay a real Dug result for the tool they're named after, and combine:
`find_studies` (asthma), `find_studies_multi` (asthma + COPD), `find_studies_title` (a query with no concept,
a title match only), `find_variables` (body mass index), `find_variables_text` ("asthma inhaler": a closest
match and text matches), `find_variables_words` (made up from `find_variables_text`, not a real result:
epinephrine with the query "inhaler", whose text matches resolve to no concept), `find_cohort` (asthma + COPD),
`explain_concept` (asthma's related concepts), `get_variable` (one variable). Without one, the answer has no
graph.
The stub's docstring has the details.

Each graph keyword's output is `tests/fixtures/kg/<keyword>.json` (the `kg` and Dug `sources` the
server sends), which the stub serves and the client copies for its tests. After changing the Dug
interceptor or a Dug fixture, regenerate them with `uv run python tests/make_kg_fixtures.py`; a
test fails until you do.

## Test / demo

```bash
uv run pytest                      # graph routes, streaming, prompt template — no services needed
```

`demo.ipynb` runs every route (regular, follow-up, predefined, disclaimer, blocked) over HTTP
against the running services; its questions target `examples/bdc`. The same routes as checks, plus
BDC's own steps (`related_work`, 7 Dug questions, and a check that `dug_mcp`'s `stand_ins` are the
live server's tools), PASS/FAIL each (exit 1 if any failed; ~25 chats' worth of LLM tokens):

```bash
uv run python tests/e2e_routes.py  # API started with CONFIG_DIR=examples/bdc; --api-url for another
```

Load test, against the running services with the real models (questions from `sample_questions.yaml`):

```bash
uv run python tests/loadtest.py search                          # 1, 10, 50, 100 users; r-doc-mcp search_docs: real embeddings (e.g. remote Ollama), no LLM cost
uv run python tests/loadtest.py chat --users 50 100 --requests 1  # /chat/stream end to end: real LLM calls, 150 chats' worth of tokens
```

Per level of concurrent users it prints throughput, latency p50/p95/max (chat: time to first token
too) and failures. Latency that climbs with users while req/s stays flat means something serves them
one at a time; failures that start at a level mark the capacity limit. `--api-url` `:8011` runs chat
against the stub for free.
