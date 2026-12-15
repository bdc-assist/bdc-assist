import asyncio
import importlib.util
import json
from pathlib import Path
from urllib.parse import unquote

from langchain_mcp_adapters.tools import convert_mcp_tool_to_langchain_tool
from mcp.types import CallToolResult, TextContent, Tool

from r_assist.agent import load_interceptors


class FakeSession:
    def __init__(self, text):
        self.text = text

    async def call_tool(self, name, args, progress_callback=None):
        return CallToolResult(content=[TextContent(type="text", text=self.text)])


def attached(tool_name, reply, server="dug_mcp", args=None):
    """One call through the real adapter + the BDC interceptors -> the structured content it attaches."""
    text = reply if isinstance(reply, str) else json.dumps(reply)
    tool = convert_mcp_tool_to_langchain_tool(
        FakeSession(text), Tool(name=tool_name, inputSchema={"type": "object"}),
        tool_interceptors=load_interceptors(Path("examples/bdc")), server_name=server)
    msg = asyncio.run(tool.ainvoke({"type": "tool_call", "name": tool_name, "args": args or {"q": 1}, "id": "c1"}))
    assert msg.content[0]["text"] == text, "the LLM-visible text is never changed"
    return (msg.artifact or {}).get("structured_content", {})


def call(tool_name, reply, server="dug_mcp", args=None):
    """The kg the interceptors attach to one call, or None."""
    return attached(tool_name, reply, server, args).get("kg")


def fixture(name):
    """A real dug-mcp call saved in tests/fixtures: {"args": ..., "result": ...}."""
    return json.loads((Path(__file__).parent / "fixtures" / name).read_text(encoding="utf-8"))


def real(name):
    """The kg for a saved call, with lookups: (kg, nodes by id, ids of a type, a node's neighbours' types)."""
    tool = name.split("_")[1] + "_" + name.split("_")[2]  # dug_find_studies_asthma.json -> find_studies
    saved = fixture(name)
    kg = call(tool, saved["result"], args=saved["args"])
    nodes = {n["id"]: n for n in kg["nodes"]}
    of = lambda type: {id for id, n in nodes.items() if n["type"] == type}
    ends = lambda id: [nodes[e["object"]]["type"] for e in kg["edges"] if e["subject"] == id]
    return saved["result"], kg, nodes, of, ends


def plain(dug_id):
    """A dbGaP id as the graph carries it: no "dbGaP:" prefix, no %-escapes (the client builds dbGaP links from it)."""
    return unquote(dug_id.removeprefix("dbGaP:"))


def test_dbgap_ids_lose_their_prefix_and_escapes():
    reply = {"variables": [{"id": "dbGaP:phs003461_rc-rg4%3Ahcn_asthmayn_48month.v1.p1", "name": "Asthma?",
                            "studies": [{"id": "dbGaP:phs003461.v4.p1", "name": "RC_Pediatrics_GRU"}],
                            "evidence_paths": [{"via": "mentions", "concept": {"id": "MONDO:0004979", "name": "asthma"}}]}]}
    kg = call("find_variables", reply)
    assert [n["id"] for n in kg["nodes"]] == ["phs003461_rc-rg4:hcn_asthmayn_48month.v1.p1", "phs003461.v4.p1", "MONDO:0004979"]


def test_real_find_studies():
    """asthma: each study's top variables, linked to their study and to the concepts they mention; each
    study linked to the concepts its own description mentions (study_evidence); title_matches, found by their
    title, linked to the query's concept (asthma) by title_match, some of them drawn studies too."""
    result, kg, nodes, of, ends = real("dug_find_studies_asthma.json")
    titled = {plain(s["id"]) for s in result["title_matches"]}
    assert of("study") == {plain(s["id"]) for s in result["studies"]} | titled
    assert of("variable") == {plain(v["id"]) for s in result["studies"] for v in s["top_variables"]}
    for v in of("variable"):
        assert ends(v).count("study") == 1 and "concept" in ends(v), v
    by_title = [e for e in kg["edges"] if e.get("attributes", {}).get("via") == "title_match"]
    assert {(e["subject"], e["object"]) for e in by_title} == {(s, "MONDO:0004979") for s in titled}
    about = [e for e in kg["edges"] if nodes[e["subject"]]["type"] == "study" and e not in by_title]
    assert {(e["subject"], e["object"]) for e in about} == {
        (plain(s["id"]), p["concept"]["id"]) for s in result["studies"] for p in s["study_evidence"]}
    assert all(e["attributes"]["via"] == "study_mentions" for e in about)
    assert nodes["MONDO:0004979"] == {"id": "MONDO:0004979", "name": "asthma", "type": "concept",
                                      "category": "biolink:Disease",  # category, counts from resolved_concepts
                                      "attributes": {"n_variables": 1149, "hub": False}}
    assert "phs000920.v6.p1" in nodes  # a title match only
    assert kg["label"] == "asthma studies"
    assert kg["seeds"] == ["MONDO:0004979"]
    assert kg["attributes"] == {"total": 99, "terms": [{"term": "asthma", "concepts": [
        {"id": "MONDO:0004979", "name": "asthma", "match": {"method": "local_exact", "field": "name"},
         "n_variables": 1149, "hub": False}]}]}


