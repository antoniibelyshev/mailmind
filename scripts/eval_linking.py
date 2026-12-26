#!/usr/bin/env python3
"""Measure cross-sender linking on the labelled fixtures in tests/fixtures/linking/.

Each fixture case (one earlier request, one later mail from a different sender, labelled
resolves yes/no) is loaded into its own temp DB and run through the CURRENT `links.refresh_links`
(candidate search + one LLM verdict per candidate pair), then through the production
`links.auto_close` on the linked item. Reported:

- candidate recall: positives whose earlier thread is among the later thread's candidates
- link rate:        positives the LLM judged 'related' (needs recall first)
- would close:      linked positives whose earlier thread is needs-action / needs-reply
                    (linked and closable, whether or not auto_close then closed it)
- closed:           positives whose earlier thread `links.auto_close` actually marked done
- false closes:     the sum of three parts, each also reported on its own:
                    false_closes_negative_closed (negatives auto_close closed),
                    false_closes_negative_linked_only (negatives linked + closable that stayed
                    open) and false_closes_distractor (other cases' earlier threads closed by
                    the run, --distractors; except, in a positive case, the twin copy of the
                    request it settles: same sender and subject)

Accounting: a link alone closes nothing, so the goal "no false closes on unrelated mail" is
gated on `actual_false_closes` (negatives closed + distractor closes). `false_closes`, which
also counts the linked-only negatives, stays as the stricter count.

`--json --cases` adds one entry per case, by fixture ids only (never mail text or model output):
what the run linked and closed, the other cases it named (`wrong_targets`, twins included) and
closed (`wrong_closes`; `twin_closes` are the excluded ones), and the stored verdict / resolves
of the links behind them (null when none is stored with the later thread).

It also explains the close step. A positive whose own pair is 'resolved' but stayed open has
`blocked`: the first `links.auto_close` rule that stops the pair (`links.close_blocker`; rule null
means nothing stops it, so auto_close never saw it), its confidence and the later thread's
triaged category. Every actual close (`close` of the case's own earlier thread, and each
`wrong_closes` / `twin_closes` entry) has `via`: 'pair' (auto_close closed this thread's pair) or
'item' (closed only as a member of a linked item whose other pair closed; no rule is applied to
it), with the confidence of its pair with the later thread (null: never assessed) and the later
category.

Auto-close is always on here; its confidence and window settings are the configured ones.

The default LLM is a scripted fake that answers from the fixture labels, and only for pairs that
reach it as candidates, so candidate recall bounds what it can close. A fake run proves the
plumbing and the close rules, not the model. `--real` uses make_llm (a real
Claude call per candidate pair: for an owner-run measurement, never from a worker).

`--triage` (experiment 004) replays each case through `triage.triage_pending` with
`[links] llm_candidates` on: the earlier thread is an open, already-triaged item, the later
thread is triaged, and the triage call may name the earlier one in `settles`. A link made from
`settles` re-queues the merged item, so a second triage pass runs, as in the next production
cycle; that pass is where auto_close sees the pair. Candidate recall
is then reported per source (labels: found by find_candidates before triage; llm: named by the
triage call; both; combined = either) plus the negatives the LLM named. The fake for this mode
(`FixtureTriageLLM`) names exactly the labelled earlier thread when it is listed; `--real`
costs one triage call per case, one more per case linked through `settles`, plus one verdict
call per uncached candidate pair.

`--distractors` (with `--triage`) makes the measurement realistic: each case runs in a DB that
also holds the earlier threads of every other case of the set, so the triage call lists them
all (open needs_action/needs_reply ones, shuffled with a fixed seed, capped at 40 as in
production) and may name the wrong one. Wrong-target picks
(the model names a different case's earlier thread) are reported and, added to the
LLM-admitted negatives, form `llm_admitted_incl_wrong_target`.

    uv run python scripts/eval_linking.py [--triage [--distractors]] [--real] [--json [--cases]]
        [--fixtures PATH ...]
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
import sys
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path

from mailmind import db, links, triage
from mailmind.config import Settings
from mailmind.llm import LLMError
from mailmind.sync import upsert_message

FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "linking" / "cases.json"
BASE_TS = 1_800_000_000  # fixed "now" (seconds): runs are deterministic
DAY_MS = 86_400_000
CLOSABLE = ("needs-action", "needs-reply")  # categories an auto-close may touch (see design note)
OWNER_DEFAULT = "me@example.org"
DISTRACTOR_SEED = 41  # fixed: the shuffled open-item order is reproducible


def shuffled_open_items(seed: int = DISTRACTOR_SEED):
    """A `triage.open_items` replacement: the same eligible items, shuffled with a fixed seed
    (not newest first) and then capped at triage.MAX_OPEN_ITEMS as in production."""
    real, cap = triage.open_items, triage.MAX_OPEN_ITEMS

    def open_items(conn, exclude, ref_ts, now=None):
        triage.MAX_OPEN_ITEMS = 10**9  # take every eligible item, cap after shuffling
        try:
            items = real(conn, exclude, ref_ts, now)
        finally:
            triage.MAX_OPEN_ITEMS = cap
        random.Random(seed).shuffle(items)
        return items[:cap]

    return open_items


def same_request(a: dict, b: dict) -> bool:
    """Both cases start from the same request (twins: one resolved, one not). Twin bodies may
    differ in wording (a sign-off, a trailing phrase), so only sender and subject must match.
    A fixture may also declare it (`same_request_as`: case id) when the subjects differ but the
    request is the same one (same sender, invoice number and amount)."""
    if a.get("same_request_as") == b["id"] or b.get("same_request_as") == a["id"]:
        return True
    return all(a["earlier"][k] == b["earlier"][k] for k in ("from", "subject"))


class FixtureLLM:
    """Answers link assessments from the fixture labels, only for the pair under assessment.

    It identifies the two threads in the prompt by subject and body (--distractors: another case
    of the set may reuse a subject). A pair that is not the labelled earlier/later pair gets
    'unrelated', so a missed candidate can never be rescued by the fake: it just never gets
    asked.
    """

    def __init__(self, case: dict):
        self.case = case
        self.calls = 0

    def complete_json(self, **kw):
        self.calls += 1
        earlier_part, later_part = kw["user"].split("=== Later thread")
        hit = all(
            f"Subject: {m['subject']}\n" in part
            and m["body"].strip()[: links.MAX_BODY_CHARS] in part
            for m, part in (
                (self.case["earlier"], earlier_part),
                (self.case["later"], later_part),
            )
        )
        yes = hit and self.case["resolves"]
        return {
            "related": yes,
            "resolves": yes,
            "confidence": 0.95,
            "reason": "later mail settles the request" if yes else "different matter",
        }


class FixtureTriageLLM(FixtureLLM):
    """FixtureLLM that also answers triage calls: a valid triage result whose `settles` names
    the labelled earlier thread when the case resolves and that thread is in <open_items>."""

    def complete_json(self, **kw):
        if kw["tool_name"] != triage.TOOL_NAME:
            return super().complete_json(**kw)
        self.calls += 1
        e = self.case["earlier"]["thread_id"]
        listed = "<open_items>" in kw["user"] and f"\n{e} | " in kw["user"]
        out = {
            "category": "fyi",
            "priority": 2,
            "summary": self.case["later"]["subject"],
            "needs_reply": False,
            "needs_action": False,
            "action": None,
            "state": "replayed fixture",
        }
        if "settles" in kw["schema"]["properties"]:
            out["settles"] = [e] if listed and self.case["resolves"] else []
        return out


MAX_ERROR_RATE = 0.10  # --real: more failed calls than this share of a set's calls fails the run


class CountingLLM:
    """Wraps the shared real LLM for one case: counts calls and errors, re-raising errors
    (links/triage swallow LLMError, so without this a dead login would look like a result)."""

    def __init__(self, inner):
        self.inner = inner
        self.calls = 0
        self.errors = 0

    def _count(self, fn, **kw):
        self.calls += 1
        try:
            return fn(**kw)
        except LLMError:
            self.errors += 1
            raise

    def complete_json(self, **kw):
        return self._count(self.inner.complete_json, **kw)

    def chat(self, **kw):
        return self._count(self.inner.chat, **kw)


def preflight(llm, settings: Settings) -> None:
    """One tiny real call; raises LLMError when the LLM is unusable (e.g. not logged in)."""
    llm.complete_json(
        model=settings.triage_model,
        system="Reply with the JSON requested.",
        user="Set ok to true.",
        tool_name="preflight",
        schema={
            "type": "object",
            "properties": {"ok": {"type": "boolean"}},
            "required": ["ok"],
        },
    )


def llm_failures(reports: dict) -> list[str]:
    """Why a --real run is not trustworthy: per set, no LLM calls or too many failed ones."""
    out = []
    for name, r in reports.items():
        s = r.summary()
        calls, errs = s["llm_calls"], s["llm_errors"]
        if calls == 0:
            out.append(f"{name}: no LLM calls were made")
        elif errs / calls > MAX_ERROR_RATE:
            out.append(f"{name}: {errs} of {calls} LLM calls failed")
    return out


@dataclass
class CaseResult:
    id: str
    kind: str
    scenario: str
    candidate: bool = False
    admitted_by: str = ""  # 'same-sender' | 'cross-sender' (which rule made it a candidate)
    linked: bool = False
    would_close: bool = False
    closed: bool = False
    llm_calls: int = 0
    llm_errors: int = 0
    labels: bool = False  # found by find_candidates (before triage, in --triage mode)
    llm: bool = False  # named by the triage call (--triage mode)
    link: dict | None = None  # stored verdict of this case's own pair
    blocked: dict | None = None  # positive, 'resolved' but not closed: rule, confidence, category
    close: dict | None = None  # closed: via, confidence, later category
    # --distractors, other cases by fixture id:
    wrong_targets: list[str] = field(default_factory=list)  # named by the triage call
    wrong_closes: list[dict] = field(default_factory=list)  # closed: id + stored verdict
    twin_closes: list[dict] = field(default_factory=list)  # closed but excluded (same_request)

    def detail(self) -> dict:
        """The `--cases` entry: fixture ids, flags and verdict names only, no mail text."""
        source = "both" if self.labels and self.llm else "labels" if self.labels else None
        return {
            "id": self.id,
            "kind": self.kind,
            "scenario": self.scenario,
            "source": source or ("llm" if self.llm else None),
            "linked": self.linked,
            "closed": self.closed,
            "would_close": self.would_close,
            "link": self.link,
            "blocked": self.blocked,
            "close": self.close,
            "wrong_targets": self.wrong_targets,
            "wrong_closes": self.wrong_closes,
            "twin_closes": self.twin_closes,
        }


@dataclass
class Report:
    results: list[CaseResult] = field(default_factory=list)
    triage: bool = False
    distractors: bool = False

    def _of(self, kind: str) -> list[CaseResult]:
        return [r for r in self.results if r.kind == kind]

    def summary(self) -> dict:
        pos, neg = self._of("positive"), self._of("negative")

        def rate(n: int, d: int) -> float:
            return round(n / d, 3) if d else 0.0

        neg_closed = sum(r.closed for r in neg)
        linked_only = sum(r.would_close and not r.closed for r in neg)
        distractor = sum(len(r.wrong_closes) for r in self.results)
        out = {
            "positives": len(pos),
            "negatives": len(neg),
            "candidate_recall": rate(sum(r.candidate for r in pos), len(pos)),
            "link_rate": rate(sum(r.linked for r in pos), len(pos)),
            "would_close_rate": rate(sum(r.would_close for r in pos), len(pos)),
            "closed_rate": rate(sum(r.closed for r in pos), len(pos)),
            "negatives_with_candidate": sum(r.candidate for r in neg),
            "negatives_same_sender": sum(r.admitted_by == "same-sender" for r in neg),
            "negatives_cross_sender": sum(r.admitted_by == "cross-sender" for r in neg),
            "false_links": sum(r.linked for r in neg),
            "false_closes": neg_closed + linked_only + distractor,
            "false_closes_negative_closed": neg_closed,
            "false_closes_negative_linked_only": linked_only,
            "false_closes_distractor": distractor,
            "actual_false_closes": neg_closed + distractor,  # what the goal is gated on
            "llm_calls": sum(r.llm_calls for r in self.results),
            "llm_errors": sum(r.llm_errors for r in self.results),
        }
        if self.triage:
            out["recall_by_source"] = {
                "labels": rate(sum(r.labels for r in pos), len(pos)),
                "llm": rate(sum(r.llm for r in pos), len(pos)),
                "both": rate(sum(r.labels and r.llm for r in pos), len(pos)),
                "combined": rate(sum(r.labels or r.llm for r in pos), len(pos)),
            }
            out["negatives_llm_admitted"] = sum(r.llm for r in neg)
            out["negatives_llm_only"] = sum(r.llm and not r.labels for r in neg)
        if self.distractors:
            wrong = sum(len(r.wrong_targets) for r in self.results)
            out["wrong_target_picks"] = wrong
            out["llm_admitted_incl_wrong_target"] = out["negatives_llm_admitted"] + wrong
        return out


def load_cases(path: Path = FIXTURES) -> tuple[str, list[dict]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return data.get("owner", OWNER_DEFAULT), data["cases"]


def _load_case(
    conn: sqlite3.Connection, owner: str, case: dict, sides: tuple[str, ...] = ("earlier", "later")
) -> None:
    for side in sides:
        m = case[side]
        with conn:
            upsert_message(
                conn,
                {
                    "id": f"{m['thread_id']}-m1",
                    "thread_id": m["thread_id"],
                    "from_addr": m["from"],
                    "to_addrs": owner,
                    "cc_addrs": "",
                    "reply_to": m.get("reply_to", ""),
                    "date": f"{m['days_ago']} days ago",
                    "subject": m["subject"],
                    "snippet": m["body"][:100],
                    "body_text": m["body"],
                    "label_ids": "INBOX",
                    "internal_date": (BASE_TS - int(m["days_ago"] * 86400)) * 1000,
                    "rfc822_msgid": m.get("message_id", ""),
                    "in_reply_to": m.get("in_reply_to", ""),
                    "references": m.get("references", ""),
                },
            )
            conn.execute(
                "UPDATE threads SET category = ? WHERE id = ?", (m["category"], m["thread_id"])
            )


def _pair_confidence(conn: sqlite3.Connection, a: str, b: str) -> float | None:
    row = conn.execute(
        "SELECT confidence FROM thread_links WHERE thread_id = ? AND linked_thread_id = ?",
        tuple(sorted((a, b))),
    ).fetchone()
    return row[0] if row else None


def _explain_close(conn: sqlite3.Connection, closed: str, late: str) -> dict:
    """How `closed` got done. Numbers and category names only."""
    by = conn.execute("SELECT auto_closed_by FROM threads WHERE id = ?", (closed,)).fetchone()[0]
    _, later = links.pair_order(conn, closed, by or late)
    return {
        "via": "pair" if by else "item",
        "confidence": _pair_confidence(conn, closed, by or late),
        "later_category": links.later_category(conn, later),
    }


def _explain_blocked(conn: sqlite3.Connection, settings: Settings, e: str, late: str) -> dict:
    """Why auto_close left the 'resolved' pair open. Numbers and rule/category names only."""
    earlier, later = links.pair_order(conn, e, late)
    confidence = _pair_confidence(conn, e, late)
    return {
        "rule": links.close_blocker(conn, settings, earlier, later, confidence, BASE_TS),
        "confidence": confidence,
        "later_category": links.later_category(conn, later),
    }


def run_case(
    case: dict,
    llm,
    settings: Settings,
    workdir: Path,
    triage_mode: bool = False,
    others: list[dict] | None = None,
) -> CaseResult:
    """`others` (--distractors): the other cases of the set; their earlier threads are loaded
    as open, triaged items next to this case's, and the triage call lists them all."""
    e, late = case["earlier"]["thread_id"], case["later"]["thread_id"]
    case_of = {o["earlier"]["thread_id"]: o["id"] for o in others or ()}
    if case["earlier"]["subject"] == case["later"]["subject"]:
        raise ValueError(f"case {case['id']}: both threads have the same subject")
    conn = db.connect(workdir / f"{case['id']}.db")
    try:
        _load_case(conn, OWNER_DEFAULT, case)
        for other in others or ():
            _load_case(conn, OWNER_DEFAULT, other, ("earlier",))
        if triage_mode:  # earlier: an open item triaged before; later: the new mail to triage
            with conn:
                conn.execute(
                    "UPDATE threads SET triaged_at = ?, links_checked_at = ? WHERE id = ?",
                    (BASE_TS, BASE_TS, e),
                )
                for other in others or ():
                    conn.execute(
                        "UPDATE threads SET triaged_at = ?, links_checked_at = ? WHERE id = ?",
                        (BASE_TS, BASE_TS, other["earlier"]["thread_id"]),
                    )
                conn.execute(
                    "UPDATE threads SET category = NULL, triaged_at = NULL WHERE id = ?", (late,)
                )
        # same order as refresh_links: content-label stored mail, then re-label the thread
        links.backfill_content_labels(conn, settings.link_shared_domains)
        links.label_thread(conn, late, settings.link_shared_domains)
        cands = links.find_candidates(
            conn, late, settings.link_window_days, settings.link_max_candidates
        )
        res = CaseResult(case["id"], case["kind"], case.get("scenario", ""))
        mine = [c for c in cands if c.thread_id == e]
        res.candidate = res.labels = bool(mine)
        if mine:
            same = any(k in links.SENDER_KINDS for k, _ in mine[0].shared)
            res.admitted_by = "same-sender" if same else "cross-sender"
        if triage_mode:
            real_open_items = triage.open_items
            if others is not None:
                triage.open_items = shuffled_open_items()
            try:
                runs = [triage.triage_pending(conn, llm, settings)]
                if not runs[0].failed:  # next cycle: the item a `settles` link re-queued
                    runs.append(triage.triage_pending(conn, llm, settings))
            finally:
                triage.open_items = real_open_items
            named = {n for run in runs for ids in run.named.values() for n in ids}
            res.llm = e in named
            res.wrong_targets = sorted(case_of[t] for t in named - {e})
            res.candidate = res.labels or res.llm
            if res.llm and not res.labels:
                res.admitted_by = "llm"
        else:
            links.refresh_links(conn, llm, settings, late)
            # what triage_pending does once the item is triaged (the fixture sets the category)
            _, members = links.regroup(conn, late)
            links.auto_close(conn, settings, members, now=BASE_TS)
        res.llm_calls = getattr(llm, "calls", 0)
        res.llm_errors = getattr(llm, "errors", 0)

        def stored_link(tid: str) -> dict | None:
            row = conn.execute(
                "SELECT verdict FROM thread_links WHERE thread_id = ? AND linked_thread_id = ?",
                tuple(sorted((tid, late))),
            ).fetchone()
            return {"verdict": row[0], "resolves": row[0] == "resolved"} if row else None

        res.link = stored_link(e)
        res.linked = res.link is not None and res.link["verdict"] in ("related", "resolved")
        res.would_close = res.linked and case["earlier"]["category"] in CLOSABLE
        done = conn.execute("SELECT done FROM threads WHERE id = ?", (e,)).fetchone()
        res.closed = bool(done and done[0])
        if res.closed:
            res.close = _explain_close(conn, e, late)
        elif case["kind"] == "positive" and res.link and res.link["resolves"]:
            res.blocked = _explain_blocked(conn, settings, e, late)
        for other in others or ():
            tid = other["earlier"]["thread_id"]
            row = conn.execute("SELECT done FROM threads WHERE id = ?", (tid,)).fetchone()
            if not (row and row[0]):
                continue
            # a positive's twin copy is the request this mail does settle
            twin = case["kind"] == "positive" and same_request(case, other)
            link = stored_link(tid) or {"verdict": None, "resolves": None}
            entry = {"id": other["id"], **link, **_explain_close(conn, tid, late)}
            (res.twin_closes if twin else res.wrong_closes).append(entry)
        return res
    finally:
        conn.close()


