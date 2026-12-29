import functools
import importlib.util
import json
import re
import shutil
import sys
from pathlib import Path

import pytest

from mailmind import db, state

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("eval_linking", ROOT / "scripts" / "eval_linking.py")
ev = importlib.util.module_from_spec(_spec)
sys.modules["eval_linking"] = ev
_spec.loader.exec_module(ev)

_, CASES = ev.load_cases()
POS = [c for c in CASES if c["kind"] == "positive"]
NEG = [c for c in CASES if c["kind"] == "negative"]


@pytest.fixture(scope="module", autouse=True)
def cheap_eval_db(tmp_path_factory):
    """The eval creates one SQLite file per case, over a thousand in this module: copy a migrated
    template instead of migrating each, and skip fsync (nothing has to survive a crash)."""
    template = tmp_path_factory.mktemp("template") / "eval.db"
    db.connect(template).close()
    real = db.connect

    def connect(path):
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(template, path)
        conn = real(path)
        conn.execute("PRAGMA journal_mode = MEMORY")
        conn.execute("PRAGMA synchronous = OFF")
        return conn

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(db, "connect", connect)
        yield


def _fixture(name):
    return ev.load_cases(ROOT / "tests" / "fixtures" / "linking" / f"{name}.json")[1]


MODES = {"plain": (False, False), "triage": (True, False), "distractors": (True, True)}


@functools.cache
def _run(name, mode):
    """One eval of a whole fixture set with the well-behaved fake, shared by the tests that only
    read the report. Runs that patch the code or script the LLM call `ev.run_eval` themselves."""
    triage_mode, distractors = MODES[mode]
    fake = ev.FixtureTriageLLM if triage_mode else ev.FixtureLLM
    return ev.run_eval(fake, _fixture(name), triage_mode=triage_mode, distractors=distractors)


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
    report = _run("cases", "plain")
    s = report.summary()
    assert s["positives"] == len(POS) and s["negatives"] == len(NEG)
    assert 0 < s["candidate_recall"] < 1  # current links.py finds only same-domain pairs
    assert s["link_rate"] == s["candidate_recall"]  # the fake is perfect on candidates it sees
    assert s["closed_rate"] == s["link_rate"]  # auto_close closes every linked positive
    assert s["false_links"] == s["false_closes"] == 0
    assert "candidate recall" in ev.format_report(report)


def test_candidate_recall_floor_on_original_and_heldout_fixtures():
    """Regression floor at the values measured in docs/experiments/002 (fast tier)."""
    s = _run("cases", "plain").summary()
    assert s["candidate_recall"] >= 0.89 and s["negatives_with_candidate"] <= 13
    h = _run("heldout", "plain").summary()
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


