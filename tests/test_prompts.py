"""prompts.yaml is a ${placeholder} template filled from project.yaml at import."""
import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from r_assist import config, prompts

ROOT = Path(__file__).resolve().parent.parent


def _reload(data_dir):
    os.environ["CONFIG_DIR"] = str(data_dir)
    importlib.reload(config)  # CONFIG_DIR is read once in config.py
    return importlib.reload(prompts)


@pytest.fixture(autouse=True)
def _restore_default_data_dir():
    yield
    os.environ.pop("CONFIG_DIR", None)
    importlib.reload(config)
    importlib.reload(prompts)


def test_template_fills_from_project_yaml():
    p = _reload(ROOT / "config")
    texts = [p.INPUT_GUARDRAIL_SYSTEM, p.INPUT_GUARDRAIL_HUMAN, p.CONTEXTUALIZE_SYSTEM, p.OUTPUT_GUARDRAIL_HUMAN,
             p.SUGGEST_FOLLOWUPS_HUMAN, p.REFUSAL, p.REJECT, p.SOURCES, p.SOURCES_ITEM,
             p.agent_system(), p.topic_classifier_system(["a", "b"])]
    assert not any("${" in t for t in texts), "every placeholder must be filled"
    assert "My Project (MP)" in p.INPUT_GUARDRAIL_SYSTEM
    assert 'called "MP Assist"' in p.agent_system() and "Today is 20" in p.agent_system()
    assert '"a", "b"' in p.topic_classifier_system(["a", "b"])
    assert p.load_predefined_responses() == {}, "the template ships with no topics (comments only)"
    assert (p.DOC_SEARCH_TOOL, p.SOURCES_KEY) == ("search_docs", "r-doc")
    assert _reload(ROOT / "examples" / "bdc").SOURCES_KEY == "bdc-doc"


def test_bdc_example_loads_and_fills_predefined():
    p = _reload(ROOT / "examples" / "bdc")
    assert 'called "BDC Assist"' in p.agent_system()
    assert "NHLBI BioData Catalyst" in p.REFUSAL or "BDC" in p.REFUSAL
    predefined = p.load_predefined_responses()
    assert predefined["fisma"]["flag"] == "r" and "${" not in predefined["fisma"]["response"]
    assert predefined["fisma"]["title"] == "FISMA Policy" and predefined["fisma"]["link"].startswith("https://")
    assert predefined["covid"]["link"] == "", "link may be empty"


def test_unknown_placeholder_fails_loudly(tmp_path):
    (tmp_path / "project.yaml").write_text("name: X\nshort_name: X\nassistant_name: X\n", encoding="utf-8")
    (tmp_path / "prompts.yaml").write_text("refusal: hello ${nope}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"\$\{nope\}"):
        _reload(tmp_path)


def test_prompts_import_loads_dotenv_first():
    # CONFIG_DIR may live in .env; config.py reads it right after load_dotenv(), before prompts.py uses it
    code = "import sys, r_assist.prompts; assert 'r_assist.config' in sys.modules, 'config not imported before prompts read the env'"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT)
    assert out.returncode == 0, out.stderr


def test_agent_prompt_has_failure_rules():
    from r_assist import prompts

    text = prompts.agent_system()
    assert "Never conclude from a single empty result" in text
    assert "currently unavailable" in text and "do not guess" in text
    assert "NEVER invent placeholder text" in text
    assert "counts as helpful" in prompts.OUTPUT_GUARDRAIL_HUMAN


def test_the_dug_prompt_names_exactly_its_tools():
    """dug_mcp's stand_ins are its tools (tests/e2e_routes.py checks them against the live server). Its prompt
    routes to each by name, and names no tool beyond them and the other servers': a tool renamed in one place
    and not the other (dug-mcp's 2026-12 redesign dropped get_concept_graph and the rest) fails here."""
    import re
    servers = yaml.safe_load((ROOT / "examples" / "bdc" / "mcp_servers.yaml").read_text(encoding="utf-8"))
    dug = servers["dug_mcp"]
    assert [t for t in dug["stand_ins"] if not re.search(rf"\b{t}\b", dug["prompt"])] == []
    named = set(re.findall(r"\b(?:find|get|search|list|explain)_[a-z_]+\b", dug["prompt"]))
    known = {t for s in servers.values() for t in s.get("stand_ins", [])}
    assert named - known == set()


