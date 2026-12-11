"""Tool-call interceptors for the BDC bot. mcp_servers.yaml names them per server
(`interceptors: [dug_kg]`); r-assist runs each on that server's tool calls only, as a
langchain-mcp-adapters tool interceptor: async (request, handler) -> result.

dug_kg turns a graph-shaped dug-mcp result into a small knowledge graph, trimmed to what
a graph view draws, and attaches it as the result's structuredContent["kg"]; the studies
the result names (with their dbGaP links) go along as structuredContent["sources"]["dug"].
The agent's LLM still reads only the text; r-assist lifts every attached kg into the
response's "kg" list. dug-mcp itself is unchanged (dug-kg, dug-mcp-bdc-all.apps.renci.org).
"""

import json
import logging
from urllib.parse import unquote

from mcp.types import CallToolResult

log = logging.getLogger(__name__)


def _short(biolink):
    # "biolink:related_to" -> "related_to"
    return (biolink or "").replace("biolink:", "") or None


def _id(dug_id):
    """A dbGaP id as the graph carries it: dug's "dbGaP:phs003461_rc-rg4%3Ahcn_x.v1.p1" ->
    "phs003461_rc-rg4:hcn_x.v1.p1" (its accession: the client builds dbGaP links from it)."""
    return unquote(dug_id.removeprefix("dbGaP:")) if dug_id else dug_id


def _concepts(data: dict) -> list[dict]:
    """The concepts a call's search terms resolved to (find_cohort: per group)."""
    return (data.get("resolved_concepts") or []) + [c for g in data.get("groups") or [] for c in g.get("concepts") or []]


def to_kg(tool: str, data: dict) -> dict | None:
    """One decoded dug-mcp result -> {"nodes": [{id, name, type, category?, description?}],
    "edges": [{subject, object, predicate?}]}, or None when it holds no edges (concept
    searches, programs, a study on its own, errors). `type` is the node's role: concept,
    variable or study. `category` is Dug's own Biolink type, verbatim. A study is linked
    only through its variables (the client relies on it), so the concepts a study's own
    description mentions aren't drawn; nor are edges dug says do NOT hold."""
    nodes, edges = {}, {}
    categories = {c.get("id"): c.get("category") for c in _concepts(data)}

    def node(id, name=None, type="concept", category=None, description=None):
        if id and id not in nodes:
            n = {"id": id, "name": name or id, "type": type, "category": category or categories.get(id),
                 "description": description}
            nodes[id] = {k: v for k, v in n.items() if v}
        return id

    def edge(subject, object, predicate=None):
        if subject and object:
            e = {"subject": subject, "object": object, "predicate": _short(predicate)}
            edges[(subject, object, e["predicate"])] = {k: v for k, v in e.items() if v}

    def variable(v, studies=None):
        """A variable, linked to its studies (find_cohort, find_studies: the one it's listed under)
        and to the concepts it mentions; study_mentions / text_match evidence isn't about the variable."""
        var = node(_id(v.get("id")), v.get("name"), "variable", description=v.get("description"))
        for s in studies or v.get("studies", []):
            edge(var, node(_id(s.get("id")), s.get("name"), "study"))
        for p in v.get("evidence_paths", []):
            if p.get("via") == "mentions" and p.get("concept"):
                edge(var, node(p["concept"].get("id"), p["concept"].get("name")))

    if tool == "find_variables":
        for v in data.get("variables", []) + data.get("text_matches", []):
            variable(v)
    elif tool == "find_studies":
        for s in data.get("studies", []):
            for v in s.get("top_variables", []):
                variable(v, [s])
    elif tool == "find_cohort":
        for s in data.get("studies", []):
            for g in s.get("per_group", []):
                for v in g.get("sample_variables", []):
                    variable(v, [s])
    elif tool == "get_variable":
        variable(data)
    elif tool == "explain_concept":
        c = data.get("concept") or {}
        node(c.get("id"), c.get("name"), category=c.get("category"))
        for r in data.get("relationships", []):
            for e in r.get("edges", []):
                if not e.get("negated"):
                    n = e.get("neighbor") or {}
                    node(n.get("id"), n.get("name"), category=n.get("category"))
                    edge(e.get("subject"), e.get("object"), r.get("predicate"))

    used = {id for s, o, _ in edges for id in (s, o)}
    nodes = [n for id, n in nodes.items() if id in used]  # e.g. explain_concept's concept when all its edges are negated
    return {"nodes": nodes, "edges": list(edges.values())} if edges else None


