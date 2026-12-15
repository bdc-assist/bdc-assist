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


# Dug's fields a node keeps as its attributes, by type (README: the kg contract)
STUDY_FIELDS = ("link", "programs", "n_variables", "n_tier1", "about_concept")
VARIABLE_FIELDS = ("relevance_score", "dug_id")
CONCEPT_FIELDS = ("n_variables", "hub")
# an evidence path's fields an edge keeps, with its `via` (mentions: the variable's text; study_mentions: the
# study's description)
EVIDENCE_FIELDS = ("matched_spans", "span_fields", "lexical_support", "confidence_tier", "score")


def _pick(d: dict, keys) -> dict:
    """The fields of `d` named in `keys` that it has; false and 0 count (about_concept: false)."""
    return {k: d[k] for k in keys if d.get(k) is not None}


def to_kg(tool: str, data: dict, args: dict) -> dict | None:
    """One decoded dug-mcp result (of a call with `args`) -> {"nodes": [{id, name, type, category?, description?, attributes?}],
    "edges": [{subject, object, predicate?, attributes?}]}, or None when it has no nodes to draw (concept
    searches, programs, a study on its own, errors); a title or text match whose query resolved to no concept
    is drawn unlinked to one. `type` is the node's role: concept,
    variable or study. `category` is Dug's own Biolink type, verbatim; `attributes` are Dug's
    fields a view uses (*_FIELDS, plus a study's per_group and title_match, a text match's
    text_match). Edges: variable -> study; variable -> concept (via mentions) and study -> concept
    (via study_mentions: its own description), with their evidence; concept -> concept
    (explain_concept), with Dug's edge fields, negated ones included (README: the kg contract)."""
    nodes, edges = {}, {}
    resolved = {c.get("id"): c for c in _concepts(data)}
    # title and text matches are the words of the call's free-text query: linked to the concepts the query itself
    # resolved to (with concepts= too, Dug resolves only those: the matches aren't theirs)
    words = lambda t: " ".join(str(t).casefold().split())  # noqa: E731
    query = [c for c in data.get("resolved_concepts") or [] if args.get("query") and words(c.get("term")) == words(args["query"])]

    def node(id, name=None, type="concept", category=None, description=None, **attributes):
        """Adds a node once (its first name etc. stay); attributes add up over calls, the first value of each staying."""
        if not id:
            return id
        if type == "concept":
            attributes = _pick(resolved.get(id, {}), CONCEPT_FIELDS) | attributes
        if id not in nodes:
            n = {"id": id, "name": name or id, "type": type, "category": category or resolved.get(id, {}).get("category"),
                 "description": description}
            nodes[id] = {k: v for k, v in n.items() if v}
        for k, v in attributes.items():
            if v is not None:
                nodes[id].setdefault("attributes", {}).setdefault(k, v)
        return id

    def study(s, **attributes):
        """A study, with its counts and links (and find_cohort's per group, without its sample variables)."""
        per_group = [_pick(g, ("group", "n_variables", "best_tier")) for g in s.get("per_group") or []]
        return node(_id(s.get("id")), s.get("name"), "study", **_pick(s, STUDY_FIELDS), per_group=per_group or None,
                    **attributes)

    def edge(subject, object, predicate=None, **attributes):
        """One edge per pair, predicate, negation and via (a pair can be related both ways, Dug can say an
        edge holds and that one doesn't, a study can be found by its description and its title); the first stays."""
        if subject and object:
            e = {"subject": subject, "object": object, "predicate": _short(predicate)}
            e = {k: v for k, v in e.items() if v}
            if attributes := {k: v for k, v in attributes.items() if v is not None}:
                e["attributes"] = attributes
            key = (subject, object, e.get("predicate"), bool(attributes.get("negated")), attributes.get("via"))
            edges.setdefault(key, e)

    def to_query(subject, via, **attributes):
        """A title or text match's links to the concepts its query resolved to (none: it stays unlinked)."""
        for c in query:
            edge(subject, node(c.get("id"), c.get("name")), via=via, **attributes)

    def evidence(p):
        """An evidence path as an edge's attributes: how Dug matched (via) and its evidence."""
        return {"via": p.get("via"), **_pick(p, EVIDENCE_FIELDS)}

    def variable(v, studies=None):
        """A variable, linked to its studies (find_cohort, find_studies: the one it's listed under)
        and to the concepts it mentions; a text match (found by its words, no concept) to its query's concepts.
        study_mentions evidence is about its study, not the variable."""
        paths = v.get("evidence_paths", [])
        text = next((_pick(p, ("score", "fts_terms")) for p in paths if p.get("via") == "text_match"), None)
        var = node(_id(v.get("id")), v.get("name"), "variable", description=v.get("description"),
                   **_pick(v, VARIABLE_FIELDS), text_match=text)
        for s in studies or v.get("studies", []):
            edge(var, study(s))
        for p in paths:
            if p.get("via") == "mentions" and p.get("concept"):
                edge(var, node(p["concept"].get("id"), p["concept"].get("name")), **evidence(p))
        if text:
            to_query(var, "text_match", **text)

    if tool == "find_variables":
        for v in data.get("variables", []) + data.get("text_matches", []):
            variable(v)
    elif tool == "find_studies":
        for s in data.get("studies", []):
            for v in s.get("top_variables", []):
                variable(v, [s])
            for p in s.get("study_evidence") or []:  # the concepts the study's own description mentions
                if p.get("via") == "study_mentions" and p.get("concept"):
                    edge(study(s), node(p["concept"].get("id"), p["concept"].get("name")), **evidence(p))
        for s in data.get("title_matches", []):  # drawn too or not, found by its title
            to_query(study(s, title_match=True), "title_match")
    elif tool == "find_cohort":
        for s in data.get("studies", []):
            for g in s.get("per_group", []):
                for v in g.get("sample_variables", []):
                    variable(v, [s])
    elif tool == "get_variable":
        variable(data)
    elif tool == "explain_concept":
        c = data.get("concept") or {}
        node(c.get("id"), c.get("name"), category=c.get("category"), **_pick(c, CONCEPT_FIELDS))
        for r in data.get("relationships", []):
            for e in r.get("edges", []):  # negated ones too: a view says "not"
                n = e.get("neighbor") or {}
                node(n.get("id"), n.get("name"), category=n.get("category"), **_pick(n, CONCEPT_FIELDS))
                edge(e.get("subject"), e.get("object"), r.get("predicate"),
                     **{k: v for k, v in e.items() if k not in ("subject", "object", "neighbor", "predicate", "via")})

    used = {id for s, o, *_ in edges for id in (s, o)}
    # unlinked: e.g. explain_concept's concept with no edges (dropped); a title or text match whose query resolved
    # to no concept (kept: Dug found it)
    found = lambda a: a.get("title_match") or "text_match" in a  # noqa: E731
    nodes = [n for id, n in nodes.items() if id in used or found(n.get("attributes", {}))]
    return {"nodes": nodes, "edges": list(edges.values())} if nodes else None