def test_agent_system_takes_server_prompts_from_mcp_servers_yaml(tmp_path):
    bdc = ROOT / "examples" / "bdc"
    text = _reload(bdc).agent_system()
    assert "search_docs searches" in text and "search_concepts" in text and "{tools}" not in text
    assert text.index("search_docs searches") < text.index("search_concepts"), "mcp_servers.yaml order"
    assert 'answering. \n<tools server="r_doc_mcp">\n- search_docs' in text, "each server's prompt in its own tag"
    assert ('not catalog results), and do not guess.\n</tools>\n<tools server="artie_mcp">\n- search_publications'
            in text)
    assert 'publication search is currently unavailable.\n</tools>\nNever conclude' in text
    for f in ("project.yaml", "prompts.yaml"):
        (tmp_path / f).write_text((bdc / f).read_text(encoding="utf-8"), encoding="utf-8")
    servers = yaml.safe_load((bdc / "mcp_servers.yaml").read_text(encoding="utf-8"))
    (tmp_path / "mcp_servers.yaml").write_text(yaml.safe_dump({"r_doc_mcp": servers["r_doc_mcp"]}), encoding="utf-8")
    text = _reload(tmp_path).agent_system()
    assert "search_docs searches" in text and "search_concepts" not in text, "dug_mcp's prompt leaves with it"
    (tmp_path / "mcp_servers.yaml").write_text("r_doc_mcp: {transport: sse}\n", encoding="utf-8")
    text = _reload(tmp_path).agent_system()
    assert "You have these tools" not in text and "{tools}" not in text, "no prompt: -> no tools line"
    assert "not other organizations.\nNever conclude" in text, "and no blank line left behind"


def test_followups_count_comes_from_project_yaml():
    p = _reload(ROOT / "config")
    assert p.FOLLOWUPS == 3
    assert "exactly 3 short follow-up questions" in p.SUGGEST_FOLLOWUPS_HUMAN, "${followups} filled from project.yaml"
    assert _reload(ROOT / "examples" / "bdc").FOLLOWUPS == 3, "matches the verbatim BDC prompts"


def test_bdc_publication_prompt_retries_argument_errors():
    # a bad argument (limit 100, "heart") is the agent's to fix, not an outage to report
    text = _reload(ROOT / "examples" / "bdc").agent_system()
    assert "If it returns an error about its arguments, fix them and call again" in text


def test_bdc_publication_prompt_lists_only_fitting_papers():
    # the API matches any word anywhere, so some results are off-topic
    text = _reload(ROOT / "examples" / "bdc").agent_system()
    assert "List the returned papers that fit the question" in text


def test_bdc_finds_related_papers():
    p = _reload(ROOT / "examples" / "bdc")
    assert p.PROJECT["extra_nodes"] == {
        "after_agent": {"related_work": {"label": "Finding related papers…", "tool": "search_publications",
                                         "fields": ["related"]},
                        "form_offer": {"label": "Checking for a form…", "side_panel_url": "http://127.0.0.1:8012",
                                       "fields": ["form_offer"]}}}
    keywords, fit = p.PROMPTS["related_keywords_human"], p.PROMPTS["related_filter_human"]
    assert "- none" in keywords.format(input="q", answer="a")
    # every paper in the list used BDC: a "BioData Catalyst (BDC)" term matched all of them (live, 2026-10-30)
    assert "Never list BDC or BioData Catalyst itself" in keywords
    # one search ORs every word: filler words and broad programs (TOPMed) swamped the topic (live, 2026-10-30)
    assert "the question's main topic first" in keywords
    # papers aren't needed all the time: no search for questions about using BDC itself
    assert "about using BDC itself" in keywords
    # and of what the search finds, only papers that fit are shown
    assert "- none" in fit.format(input="q", answer="a", papers="1. T")


def test_bdc_offers_forms():
    # form_offer: the LLM names the form the user needs by its number, or none (the usual case)
    p = _reload(ROOT / "examples" / "bdc")
    text = p.PROMPTS["form_offer_human"].format(input="q", answer="a", forms="1. Get Help")
    assert "1. Get Help" in text and '"none"' in text and "Most questions need none" in text
    assert "`forms`" in p.PROMPTS["form_offer_decision"]
    # several cited forms: the one the question is about, "none" only when none fits
    text = p.PROMPTS["form_offer_pick_human"].format(input="q", answer="a", forms="1. Get Help\n2. Contact BDC")
    assert "2. Contact BDC" in text and "one form at a time" in text and "${" not in text
    assert "`forms`" in p.PROMPTS["form_offer_pick_decision"]
    # a form offered before: again only for a new request
    text = p.PROMPTS["form_offer_again_human"].format(form="Get Help", earlier="- Who fixes my login loop?",
                                                      input="q", answer="a")
    assert '"Get Help"' in text and "- Who fixes my login loop?" in text and '"new" or "same"' in text
    assert "${" not in text and "`offered_for`" in p.PROMPTS["form_offer_again_decision"]
    # from titles alone, "Contact BDC" reads like the place for a support problem (seen live, Decision-1 and LLM)
    for k in ("form_offer_human", "form_offer_decision", "form_offer_pick_human", "form_offer_pick_decision"):
        assert "Get Help is for support" in p.PROMPTS[k] and "not support" in p.PROMPTS[k], k