def test_nodes_keep_dugs_fields_as_attributes():
    """Studies: counts, link, programs, about_concept; title_match on a drawn study found by its title too.
    Variables: relevance_score (and dug_id where Dug gives one); a text match its text_match evidence.
    Concepts: n_variables, hub. find_cohort's per_group without its sample variables."""
    result, kg, nodes, of, _ends = real("dug_find_studies_asthma.json")
    camp = result["studies"][0]
    assert nodes[plain(camp["id"])]["attributes"] == {k: camp[k] for k in
                                                     ("link", "programs", "n_variables", "n_tier1", "about_concept")}
    titled = {plain(t["id"]) for t in result["title_matches"]}
    assert titled & {plain(s["id"]) for s in result["studies"]} == {"phs000166.v2.p1", "phs004732.v1.p1"}  # drawn too
    assert {s for s in of("study") if nodes[s]["attributes"].get("title_match")} == titled
    assert all(nodes[v]["attributes"]["relevance_score"] == 0.899 for v in of("variable"))

    result, kg, nodes, of, _ends = real("dug_find_cohort_asthma_copd.json")
    s = result["studies"][0]
    assert nodes[plain(s["id"])]["attributes"]["per_group"] == [
        {k: g[k] for k in ("group", "n_variables", "best_tier")} for g in s["per_group"]]

    saved = fixture("dug_find_variables_text_asthma_inhaler.json")
    nodes = {n["id"]: n for n in call("find_variables", saved["result"], args=saved["args"])["nodes"]}
    assert nodes["phs004732_MQ120.v1.p1"]["attributes"] == {
        "relevance_score": 0.2, "dug_id": "phs004732_MQ120.v1.p1", "text_match": {"score": 0.2, "fts_terms": "asthma inhaler"}}

    _result, _kg, nodes, _of, _ends = real("dug_explain_concept_asthma.json")
    assert nodes["CHEBI:2549"]["attributes"] == {"n_variables": 109}  # a neighbour
    assert nodes["MONDO:0004979"]["attributes"] == {"n_variables": 1149, "hub": False}


def test_false_and_zero_are_kept():
    """about_concept: false is the point of the flag (the study isn't about the concept); a count of 0 is a count."""
    reply = {"studies": [{"id": "s1", "about_concept": False, "n_tier1": 0, "top_variables": [
        {"id": "v1", "evidence_paths": [{"via": "mentions", "concept": {"id": "c1"}}]}]}]}
    nodes = {n["id"]: n for n in call("find_studies", reply)["nodes"]}
    assert nodes["s1"]["attributes"] == {"about_concept": False, "n_tier1": 0}


def test_real_find_variables():
    """body mass index: variables with their descriptions, each linked to its study and its concepts."""
    result, kg, nodes, of, ends = real("dug_find_variables_bmi.json")
    assert of("variable") == {plain(v["id"]) for v in result["variables"]}
    assert all(nodes[v].get("description") for v in of("variable"))
    for v in result["variables"]:
        assert ends(plain(v["id"])).count("study") == len(v["studies"]) >= 1
    mentioned = {p["concept"]["id"] for v in result["variables"] for p in v["evidence_paths"] if p["via"] == "mentions"}
    assert of("concept") == mentioned
    categories = {c["id"]: c["category"] for c in result["resolved_concepts"]}
    assert all(nodes[c].get("category") == categories[c] for c in of("concept") if c in categories)
    assert kg["label"] == "body mass index variables"