def graph_attributes(tool: str, data: dict) -> dict:
    """A graph's own attributes (README: the kg contract): Dug's total and warnings; what each search term
    resolved to (find_cohort: per group); find_cohort's partial studies; explain_concept's totals per predicate."""
    def concepts(cs):
        return [_pick(c, ("id", "name", "match", "n_variables", "hub")) for c in cs]

    def by_term(cs, **group):
        terms = dict.fromkeys(c.get("term") for c in cs)
        return [{"term": t, **group, "concepts": concepts([c for c in cs if c.get("term") == t])} for t in terms]

    terms = by_term(data.get("resolved_concepts") or []) + [
        t for g in data.get("groups") or [] for t in by_term(g.get("concepts") or [], group=g.get("group"))]
    partial = [{"id": _id(s.get("id")), **_pick(s, ("name", "groups_covered"))} for s in data.get("partial_studies") or []]
    relationships = [{"predicate": _short(r.get("predicate")), **_pick(r, ("direction", "total"))}
                     for r in data.get("relationships") or []] if tool == "explain_concept" else []
    a = {"total": data.get("total"), "warnings": data.get("warnings"), "terms": terms,
         "partial_studies": partial, "relationships": relationships}
    return {k: v for k, v in a.items() if v not in (None, [])}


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
    """The kg as attached: which call made it, its label, its seeds and attributes (when it has any), its graph."""
    asked = seeds(tool, data, kg)
    attributes = graph_attributes(tool, data)
    return {"tool": tool, "args": args, "label": label(tool, args or {}, kg, asked, data), **({"seeds": asked} if asked else {}),
            **({"attributes": attributes} if attributes else {}), **kg}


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
        kg = to_kg(request.name, data, request.args or {})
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