def run_eval(
    llm_factory,
    cases: list[dict],
    settings: Settings | None = None,
    triage_mode: bool = False,
    distractors: bool = False,
) -> Report:
    """`llm_factory(case)` returns the LLM for one case (a fresh fake, or the shared real one).
    `triage_mode`: replay through triage with `[links] llm_candidates` on (see module doc).
    `distractors` (needs triage_mode): list the other cases' earlier threads in each triage call.
    """
    if distractors and not triage_mode:
        raise ValueError("distractors need triage_mode")
    settings = replace(settings or Settings(), link_auto_close=True)
    if triage_mode:
        settings = replace(settings, link_llm_candidates=True)
    report = Report(triage=triage_mode, distractors=distractors)
    with tempfile.TemporaryDirectory(prefix="eval-linking-") as tmp:
        for case in cases:
            llm = llm_factory(case)
            others = [c for c in cases if c is not case] if distractors else None
            report.results.append(run_case(case, llm, settings, Path(tmp), triage_mode, others))
    return report


def format_report(report: Report) -> str:
    s = report.summary()
    lines = [
        f"cases: {s['positives']} positive, {s['negatives']} negative",
        f"candidate recall : {s['candidate_recall']:.1%}",
        f"link rate        : {s['link_rate']:.1%}",
        f"would-close rate : {s['would_close_rate']:.1%}",
        f"closed (actual)  : {s['closed_rate']:.1%}",
        f"negatives reaching the LLM: {s['negatives_with_candidate']} "
        f"(same-sender {s['negatives_same_sender']}, cross-sender {s['negatives_cross_sender']})",
        f"false links      : {s['false_links']}",
        f"false closes     : {s['false_closes']} "
        f"(negatives closed {s['false_closes_negative_closed']}, "
        f"linked only {s['false_closes_negative_linked_only']}, "
        f"other cases {s['false_closes_distractor']}; actual {s['actual_false_closes']})",
        f"LLM calls        : {s['llm_calls']} ({s['llm_errors']} failed)",
        "",
        "missed positives (no candidate):",
    ]
    missed = [r for r in report._of("positive") if not r.candidate]
    lines += [f"  {r.id} {r.scenario}" for r in missed] or ["  none"]
    lines += ["", "negatives reaching the LLM (admitting rule):"]
    reached = [r for r in report._of("negative") if r.candidate]
    lines += [f"  {r.id} {r.admitted_by} {r.scenario}" for r in reached] or ["  none"]
    if report.triage:
        src = s["recall_by_source"]
        lines += [
            "",
            f"recall by source : labels {src['labels']:.1%}, llm {src['llm']:.1%}, "
            f"both {src['both']:.1%}, combined {src['combined']:.1%}",
            f"LLM-admitted negatives: {s['negatives_llm_admitted']} "
            f"(llm only {s['negatives_llm_only']})",
        ]
        if report.distractors:
            lines.append(
                f"wrong-target picks    : {s['wrong_target_picks']} "
                f"(LLM-admitted incl. wrong-target {s['llm_admitted_incl_wrong_target']})"
            )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument(
        "--fixtures", type=Path, action="append", help="fixture file (repeatable; default: cases)"
    )
    p.add_argument("--json", action="store_true", help="print the summary as JSON")
    p.add_argument(
        "--cases", action="store_true", help="with --json: add per-case results (fixture ids only)"
    )
    p.add_argument(
        "--real", action="store_true", help="use the real LLM (make_llm): one call per candidate"
    )
    p.add_argument(
        "--triage",
        action="store_true",
        help="replay through triage with [links] llm_candidates on (experiment 004)",
    )
    p.add_argument(
        "--distractors",
        action="store_true",
        help="with --triage: list every case's earlier thread of the set in each triage call",
    )
    args = p.parse_args(argv)
    if args.distractors and not args.triage:
        p.error("--distractors needs --triage")
    if args.cases and not args.json:
        p.error("--cases needs --json")
    paths = args.fixtures or [FIXTURES]
    settings = Settings()
    if args.real:
        from mailmind.config import load_settings
        from mailmind.llm import make_llm

        settings = load_settings()
        try:
            real = make_llm(settings)
            preflight(real, settings)
        except LLMError as exc:
            print(f"error: real LLM preflight failed: {exc}", file=sys.stderr)
            return 1
        factory = lambda case: CountingLLM(real)  # noqa: E731
    else:
        factory = FixtureTriageLLM if args.triage else FixtureLLM
    reports = {}
    for path in paths:
        _, cases = load_cases(path)
        reports[path.name] = run_eval(factory, cases, settings, args.triage, args.distractors)
    if args.json:
        out = {n: r.summary() for n, r in reports.items()}
        if args.cases:
            for n, r in reports.items():
                out[n]["cases"] = [c.detail() for c in r.results]
        print(json.dumps(out[paths[0].name] if len(paths) == 1 else out, indent=1))
    else:
        print("\n\n".join(f"== {n}\n{format_report(r)}" for n, r in reports.items()))
    if args.real:
        problems = llm_failures(reports)
        for msg in problems:
            print(f"error: {msg}", file=sys.stderr)
        if problems:
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