def test_real_free_text_variables():
    """"asthma inhaler" (query=): text_matches, found by their words, one with no concept links at all
    (dark): each is linked to its study, and by text_match to the concept the query resolved to (its closest
    match, Epinephrine), with the match's score and words; their studies are cited. The graph has Dug's warning."""
    saved = fixture("dug_find_variables_text_asthma_inhaler.json")
    result = saved["result"]
    kg = call("find_variables", result, args=saved["args"])
    nodes = {n["id"]: n for n in kg["nodes"]}
    assert any(t.get("dark") for t in result["text_matches"])
    for t in result["text_matches"]:
        path = t["evidence_paths"][0]
        assert [(e["object"], nodes[e["object"]]["type"], e.get("attributes")) for e in kg["edges"]
                if e["subject"] == plain(t["id"])] == [(plain(s["id"]), "study", None) for s in t["studies"]] + [
            ("CHEBI:28918", "concept", {"via": "text_match", "score": path["score"], "fts_terms": "asthma inhaler"})], t["id"]
    assert kg["attributes"]["warnings"] == result["warnings"]
    assert kg["attributes"]["terms"][0]["concepts"][0]["match"] == {"method": "local_fts", "field": None}
    links = [s["link"] for s in attached("find_variables", result)["sources"]["dug"]]
    assert all(s["link"] in links for t in result["text_matches"] for s in t["studies"])


def test_graph_attributes():
    """find_cohort: each group's terms and what they resolved to, Dug's total, the studies covering some groups
    only. explain_concept: each predicate's total, of which the graph shows a few."""
    result, kg, _nodes, _of, _ends = real("dug_find_cohort_asthma_copd.json")
    a = kg["attributes"]
    assert a["total"] == 3
    assert [(t["term"], t["group"], [c["id"] for c in t["concepts"]]) for t in a["terms"]] == [
        ("asthma", 0, ["MONDO:0004979"]), ("COPD", 1, ["MONDO:0005002", "MONDO:0011751"])]
    assert a["terms"][1]["concepts"][0]["match"] == {"method": "local_exact", "field": "synonym"}
    assert a["partial_studies"][0] == {"id": "phs003463.v6.p1", "name": "RC_Adult_GRU", "groups_covered": [0]}
    assert len(a["partial_studies"]) == len(result["partial_studies"])
    assert "warnings" not in a  # none

    result, kg, _nodes, _of, _ends = real("dug_explain_concept_asthma.json")
    assert kg["attributes"]["relationships"][0] == {"predicate": "has_adverse_event", "direction": "incoming", "total": 67}
    assert len(kg["attributes"]["relationships"]) == len(result["relationships"])


def test_a_title_match_with_no_concept_stays():
    """"asthma COPD" as one query: no concept, no studies, one title match (TRIM): the study is the graph, unlinked."""
    saved = fixture("dug_find_studies_query_asthma_copd.json")
    kg = call("find_studies", saved["result"], args=saved["args"])
    assert kg["nodes"] == [{"id": "phs004732.v1.p1", "name": "Trial of Roflumilast in Asthma Management (TRIM-BioLINCC)",
                            "type": "study", "attributes": {"link": saved["result"]["title_matches"][0]["link"],
                                                            "programs": ["BioLINCC"], "title_match": True}}]
    assert kg["edges"] == [] and "seeds" not in kg
    assert kg["attributes"] == {"total": 0, "warnings": ["no exact concept with variables for 'asthma COPD'"]}


def test_a_text_match_with_no_concept_or_study_stays():
    """A query that resolved to no concept, one text match listed under no study: the variable is the graph, unlinked."""
    reply = {"resolved_concepts": [], "variables": [], "text_matches": [
        {"id": "v1", "name": "INHALER", "studies": [], "evidence_paths": [{"via": "text_match", "score": 0.5}]}]}
    kg = call("find_variables", reply)
    assert kg["nodes"] == [{"id": "v1", "name": "INHALER", "type": "variable", "attributes": {"text_match": {"score": 0.5}}}]
    assert kg["edges"] == []


def test_text_matches_link_only_to_what_the_query_resolved_to():
    """concepts=["asthma"], query="inhaler" (live Dug): only asthma resolves, the text matches are inhaler's words,
    so they aren't linked to asthma."""
    reply = {"resolved_concepts": [{"id": "c1", "name": "asthma", "term": "asthma"}], "variables": [], "text_matches": [
        {"id": "v1", "studies": [{"id": "s1"}], "evidence_paths": [{"via": "text_match", "fts_terms": "inhaler"}]}]}
    kg = call("find_variables", reply, args={"concepts": ["asthma"], "query": "inhaler"})
    assert kg["edges"] == [{"subject": "v1", "object": "s1"}]


