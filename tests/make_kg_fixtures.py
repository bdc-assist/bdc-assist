"""Writes tests/fixtures/kg/<keyword>.json, one per stub graph keyword: the knowledge graphs and
Dug sources the server sends (the done event's "kg" and sources["dug"]) for real Dug results in
tests/fixtures/, as the Dug interceptor attaches them. The stub serves these files, and
bdc-assist-client copies them for its tests; test_kg_fixtures fails while they're out of date.
After changing the interceptor or a Dug fixture, run: uv run python tests/make_kg_fixtures.py
"""

import importlib.util
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))  # runnable from anywhere

from langchain_core.messages import ToolMessage

from r_assist.graph import _attached_sources, _kgs

FIXTURES = Path(__file__).parent / "fixtures"
OUT = FIXTURES / "kg"

_spec = importlib.util.spec_from_file_location("interceptors", Path(__file__).parent.parent / "examples/bdc/interceptors.py")
_interceptors = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_interceptors)

# keyword (the Dug tool) -> (tool, Dug fixture). Fixtures hold {args, result} or a list of them.
KEYWORDS = {
    "find_studies": ("find_studies", "dug_find_studies_asthma.json"),
    "find_studies_multi": ("find_studies", "dug_find_studies_asthma_copd.json"),
    "find_studies_title": ("find_studies", "dug_find_studies_query_asthma_copd.json"),
    "find_variables": ("find_variables", "dug_find_variables_bmi.json"),
    "find_variables_text": ("find_variables", "dug_find_variables_text_asthma_inhaler.json"),
    # made up from find_variables_text (not a capture): a concept and a query that resolves to none
    "find_variables_words": ("find_variables", "dug_find_variables_words_epinephrine_inhaler.json"),
    "find_cohort": ("find_cohort", "dug_find_cohort_asthma_copd.json"),
    "explain_concept": ("explain_concept", "dug_explain_concept_asthma.json"),
    "get_variable": ("get_variable", "dug_get_variable_mf4.json"),
}


def _calls(name: str) -> list[dict]:
    saved = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    return saved if isinstance(saved, list) else [saved]


def _attached(tool: str, args: dict, result: dict) -> dict:
    """The structured content dug_kg attaches to one call: its kg, and the studies it names."""
    attached = {"kg": _interceptors.entry(tool, args, result, _interceptors.to_kg(tool, result, args))}
    if studies := _interceptors.cited(tool, result):
        attached["sources"] = {"dug": studies}
    return attached


def build(keyword: str) -> dict:
    """{"kg": [...], "sources": {"dug": [...]}} as the done event carries them for this keyword."""
    tool, name = KEYWORDS[keyword]
    messages = [ToolMessage(content="{}", artifact={"structured_content": _attached(tool, c["args"], c["result"])},
                            tool_call_id=f"t{i}") for i, c in enumerate(_calls(name))]
    return {"kg": _kgs(messages), "sources": _attached_sources(messages)}


def text(keyword: str) -> str:
    return json.dumps(build(keyword), indent=1, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    OUT.mkdir(exist_ok=True)
    for keyword in KEYWORDS:
        (OUT / f"{keyword}.json").write_text(text(keyword), encoding="utf-8")
        print(OUT / f"{keyword}.json")