def test_a_key_written_twice_fails(tmp_path, monkeypatch):
    # e.g. a second after_agent: under extra_nodes, which plain YAML would keep instead of the first
    (tmp_path / "project.yaml").write_text("extra_nodes:\n  after_agent:\n    a:\n  after_agent:\n    b:\n",
                                           encoding="utf-8")
    monkeypatch.setattr(prompts, "DATA_DIR", tmp_path)
    with pytest.raises(yaml.constructor.ConstructorError, match="'after_agent' written twice"):
        prompts._load_yaml("project.yaml")


def test_default_config_has_no_extra_nodes():
    assert "extra_nodes" not in _reload(ROOT / "config").PROJECT


def test_agent_prompt_needs_a_tools_slot_for_the_servers_prompts(monkeypatch):
    p = _reload(ROOT / "examples" / "bdc")  # its servers have prompt: texts
    monkeypatch.setitem(p.PROMPTS, "agent_system", "You help. Today is {date}.")
    with pytest.raises(ValueError, match=r"no \{tools\} slot"):
        p.agent_system()


def test_each_config_starts_with_the_decision_model_on(monkeypatch):
    """USE_DECISION_MODEL=true: each shipped config has the decision_* questions (a missing one fails
    startup), the input rules a list of yes-means-block questions about `message`."""
    from langchain_core.output_parsers import MarkdownListOutputParser

    from r_assist.graph import build_graph, load_nodes

    for folder in (ROOT / "config", ROOT / "examples" / "bdc", ROOT / "examples" / "fastapi"):
        p = _reload(folder)
        monkeypatch.setattr(config, "get_decider", lambda: object())  # on; nothing is asked while building
        build_graph(object(), object(), p.load_predefined_responses(), nodes=load_nodes())
        assert p.PROMPTS.get("decision_classify"), folder.name  # config/ has no topics, so build didn't need it
        rules = MarkdownListOutputParser().parse(p.PROMPTS["decision_input_guardrail"])
        assert len(rules) >= 10 and all("`message`" in r for r in rules), (folder.name, rules)
        if folder.name == "bdc":
            assert "`papers[2]`" in p.PROMPTS["related_filter_decision"].format(n=2)


def test_a_predefined_response_needs_flag_r_or_a(tmp_path):
    # no flag failed every chat matching the topic; flag R matched it but gave no answer and no disclaimer
    for flag in ("", "\n  flag: R", "\n  flag: x"):
        (tmp_path / "p.yaml").write_text(f"FISMA:\n  response: canned{flag}\n", encoding="utf-8")
        with pytest.raises(ValueError, match=r"predefined_responses.yaml \[FISMA\]: flag r"):
            prompts.load_predefined_responses(tmp_path / "p.yaml")
    (tmp_path / "p.yaml").write_text("FISMA:\n  response: canned\n  flag: r\n", encoding="utf-8")
    assert prompts.load_predefined_responses(tmp_path / "p.yaml")["fisma"]["flag"] == "r"


def test_a_literal_brace_in_a_filled_prompt_fails_startup(tmp_path):
    # in input_guardrail_human it failed every chat (a 500), in suggest_followups_human it lost the follow-ups unseen
    for name in ("project.yaml", "prompts.yaml"):
        (tmp_path / name).write_text((ROOT / "config" / name).read_text(encoding="utf-8"), encoding="utf-8")
    good = yaml.safe_load((tmp_path / "prompts.yaml").read_text(encoding="utf-8"))
    for key, extra in (("input_guardrail_human", 'Answer as JSON, like {"blocked": true}'),
                       ("suggest_followups_human", "Unbalanced { here"), ("sources_item", "{nope}")):
        bad = {**good, key: good[key] + "\n" + extra}
        (tmp_path / "prompts.yaml").write_text(yaml.safe_dump(bad), encoding="utf-8")
        with pytest.raises(ValueError, match=rf"prompts.yaml \[{key}\]: can't be filled"):
            _reload(tmp_path)
    doubled = {**good, "input_guardrail_human": good["input_guardrail_human"] + '\nLike {{"blocked": true}}'}
    (tmp_path / "prompts.yaml").write_text(yaml.safe_dump(doubled), encoding="utf-8")
    assert '{"blocked": true}' in _reload(tmp_path).INPUT_GUARDRAIL_HUMAN.format(input="q")


def test_title_prompt_has_a_builtin_default():
    # a prompts.yaml from before POST /title has no title_human: the default stands in, and fills its slot
    assert "{conversation}" in prompts.TITLE_HUMAN
    assert "X" in prompts.TITLE_HUMAN.format(conversation="X")