def test_title_matches_link_only_to_a_single_terms_concepts():
    """Two terms: Dug doesn't say which a title match is for, so it's not linked to either."""
    reply = {"resolved_concepts": [{"id": "c1", "term": "asthma"}, {"id": "c2", "term": "COPD"}],
             "studies": [{"id": "s1", "top_variables": [{"id": "v1", "evidence_paths": [
                 {"via": "mentions", "concept": {"id": "c1"}}]}]}],
             "title_matches": [{"id": "s2", "name": "An asthma and COPD study"}]}
    kg = call("find_studies", reply)
    assert "s2" in {n["id"] for n in kg["nodes"]}
    assert not [e for e in kg["edges"] if e["subject"] == "s2"]


def test_only_a_variables_own_mentions_link_it_to_a_concept():
    """study_mentions evidence is about the variable's study (its description named the concept), text_match about
    its words: neither says the variable mentions a concept, so neither draws a variable-concept edge."""
    reply = {"variables": [{"id": "v1", "studies": [{"id": "s1"}], "evidence_paths": [
        {"via": "study_mentions", "concept": {"id": "c-study", "name": "from the study's description"}},
        {"via": "text_match", "fts_terms": "asthma"},
        {"via": "mentions", "concept": {"id": "c-own", "name": "in the variable's own text"}}]}]}
    assert call("find_variables", reply)["edges"] == [
        {"subject": "v1", "object": "s1"}, {"subject": "v1", "object": "c-own", "attributes": {"via": "mentions"}}]


def test_a_variable_concept_edge_carries_its_evidence():
    """MF4: "exam" in its description matches Exam exactly (tier 1) and Examination with no exact wording (tier 2):
    the evidence is the edge's, not the variable's."""
    _result, kg, _nodes, _of, _ends = real("dug_get_variable_mf4.json")
    by_concept = {e["object"]: e["attributes"] for e in kg["edges"] if e["object"].startswith("UMLS:")}
    assert by_concept == {
        "UMLS:C4284036": {"via": "mentions", "matched_spans": ["exam"], "span_fields": ["description"],
                          "lexical_support": "exact", "confidence_tier": 1, "score": 0.899},
        "UMLS:C4321457": {"via": "mentions", "matched_spans": ["exam"], "span_fields": ["description"],
                          "lexical_support": "none", "confidence_tier": 2, "score": 0.398}}


def test_study_edges_name_the_concept_their_description_mentions():
    """asthma + COPD: each study's evidence names its concept, so a study is linked to that one only, e.g.
    Framingham to COPD (tier 2), though its top variables are all on asthma."""
    _result, kg, nodes, _of, _ends = real("dug_find_studies_asthma_copd.json")
    about = {(e["subject"], e["object"]): e["attributes"] for e in kg["edges"] if nodes[e["subject"]]["type"] == "study"}
    assert set(about) == {("phs000007.v35.p1", "MONDO:0005002"), ("phs004733.v1.p1", "MONDO:0004979"),
                          ("phs004734.v1.p1", "MONDO:0004979"), ("phs004013.v1.p1", "MONDO:0005002"),
                          ("phs000179.v7.p1", "MONDO:0005002")}
    assert about[("phs000007.v35.p1", "MONDO:0005002")]["confidence_tier"] == 2


def test_a_link_with_a_missing_end_is_skipped():
    """A study or concept without an id isn't drawn, nor its edge; a variable without one draws nothing."""
    reply = {"variables": [
        {"id": "v1", "studies": [{"name": "no id"}], "evidence_paths": [{"via": "mentions", "concept": {"id": "c1"}},
                                                                        {"via": "mentions", "concept": {"name": "no id"}}]},
        {"name": "no id either", "studies": [{"id": "s2"}], "evidence_paths": [{"via": "mentions", "concept": {"id": "c2"}}]}]}
    kg = call("find_variables", reply)
    assert kg["edges"] == [{"subject": "v1", "object": "c1", "attributes": {"via": "mentions"}}]
    assert [n["id"] for n in kg["nodes"]] == ["v1", "c1"]


