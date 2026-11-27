import importlib.util
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("eval_linking", ROOT / "scripts" / "eval_linking.py")
ev = importlib.util.module_from_spec(_spec)
sys.modules["eval_linking"] = ev
_spec.loader.exec_module(ev)

_, CASES = ev.load_cases()
POS = [c for c in CASES if c["kind"] == "positive"]
NEG = [c for c in CASES if c["kind"] == "negative"]


def test_fixture_set_size_and_shape():
    assert len(POS) >= 25 and len(NEG) >= 25
    assert len({c["id"] for c in CASES}) == len(CASES)
    for c in CASES:
        assert c["resolves"] == (c["kind"] == "positive")
        if c["kind"] == "positive":  # resolutions always come from a different sender
            assert c["earlier"]["from"] != c["later"]["from"]
        assert c["earlier"]["subject"] != c["later"]["subject"]
        assert c["earlier"]["days_ago"] > c["later"]["days_ago"]
    assert {c["earlier"]["category"] for c in POS} <= set(ev.CLOSABLE)


def test_fixtures_are_synthetic():
    text = (ROOT / "tests" / "fixtures" / "linking" / "cases.json").read_text()
    domains = set(re.findall(r"@([\w.-]+)", text)) - {"example.org"}
    assert domains and all(d.endswith(".example") for d in domains)


def test_eval_with_fake_llm_reports_recall_and_no_false_closes():
    report = ev.run_eval(ev.FixtureLLM, CASES)
    s = report.summary()
    assert s["positives"] == len(POS) and s["negatives"] == len(NEG)
    assert 0 < s["candidate_recall"] < 1  # current links.py finds only same-domain pairs
    assert s["link_rate"] == s["candidate_recall"]  # the fake is perfect on candidates it sees
    assert s["closed_rate"] == 0  # links.py never closes
    assert s["false_links"] == s["false_closes"] == 0
    assert "candidate recall" in ev.format_report(report)


def test_candidate_recall_floor_on_original_and_heldout_fixtures():
    """Regression floor at the values measured in docs/experiments/002 (fast tier)."""
    s = ev.run_eval(ev.FixtureLLM, CASES).summary()
    assert s["candidate_recall"] >= 0.89 and s["negatives_with_candidate"] <= 13
    _, held = ev.load_cases(ROOT / "tests" / "fixtures" / "linking" / "heldout.json")
    h = ev.run_eval(ev.FixtureLLM, held).summary()
    assert h["candidate_recall"] >= 0.9 and h["negatives_with_candidate"] <= 4


def test_fake_llm_is_not_asked_about_missed_pairs(tmp_path):
    case = next(c for c in POS if c["id"] == "p19")  # no shared sender label, too little content
    res = ev.run_case(case, ev.FixtureLLM(case), ev.Settings(), tmp_path)
    assert not res.candidate and not res.linked and res.llm_calls == 0


def test_scripted_llm_that_links_everything_yields_false_closes():
    class Yes:
        calls = 0

        def complete_json(self, **kw):
            return {"related": True, "confidence": 0.99, "reason": "x"}

    report = ev.run_eval(lambda case: Yes(), NEG)
    assert report.summary()["false_links"] > 0
    assert report.summary()["false_closes"] > 0


def test_main_prints_json(capsys):
    assert ev.main(["--json"]) == 0
    assert '"candidate_recall"' in capsys.readouterr().out


@pytest.mark.parametrize("bad", ["same"])
def test_same_subject_case_rejected(bad, tmp_path):
    case = {**POS[0], "later": {**POS[0]["later"], "subject": POS[0]["earlier"]["subject"]}}
    with pytest.raises(ValueError):
        ev.run_case(case, ev.FixtureLLM(case), ev.Settings(), tmp_path)


def test_eval_reports_which_rule_admitted_each_negative():
    report = ev.run_eval(ev.FixtureLLM, NEG)
    s = report.summary()
    assert s["negatives_same_sender"] + s["negatives_cross_sender"] == s["negatives_with_candidate"]
    reached = [r for r in report.results if r.candidate]
    assert reached and all(r.admitted_by in ("same-sender", "cross-sender") for r in reached)
    assert "admitting rule" in ev.format_report(report)


def test_original_set_recall_and_cross_sender_negatives_pinned():
    """Record 003 landed values (27/28, 0 cross-sender); floors 26/28 and <= 2/30."""
    s = ev.run_eval(ev.FixtureLLM, CASES).summary()
    assert s["positives"] == 28 and s["negatives"] == 30
    assert round(s["candidate_recall"] * 28) >= 26
    assert s["negatives_cross_sender"] <= 2