def seeds(tool: str, data: dict, kg: dict) -> list[str]:
    """The nodes a call asked about, for a view to centre on: the concepts its search terms
    resolved to, the concept explain_concept explains, the variable get_variable fetched.
    Only ids that are nodes: a concept no drawn variable mentions isn't one."""
    asked = {"explain_concept": [(data.get("concept") or {}).get("id")],
             "get_variable": [_id(data.get("id"))]}.get(tool) or [c.get("id") for c in _concepts(data)]
    ids = {n["id"] for n in kg["nodes"]}
    return list(dict.fromkeys(a for a in asked if a in ids))


def label(tool: str, args: dict, kg: dict, asked: list[str] = (), data: dict | None = None) -> str:
    """The graph in the user's terms, for a UI to show instead of a tool name: "asthma
    studies", "asthma + COPD cohort", "asthma related concepts", "MF4 variable". A concept
    the agent passed by id is named (from the result's resolved concepts, or the graph)."""
    names = {c.get("id"): c.get("name") for c in _concepts(data or {}) if c.get("name")}
    names |= {n["id"]: n.get("name", n["id"]) for n in kg.get("nodes", [])}
    seed = names.get(asked[0], "") if asked else ""

    def words(v):
        return " + ".join(names.get(x, x) for x in (v if isinstance(v, list) else [v]) if isinstance(x, str) and x)

    topic = words(args.get("concepts")) or words(args.get("query")) or words(args.get("program"))
    text = {
        "find_studies": f"{topic} studies",
        "find_variables": f"{topic} variables",
        "find_cohort": " + ".join("/".join(words(t) for t in g) for g in args.get("groups") or [] if isinstance(g, list))
                       + " cohort",
        "explain_concept": f"{seed} related concepts",
        "get_variable": f"{seed} variable",
    }.get(tool, "")
    return text if text.split(" ", 1)[0] else tool.replace("_", " ")  # nothing to name it by: the tool


def cited(tool: str, data: dict) -> list[dict]:
    """The studies a result names, once each: {title, link, type: "dbgap-study"}. find_cohort:
    only those covering every group; find_studies: its title matches too."""
    studies = {
        "find_studies": data.get("studies", []) + data.get("title_matches", []),
        "find_cohort": data.get("studies", []),
        "find_variables": [s for v in data.get("variables", []) + data.get("text_matches", []) for s in v.get("studies", [])],
        "get_variable": data.get("studies", []),
        "get_study": [data],
    }.get(tool, [])
    found = {}
    for s in studies:
        if isinstance(s, dict) and s.get("link") and s["link"] not in found:
            found[s["link"]] = {"title": s.get("name") or _id(s.get("id")), "link": s["link"], "type": "dbgap-study"}
    return list(found.values())


def entry(tool: str, args: dict, data: dict, kg: dict) -> dict:
    """The kg as attached: which call made it, its label, its seeds (when it has any), its graph."""
    asked = seeds(tool, data, kg)
    return {"tool": tool, "args": args, "label": label(tool, args or {}, kg, asked, data), **({"seeds": asked} if asked else {}), **kg}


async def dug_kg(request, handler):
    result = await handler(request)
    if not isinstance(result, CallToolResult) or result.isError:
        return result
    try:
        data = json.loads(result.content[0].text)
    except (IndexError, AttributeError, ValueError):  # no/non-text block, or not JSON
        return result
    if not isinstance(data, dict):
        return result
    try:
        kg = to_kg(request.name, data)
        kg = kg and entry(request.name, request.args, data, kg)
        studies = cited(request.name, data)
    except Exception as e:  # noqa: BLE001 - e.g. a null list: raising would retry dug, drop its answer and call it down
        log.warning("dug_kg: no graph for %s, its result goes on as is (%s: %s)", request.name, type(e).__name__, e)
        return result
    if not kg and not studies:
        return result
    structured = dict(result.structuredContent or {})
    if kg:
        structured["kg"] = kg
    if studies:  # one per study; r-assist lists them under sources
        structured["sources"] = {"dug": studies}
    return result.model_copy(update={"structuredContent": structured})