def test_real_find_cohort():
    """asthma + COPD: the studies covering both, through their sample variables; the groups' concepts are the seeds.
    partial_studies come without variables, so they aren't drawn."""
    result, kg, nodes, of, ends = real("dug_find_cohort_asthma_copd.json")
    assert of("study") == {plain(s["id"]) for s in result["studies"]}
    assert of("variable") == {plain(v["id"]) for s in result["studies"] for g in s["per_group"] for v in g["sample_variables"]}
    for v in of("variable"):
        assert ends(v).count("study") == 1 and "concept" in ends(v), v
    groups = [c["id"] for g in result["groups"] for c in g["concepts"]]
    assert kg["seeds"] == [c for c in groups if c in nodes] and "MONDO:0004979" in kg["seeds"]
    assert kg["label"] == "asthma + COPD cohort"


def test_real_explain_concept():
    """asthma: its neighbours, each edge as Dug states it (subject, object) with the predicate's biolink: dropped."""
    result, kg, nodes, of, _ends = real("dug_explain_concept_asthma.json")
    stated = {(e["subject"], e["object"], r["predicate"].removeprefix("biolink:"))
              for r in result["relationships"] for e in r["edges"]}
    assert {(e["subject"], e["object"], e["predicate"]) for e in kg["edges"]} == stated
    assert of("concept") == set(nodes) and "MONDO:0004979" in nodes
    assert nodes["CHEBI:100241"]["category"] == "biolink:SmallMolecule"
    assert kg["seeds"] == ["MONDO:0004979"]
    assert kg["label"] == "asthma related concepts"


def test_labels_name_the_concepts_the_agent_passed_by_id():
    """The agent often passes concept ids it got from search_concepts: the label names them."""
    studies = fixture("dug_find_studies_asthma.json")["result"]
    assert call("find_studies", studies, args={"concepts": ["MONDO:0004979"], "query": None})["label"] == "asthma studies"
    cohort = fixture("dug_find_cohort_asthma_copd.json")["result"]
    assert call("find_cohort", cohort, args={"groups": [["MONDO:0004979"], ["COPD"]]})["label"] == "asthma + COPD cohort"


def test_negated_edges_are_sent_as_such():
    """explain_concept lists edges that do NOT hold: sent with negated (a view says "not"), apart from a
    positive edge of the same pair and predicate."""
    reply = {"concept": {"id": "c1", "name": "asthma"}, "relationships": [{"predicate": "biolink:treats", "edges": [
        {"subject": "c2", "object": "c1", "neighbor": {"id": "c2", "name": "drug A"}, "negated": True},
        {"subject": "c2", "object": "c1", "neighbor": {"id": "c2", "name": "drug A"}},
        {"subject": "c3", "object": "c1", "neighbor": {"id": "c3", "name": "drug B"}}]}]}
    assert call("explain_concept", reply)["edges"] == [
        {"subject": "c2", "object": "c1", "predicate": "treats", "attributes": {"negated": True}},
        {"subject": "c2", "object": "c1", "predicate": "treats"},
        {"subject": "c3", "object": "c1", "predicate": "treats"}]


def test_explain_edge_fields_named_predicate_or_via_dont_replace_the_edges_own():
    """An edge field Dug may add under the name of the edge's own predicate or via: the relationship's predicate
    stays, and the edge has no via (concept-concept edges aren't a match), rather than the call losing its graph."""
    reply = {"concept": {"id": "c1", "name": "asthma"}, "relationships": [{"predicate": "biolink:treats", "edges": [
        {"subject": "c2", "object": "c1", "neighbor": {"id": "c2"}, "predicate": "biolink:other", "via": "x",
         "knowledge_level": "knowledge_assertion"}]}]}
    assert call("explain_concept", reply)["edges"] == [
        {"subject": "c2", "object": "c1", "predicate": "treats", "attributes": {"knowledge_level": "knowledge_assertion"}}]


def test_explain_edges_carry_dugs_fields():
    """Albuterol has_adverse_event asthma (FAERS): its sources, level and the rest, as Dug sends them."""
    _result, kg, _nodes, _of, _ends = real("dug_explain_concept_asthma.json")
    e = next(e for e in kg["edges"] if e["subject"] == "CHEBI:2549" and e["predicate"] == "has_adverse_event")
    assert e["attributes"] == {"FAERS_llr": 10950.875, "agent_type": "manual_agent",
                               "aggregator_knowledge_source": ["infores:drugcentral"],
                               "knowledge_level": "knowledge_assertion", "primary_knowledge_source": "infores:faers"}