# positives closed (of 28 / 11 / 12); plain mode closes only what the labels find (002/003).
CLOSED = {
    "cases": {"plain": 27, "triage": 28, "distractors": 28},
    "heldout": {"plain": 10, "triage": 11, "distractors": 11},
    "heldout2": {"plain": 7, "triage": 12, "distractors": 12},
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", CLOSED)
def test_closed_rate_and_false_closes_pinned(name, mode):
    triage_mode = MODES[mode][0]
    s = _run(name, mode).summary()
    assert s["closed_rate"] == round(CLOSED[name][mode] / s["positives"], 3)
    assert s["false_closes"] == 0
    if triage_mode:  # the auto-close threshold of record 004
        assert s["closed_rate"] >= 0.9 and s["actual_false_closes"] == 0


@pytest.mark.parametrize("mode", MODES)
def test_closes_come_from_production_auto_close(mode, monkeypatch):
    triage_mode, distractors = MODES[mode]
    monkeypatch.setattr(ev.links, "auto_close", lambda *a, **k: [])
    fake = ev.FixtureTriageLLM if triage_mode else ev.FixtureLLM
    off = ev.Settings(link_auto_close=False)  # the eval forces the toggle on; the rule is stubbed
    s = ev.run_eval(fake, _fixture("heldout"), off, triage_mode, distractors).summary()
    assert s["closed_rate"] == 0 and s["would_close_rate"] > 0.9 * s["candidate_recall"]


class ResolvesEverything(ev.FixtureTriageLLM):
    """A bad model: every listed request is named and every assessed pair is 'resolved'."""

    def complete_json(self, **kw):
        if kw["tool_name"] != ev.triage.TOOL_NAME:
            return {"related": True, "resolves": True, "confidence": 0.99, "reason": "x"}
        out = super().complete_json(**kw)
        if "settles" in out:
            out["settles"] = _listed_ids(kw["user"])
        return out


@pytest.fixture
def item_closes(monkeypatch):
    """For the eval's accounting of item-wide closes: auto_close without its rule 7."""
    monkeypatch.setattr(ev.links, "_has_other_requests", lambda *a: False)


def test_real_closes_of_negatives_are_false_closes():
    report = ev.run_eval(ResolvesEverything, NEG)
    closed = sum(r.closed for r in report.results)
    assert closed > 0 and report.summary()["false_closes"] >= closed


def test_closing_another_cases_request_is_a_false_close(item_closes):
    report = ev.run_eval(ResolvesEverything, _fixture("heldout2"), None, True, True)
    wrong = sum(len(r.wrong_closes) for r in report.results)
    own = sum(r.would_close or r.closed for r in report.results if r.kind == "negative")
    assert wrong > 0 and report.summary()["false_closes"] == own + wrong


def test_false_closes_split_into_parts_and_gate_on_actual_closes(item_closes):
    s = ev.run_eval(ResolvesEverything, _fixture("heldout2"), None, True, True).summary()
    closed, linked, other = (
        s[f"false_closes_{k}"] for k in ("negative_closed", "negative_linked_only", "distractor")
    )
    assert closed > 0 and other > 0
    assert closed + linked + other == s["false_closes"]
    assert s["actual_false_closes"] == closed + other


def test_negative_linked_but_not_closed_counts_only_in_the_strict_total():
    class RelatedOnly:
        def complete_json(self, **kw):
            return {"related": True, "resolves": False, "confidence": 0.99, "reason": "x"}

    s = ev.run_eval(lambda case: RelatedOnly(), NEG).summary()
    assert s["false_closes"] == s["false_closes_negative_linked_only"] > 0
    assert s["actual_false_closes"] == s["false_closes_negative_closed"] == 0


@pytest.mark.parametrize("own,twin", [("p01", "n01"), ("p06", "n06")])
def test_twins_of_the_own_request_are_not_loaded_as_distractors(own, twin, tmp_path):
    """p01/n01: same sender and subject, other wording; p06/n06: declared `same_request_as`."""
    by_id = {c["id"]: c for c in CASES}
    for a, b in ((own, twin), (twin, own)):
        case, others = by_id[a], [by_id[b], by_id["p19"]]
        settings = ev.Settings(link_llm_candidates=True)
        ev.run_case(case, ev.FixtureTriageLLM(case), settings, tmp_path, True, others)
        conn = ev.db.connect(tmp_path / f"{a}.db")
        loaded = {r[0] for r in conn.execute("SELECT id FROM threads")}
        conn.close()
        assert loaded == {case["earlier"]["thread_id"], case["later"]["thread_id"], "p19-a"}


def test_leaving_out_the_twin_still_counts_a_negatives_false_close():
    """A negative's twin is the positive's request: its own copy of it stays, and a bad model
    closing it is counted (the twin would have blocked that close as a second open request)."""
    cases = [c for c in CASES if c["id"] in ("p01", "n01")]
    report = ev.run_eval(ResolvesEverything, cases, None, True, True)
    assert report.results[1].closed
    assert report.summary()["actual_false_closes"] == 1


def test_different_open_request_in_the_item_still_blocks_the_close():
    """A second invoice from p04's sender is not p04's request, so it is loaded and, once linked
    into the item, production auto_close skips p04's pair."""

    class LinksEverything(ev.FixtureTriageLLM):
        def complete_json(self, **kw):
            if kw["tool_name"] != ev.triage.TOOL_NAME:
                own = "Second invoice" not in kw["user"]
                return {"related": True, "resolves": own, "confidence": 0.99, "reason": "x"}
            return super().complete_json(**kw)

    p04 = next(c for c in CASES if c["id"] == "p04")
    earlier = {**p04["earlier"], "thread_id": "other-a", "subject": "Second invoice"}
    other = {**p04, "id": "other", "earlier": earlier}
    res = ev.run_eval(LinksEverything, [p04, other], None, True, True).results[0]
    assert res.linked and not res.closed
    assert res.blocked["rule"] == "item-has-other-requests"


def test_json_cases_list_fixture_ids_and_no_mail_text(capsys):
    held2 = _fixture("heldout2")
    args = ["--triage", "--distractors", "--json", "--cases", "--fixtures", str(HELD2)]
    assert ev.main(args) == 0
    text = capsys.readouterr().out
    out = json.loads(text)
    assert [c["id"] for c in out["cases"]] == [c["id"] for c in held2]
    keys = {"id", "kind", "scenario", "source", "linked", "closed", "would_close", "link"}
    keys |= {"wrong_targets", "wrong_closes", "blocked", "close"}
    assert all(set(c) == keys for c in out["cases"])
    assert {c["source"] for c in out["cases"]} >= {"labels", "llm"}
    closed = next(c for c in out["cases"] if c["closed"])
    assert closed["link"] == {"verdict": "resolved", "resolves": True}
    mail = [m[k] for c in held2 for m in (c["earlier"], c["later"]) for k in _MAIL_FIELDS]
    mail += [m["thread_id"] for c in held2 for m in (c["earlier"], c["later"])]
    assert not [v for v in mail if v in text or json.dumps(v)[1:-1] in text]


_MAIL_FIELDS = ("from", "subject", "body")


def test_json_cases_name_wrong_targets_and_closes_by_fixture_id(item_closes, monkeypatch, capsys):
    monkeypatch.setattr(ev, "FixtureTriageLLM", ResolvesEverything)
    args = ["--triage", "--distractors", "--json", "--cases", "--fixtures", str(HELD2)]
    assert ev.main(args) == 0
    cases = json.loads(capsys.readouterr().out)["cases"]
    ids = {c["id"] for c in _fixture("heldout2")}
    targets = [t for c in cases for t in c["wrong_targets"]]
    closes = [w for c in cases for w in c["wrong_closes"]]
    assert targets and set(targets) <= ids
    assert closes and {w["id"] for w in closes} <= ids
    assert {"verdict": "resolved", "resolves": True} in [
        {k: w[k] for k in ("verdict", "resolves")} for w in closes
    ]


def test_cases_flag_needs_json():
    with pytest.raises(SystemExit):
        ev.main(["--cases"])


@pytest.mark.parametrize("triage_mode", [False, True])
def test_reopen_undoes_an_eval_close_for_good(triage_mode, tmp_path):
    case = POS[0]
    e, late = case["earlier"]["thread_id"], case["later"]["thread_id"]
    llm = (ev.FixtureTriageLLM if triage_mode else ev.FixtureLLM)(case)
    settings = ev.Settings(link_llm_candidates=triage_mode)
    assert ev.run_case(case, llm, settings, tmp_path, triage_mode).closed
    conn = ev.db.connect(tmp_path / f"{case['id']}.db")

    def row():
        return conn.execute(
            "SELECT done, auto_closed_by FROM threads WHERE id = ?", (e,)
        ).fetchone()

    assert tuple(row()) == (1, late)
    assert state.reopen(conn, e)["reopened"] == [e]
    assert tuple(row()) == (0, None)
    calls = llm.calls
    ev.links.refresh_links(conn, llm, settings, late, [e])  # even if named again
    assert ev.links.auto_close(conn, settings, [e, late], now=ev.BASE_TS) == []
    assert tuple(row()) == (0, None) and llm.calls == calls  # 'unlinked' is never re-assessed
    conn.close()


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
    s = _run("cases", "plain").summary()
    assert s["positives"] == 28 and s["negatives"] == 30
    assert round(s["candidate_recall"] * 28) >= 26
    assert s["negatives_cross_sender"] <= 2


HELD2 = ROOT / "tests" / "fixtures" / "linking" / "heldout2.json"


def test_triage_mode_reports_recall_per_source():
    s = _run("heldout2", "triage").summary()
    src = s["recall_by_source"]
    assert set(src) == {"labels", "llm", "both", "combined"}
    assert src["labels"] < 1 and src["llm"] > 0  # the fake names what the labels missed
    assert src["combined"] == s["candidate_recall"] == 1.0
    assert s["negatives_llm_admitted"] == s["negatives_llm_only"] == 0
    assert s["false_closes"] == 0 and s["closed_rate"] == 1.0
    # labels-only recall matches the plain mode (labels run before triage, unchanged)
    plain = _run("heldout2", "plain").summary()
    assert src["labels"] == plain["candidate_recall"]


def test_triage_mode_counts_llm_admitted_negatives(tmp_path):
    class NamesEverything(ev.FixtureTriageLLM):
        def complete_json(self, **kw):
            out = super().complete_json(**kw)
            if "settles" in out:
                out["settles"] = [self.case["earlier"]["thread_id"]]
            return out

    neg = [c for c in NEG if c["earlier"]["category"] in ev.CLOSABLE]
    report = ev.run_eval(NamesEverything, neg, triage_mode=True)
    s = report.summary()
    assert s["negatives_llm_admitted"] > 0 and s["false_links"] == 0  # verdict still decides
    assert any(r.admitted_by == "llm" for r in report.results)
    assert "LLM-admitted negatives" in ev.format_report(report)


def test_triage_mode_closes_a_settles_link_on_the_next_cycle(tmp_path):
    case = next(c for c in POS if c["id"] == "p19")  # missed by the labels
    llm = ev.FixtureTriageLLM(case)
    settings = ev.replace(ev.Settings(), link_llm_candidates=True)
    res = ev.run_case(case, llm, settings, tmp_path, triage_mode=True)
    assert res.llm and not res.labels and res.candidate and res.linked
    assert res.closed
    assert res.llm_calls == 3  # triage, verdict for the named pair, re-triage of the merged item


def test_main_triage_json_over_several_fixture_files(capsys):
    held = ROOT / "tests" / "fixtures" / "linking" / "heldout.json"
    assert ev.main(["--triage", "--json", "--fixtures", str(held), "--fixtures", str(HELD2)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert set(out) == {"heldout.json", "heldout2.json"}
    assert "recall_by_source" in out["heldout2.json"]


def _listed_ids(user: str) -> list[str]:
    block = user.split("<open_items>\n")[1].split("\n</open_items>")[0]
    return [line.split(" | ")[0] for line in block.splitlines()]


class Recording(ev.FixtureTriageLLM):
    prompts: list = []

    def complete_json(self, **kw):
        if kw["tool_name"] == ev.triage.TOOL_NAME:
            self.prompts.append((self.case, kw["user"]))
        return super().complete_json(**kw)


def _distractor_lists(cases, tmp_path):
    Recording.prompts = []
    settings = ev.replace(ev.Settings(), link_llm_candidates=True)
    for case in cases:
        others = [c for c in cases if c is not case]
        ev.run_case(case, Recording(case), settings, tmp_path, True, others)
    first = {}  # per case: the call for the new mail, not the re-triage of a merged item
    for c, u in Recording.prompts:
        first.setdefault(c["id"], (c, _listed_ids(u)))
    return list(first.values())


@pytest.fixture(scope="module")
def held2_lists(tmp_path_factory):
    return _distractor_lists(_fixture("heldout2"), tmp_path_factory.mktemp("lists"))


def test_distractors_list_own_and_other_earlier_threads(held2_lists):
    _, held2 = ev.load_cases(HELD2)
    lists = held2_lists
    assert len(lists) == len(held2)
    earlier = {c["earlier"]["thread_id"]: c for c in held2}
    for _case, ids in lists:
        assert set(ids) <= set(earlier)  # only earlier threads, never a later one
        assert len(ids) == len(set(ids)) <= 40
    # own earlier thread is listed unless the labels already merged it (then it is not open)
    own = sum(c["earlier"]["thread_id"] in ids for c, ids in lists)
    assert own >= len(held2) // 2
    assert any(len(ids) > 1 for _, ids in lists)


def test_distractor_list_is_capped_and_shuffled_with_fixed_seed(held2_lists, tmp_path, monkeypatch):
    _, held2 = ev.load_cases(HELD2)
    first = held2_lists
    assert max(len(ids) for _, ids in first) > 3
    assert _distractor_lists(held2, tmp_path / "b") == first  # fixed seed: reproducible
    assert any(ids != sorted(ids) for _, ids in first)  # not in the production order
    monkeypatch.setattr(ev.triage, "MAX_OPEN_ITEMS", 3)
    capped = _distractor_lists(held2, tmp_path / "c")
    assert max(len(ids) for _, ids in capped) == 3
    assert ev.triage.MAX_OPEN_ITEMS == 3  # the patched cap is restored, not left huge


def test_distractor_run_counts_wrong_target_picks():
    _, held2 = ev.load_cases(HELD2)

    class NamesAll(ev.FixtureTriageLLM):
        def complete_json(self, **kw):
            out = super().complete_json(**kw)
            if "settles" in out:
                out["settles"] = _listed_ids(kw["user"])
            return out

    s = ev.run_eval(NamesAll, held2, triage_mode=True, distractors=True).summary()
    assert s["wrong_target_picks"] > 0
    assert (
        s["llm_admitted_incl_wrong_target"] == s["negatives_llm_admitted"] + s["wrong_target_picks"]
    )
    assert s["false_closes"] == 0  # naming is not enough: the verdict decides what closes
    # the well-behaved fake never picks a wrong target
    ok = _run("heldout2", "distractors").summary()
    assert ok["wrong_target_picks"] == 0 and ok["llm_admitted_incl_wrong_target"] == 0
    assert ok["recall_by_source"]["combined"] == 1.0


def test_distractors_require_triage_mode():
    with pytest.raises(ValueError):
        ev.run_eval(ev.FixtureLLM, [], distractors=True)
    with pytest.raises(SystemExit):
        ev.main(["--distractors"])


def test_main_triage_distractors_json(capsys):
    assert ev.main(["--triage", "--distractors", "--json", "--fixtures", str(HELD2)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["wrong_target_picks"] == 0 and "llm_admitted_incl_wrong_target" in out


class _DeadLLM:
    def complete_json(self, **kw):
        raise ev.LLMError("Claude Code is not logged in")


def _patch_real(monkeypatch, llm):
    import mailmind.config as cfg
    import mailmind.llm as mllm

    monkeypatch.setattr(cfg, "load_settings", lambda *a, **k: ev.Settings())
    monkeypatch.setattr(mllm, "make_llm", lambda settings: llm)


def test_real_preflight_failure_exits_nonzero(monkeypatch, capsys):
    _patch_real(monkeypatch, _DeadLLM())
    assert ev.main(["--real", "--json", "--fixtures", str(HELD2)]) == 1
    cap = capsys.readouterr()
    assert "not logged in" in cap.err and cap.out == ""


def test_real_run_with_failing_calls_exits_nonzero(monkeypatch, capsys):
    class FlakyLLM(ev.FixtureLLM):  # preflight passes, every real call fails
        def __init__(self):
            self.ok = True

        def complete_json(self, **kw):
            if kw["tool_name"] == "preflight":
                return {"ok": True}
            raise ev.LLMError("boom")

    _patch_real(monkeypatch, FlakyLLM())
    assert ev.main(["--real", "--json", "--fixtures", str(HELD2)]) == 1
    cap = capsys.readouterr()
    assert json.loads(cap.out)["llm_errors"] > 0
    assert "LLM calls failed" in cap.err


def test_llm_failures_thresholds():
    def rep(calls, errors):
        return ev.Report([ev.CaseResult("a", "positive", "", llm_calls=calls, llm_errors=errors)])

    assert ev.llm_failures({"s": rep(0, 0)})
    assert ev.llm_failures({"s": rep(20, 3)})
    assert not ev.llm_failures({"s": rep(20, 2)})


def _variant(case_id, confidence=0.95, later_category=None):
    """A resolved pair with a chosen verdict confidence and later category (plain mode)."""
    case = next(c for c in CASES if c["id"] == case_id)
    if later_category:
        case = {**case, "later": {**case["later"], "category": later_category}}

    class Llm(ev.FixtureLLM):
        def complete_json(self, **kw):
            return {**super().complete_json(**kw), "confidence": confidence}

    return case, Llm


@pytest.mark.parametrize(
    "confidence,category,rule",
    [
        (0.7, None, "low-confidence"),
        (0.7, "needs-action", "low-confidence"),
        (0.95, "noise", "later-noise"),
    ],
)
def test_resolved_but_open_positive_names_the_blocking_rule(confidence, category, rule):
    case, llm = _variant("p04", confidence, category)
    detail = ev.run_eval(llm, [case]).results[0].detail()
    assert not detail["closed"] and detail["close"] is None
    assert detail["blocked"] == {
        "rule": rule,
        "confidence": confidence,
        "later_category": category or "fyi",
    }


@pytest.mark.parametrize("category", ["fyi", "needs-action", "needs-reply"])
def test_closed_positive_explains_the_close_and_has_no_blocker(category):
    case, llm = _variant("p04", later_category=category)
    detail = ev.run_eval(llm, [case]).results[0].detail()
    assert detail["blocked"] is None
    assert detail["close"] == {"via": "pair", "confidence": 0.95, "later_category": category}


@pytest.mark.parametrize("name", CLOSED)
def test_settling_mails_that_ask_something_new_still_count_as_closed(name):
    class Asks(ev.FixtureTriageLLM):
        def complete_json(self, **kw):
            out = super().complete_json(**kw)
            return {**out, "category": "needs-action"} if "category" in out else out

    s = ev.run_eval(Asks, _fixture(name), None, True, True).summary()
    assert (s["closed_rate"], s["actual_false_closes"]) == (1.0, 0)


def test_json_cases_explanations_carry_no_mail_text(monkeypatch, capsys):
    class Noise(ev.FixtureTriageLLM):
        def complete_json(self, **kw):
            out = super().complete_json(**kw)
            return {**out, "category": "noise"} if "category" in out else out

    monkeypatch.setattr(ev, "FixtureTriageLLM", Noise)
    args = ["--triage", "--json", "--cases", "--fixtures", str(HELD2)]
    assert ev.main(args) == 0
    blocked = [c["blocked"] for c in json.loads(capsys.readouterr().out)["cases"] if c["blocked"]]
    assert blocked and {b["rule"] for b in blocked} == {"later-noise"}
    text = json.dumps(blocked)
    mail = [
        m[k] for c in _fixture("heldout2") for m in (c["earlier"], c["later"]) for k in _MAIL_FIELDS
    ]
    assert not [v for v in mail if v in text]
    assert all(set(b) == {"rule", "confidence", "later_category"} for b in blocked)


def test_old_request_in_a_linked_item_keeps_it_open_and_is_reported_as_such():
    """n29: the 61-day-old invoice is in the same linked item as p04's request, so p04's pair
    closes nothing (`mark_done` would close the whole item)."""

    class StaleCopy(ev.FixtureTriageLLM):
        def complete_json(self, **kw):
            if kw["tool_name"] != ev.triage.TOOL_NAME:
                resolves = "Annual invoice due" not in kw["user"]  # own pair: only 'related'
                return {"related": True, "resolves": resolves, "confidence": 0.99, "reason": "x"}
            out = super().complete_json(**kw)
            if "settles" in out:
                out["settles"] = [t for t in _listed_ids(kw["user"]) if t != "n29-a"]
            return out

    cases = [c for c in CASES if c["id"] in ("n29", "p04")]
    n29 = next(r for r in ev.run_eval(StaleCopy, cases, None, True, True).results if r.id == "n29")
    assert not n29.closed and n29.link["verdict"] == "related"
    assert n29.wrong_closes == []  # p04's request, in the same item, stays open too