def test_real_get_variable():
    """MF4: the variable, its study and its concepts; it's the seed."""
    _result, kg, _nodes, of, ends = real("dug_get_variable_mf4.json")
    assert sorted(ends("phv00000479.v1.p1")) == ["concept", "concept", "study"]
    assert of("study") == {"phs000007.v35.p1"}
    assert kg["seeds"] == ["phv00000479.v1.p1"]
    assert kg["label"] == "MF4 variable"


def test_cited_studies_go_along_as_sources():
    """Every study a result names, with its dbGaP link, once; a search by name has title_matches too."""
    saved = fixture("dug_find_studies_asthma.json")
    sources = attached("find_studies", saved["result"], args=saved["args"])["sources"]["dug"]
    found = saved["result"]["studies"] + saved["result"]["title_matches"]
    assert [s["link"] for s in sources] == list(dict.fromkeys(s["link"] for s in found))
    assert sources[0] == {"title": found[0]["name"], "link": found[0]["link"], "type": "dbgap-study"}
    study = fixture("dug_get_study_framingham.json")["result"]
    assert attached("get_study", study) == {"sources": {"dug": [
        {"title": "Framingham Cohort", "link": study["link"], "type": "dbgap-study"}]}}  # a study alone: no graph
    cohort = fixture("dug_find_cohort_asthma_copd.json")["result"]
    assert len(attached("find_cohort", cohort)["sources"]["dug"]) == len(cohort["studies"])  # not the partial ones


def test_no_kg_when_nothing_to_draw():
    concepts = fixture("dug_search_concepts_heart_attack.json")["result"]
    assert attached("search_concepts", concepts) == {}  # concepts only: nothing to draw, no studies
    assert attached("list_programs", {"programs": [{"name": "TOPMed", "n_studies": 9}]}) == {}
    reply = fixture("dug_get_variable_mf4.json")["result"]
    assert call("get_variable", reply, server="r_doc_mcp") is None  # yaml scopes dug_kg to dug_mcp
    assert call("get_variable", json.dumps(reply)[:80]) is None  # not JSON
    assert load_interceptors(Path("config")) == []  # the template names none


def test_unknown_interceptor_fails_at_startup(tmp_path):
    (tmp_path / "mcp_servers.yaml").write_text("s:\n  transport: sse\n  url: http://x\n  interceptors: [nope]\n")
    (tmp_path / "interceptors.py").write_text("async def dug_kg(request, handler): ...\n")
    try:
        load_interceptors(tmp_path)
    except ValueError as e:
        assert "mcp_servers.yaml [s]: no function nope" in str(e)
    else:
        raise AssertionError("a misspelt interceptor name must not be silently skipped")


def bdc_interceptors():
    spec = importlib.util.spec_from_file_location("bdc_interceptors", "examples/bdc/interceptors.py")
    bdc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bdc)
    return bdc


def test_dug_errors_and_odd_replies_go_on_untouched():
    # dug's backend down (an error result), or JSON that isn't an object: the agent gets it as is
    bdc = bdc_interceptors()

    class Request:
        name, args = "find_studies", {"query": "asthma"}

    for result in (CallToolResult(content=[TextContent(type="text", text="dug backend unreachable")], isError=True),
                   CallToolResult(content=[TextContent(type="text", text="[1, 2]")])):
        async def handler(request, result=result):
            return result
        assert asyncio.run(bdc.dug_kg(Request(), handler)) is result


def test_a_result_of_an_odd_shape_goes_on_without_a_graph(caplog):
    # a null list where to_kg expects one: raising would have the tool retry dug, drop its good answer and report
    # the server down (an agent rebuild); the agent gets the result as is, and the log says why there's no graph
    bdc = bdc_interceptors()

    class Request:
        name, args = "find_cohort", {"groups": [["asthma"]]}

    for reply in ({"studies": [{"id": "s", "per_group": None}]},
                  {"studies": [{"id": "s", "per_group": [{"sample_variables": [{"id": "v", "evidence_paths": None}]}]}]}):
        result = CallToolResult(content=[TextContent(type="text", text=json.dumps(reply))])

        async def handler(request, result=result):
            return result
        assert asyncio.run(bdc.dug_kg(Request(), handler)) is result
    assert "dug_kg: no graph for find_cohort" in caplog.text
