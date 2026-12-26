# 004 — The triage call names which open request a new mail settles (LLM candidates)

Status: **measured 2026-12-26, threshold missed.** No real LLM was called while building
this; the Results and Verdict sections record the later owner-run measurement.

## Hypothesis
Records 002 and 003 show deterministic content labels are precise but miss unseen shapes
(blind held-out-2: 58% candidate recall): payment notices that share only an amount,
reference ids in other formats, access requests. The model that already reads every new
thread during triage can tell which of the owner's few open requests that mail settles, and
generalises where the rules don't, **at no extra LLM call per thread**.

## Acceptance threshold
With labels + llm combined (`recall_by_source.combined`):

- candidate recall **≥ 90% on every fixture set**: original (`cases.json`, 28 pos / 30 neg),
  held-out (`heldout.json`, 11 / 11), held-out-2 (`heldout2.json`, 12 / 12);
- **LLM-admitted negatives ≤ 3 per set**, measured with distractors: the negatives whose
  earlier thread the triage call named in `settles` **plus the wrong-target picks** (the call
  names a different case's earlier thread), i.e. `llm_admitted_incl_wrong_target`
  (= `negatives_llm_admitted` + `wrong_target_picks`).

The owner-run command below also reports `closed_rate` (positives whose request the
production `links.auto_close` actually closed) and `false_closes`. The auto-close goal needs
**`closed_rate` ≥ 0.9 and `actual_false_closes` = 0 on every set** (see Accounting).

## Accounting
`false_closes` is the sum of three parts, each reported on its own:

- `false_closes_negative_closed`: negatives whose request `auto_close` really closed;
- `false_closes_negative_linked_only`: negatives linked to a closable request that stayed
  open (would-close);
- `false_closes_distractor`: other cases' earlier threads closed by the run.

Decision: a link alone does not count against the goal "no false closes on unrelated mail",
because nothing is closed. The goal is gated on `actual_false_closes` (negatives closed +
distractor closes). `false_closes` stays as the stricter count and should still be read: a
linked-only negative is a wrong link (also in `false_links`).

Twin fix: in a positive case, closing the twin case's copy of the same request is not a false
close. The script used to require identical bodies, but 15 twin pairs in `cases.json` and 4 in
`heldout.json` differ in wording (a sign-off, a trailing phrase), so a correct close of the
twin counted as false. Twins are now matched by sender and subject. Distractor counts from
earlier runs are therefore not comparable; `--cases` lists the excluded closes as
`twin_closes`.

Missed on any set: the toggle stays off by default and the code is reverted or left
experimental, as the follow-up task decides. Never tune the prompt against the fixture strings.

## What was built (behind `[links] llm_candidates`, default `false`)
- `config.py`: `[links] llm_candidates = true|false` (`Settings.link_llm_candidates`),
  documented in `EXAMPLE_CONFIG`; non-boolean values are rejected.
- `triage.py`:
  - `open_items()`: the owner's open needs-action / needs-reply threads (not done, not
    snoozed, not linked into another item), latest mail at most 30 days before the triaged
    item's latest mail and not after it, newest first, at most 40, excluding the item's own
    threads. Each is shown as `id | one-line summary (or subject) | sender of its first mail`.
  - The list goes into the user prompt **after** `</thread_data>` as an `<open_items>` block.
    The system prompt gains a paragraph saying `<open_items>` is written by mailmind (trusted)
    and only `<thread_data>` is untrusted. Summaries/senders derive from mail, so delimiter
    tags (`thread_data`, `open_items`) are neutralised in them and in the email text, line
    breaks are collapsed and `|` is replaced, so no field can fake a line, a column or a tag.
  - The triage schema gains a required `settles: [id, ...]` (may be empty). Returned ids are
    validated against the listed ones: unknown ids, non-strings and duplicates are dropped; a
    non-list counts as empty (no retry, so no extra call).
  - Toggle off, or no open items: prompt, system prompt and schema are exactly as before.
  - `triage_pending`: after the (single) triage call, named ids go to
    `links.refresh_links(..., named=settles)`, i.e. the **normal per-pair verdict**; nothing
    is ever closed directly. A new link regroups and sends the merged item back to triage,
    like `_retry_links` does. `TriageRun.named` records the validated ids per thread.
- `links.py`: `find_candidates(..., named=())` merges the named ids in as candidates tagged
  `source` = `llm` (or `both` when the labels found them as well; label-only ones are
  `labels`). Noise threads and the thread itself are dropped; at most `max_candidates`
  llm-only ones are added after the label candidates.
- `scripts/eval_linking.py --triage`: replays each case through `triage.triage_pending` with
  the toggle on (earlier thread = an open, triaged item; later thread = the untriaged new
  mail). Reports `recall_by_source` (`labels`: found by `find_candidates` before triage;
  `llm`: named by the triage call; `both`: both; `combined`: either),
  `negatives_llm_admitted` and `negatives_llm_only`. `--fixtures` is repeatable; with several
  files `--json` prints one summary per file name. `--distractors` (with `--triage`): each
  case's DB also holds the earlier threads of the set's other cases (open, triaged); the
  triage call lists the eligible ones (30-day window as in production), shuffled with a fixed
  seed and capped at 40. Adds `wrong_target_picks` and `llm_admitted_incl_wrong_target`. Fake for tests: `FixtureTriageLLM` (names
  exactly the labelled earlier thread when listed and the case resolves).

## Owner-run job (the measurement)
Command, from the repository root on the owner's machine (logged-in Claude Code or
`ANTHROPIC_API_KEY`, the owner's normal `~/.config/mailmind/config.toml`, whose
`[models] triage` model is used for both the triage and the verdict calls; the toggle is
forced on by the script, the config file needs no change):

```
uv run python scripts/eval_linking.py --triage --distractors --real --json --cases \
  --fixtures tests/fixtures/linking/cases.json \
  --fixtures tests/fixtures/linking/heldout.json \
  --fixtures tests/fixtures/linking/heldout2.json \
  > docs/experiments/004-result.json
```

- **Privacy rule:** the result records aggregate numbers (counts and rates) and, with
  `--cases`, per-case diagnosis by fixture case id (scenario, flags, verdict names). Never
  copy subjects, senders or bodies from the owner's mail into the result, this record or
  any commit. The result file stays gitignored (`docs/experiments/*-result*.json`); commit
  only a hand-written summary.
- `--distractors` is the realistic measurement: in real use up to 40 open items are listed,
  so the triage call can pick the wrong one. The threshold counts wrong-target picks as
  LLM-admitted negatives (`llm_admitted_incl_wrong_target`).
- A link made from `settles` is closed on the next triage pass, so the script runs that pass
  too (one more triage call per such case), as production does.
- wallMinutes: ~40 (about 104-130 triage + up to ~140 verdict calls, sequential); not exclusive (temp DBs only, the owner's
  mailmind DB is never opened); resultFile: `docs/experiments/004-result.json`.
- Expected cost: one triage call per fixture case (58 + 22 + 24 = 104), one more per case
  linked through `settles`, plus one verdict call per uncached candidate pair. The fake run
  with `--distractors` makes 252 calls in total (145 + 51 + 56: 111 triage + 141 verdicts,
  more verdicts than without distractors because the other cases' earlier threads add label
  candidates); the real run adds one verdict per wrong or negative pick.

## Setup notes / known limits
- Without `--distractors` each case runs in its own temp DB, so the triage call sees exactly
  one open item and the measurement is optimistic on precision; use `--distractors` for the
  owner-run job. With it the list holds the case's earlier thread plus the other cases'
  earlier threads that are open and inside the 30-day window (a set has 22-58 cases, so the
  40 cap can bite on `cases.json`; a capped-out own thread counts as a miss).
- Pairs that the labels already linked before triage are merged into the item and are not
  listed again, so `llm` alone mostly counts the label misses and `both` stays near 0 with
  a correct verdict; the threshold is on `combined`.
- Earlier threads triaged `fyi` (some original-set negatives) are not open requests and are
  never listed.
- Fake-run sanity check (not the measurement, with `--distractors`): combined recall 100% on
  all three sets, 0 LLM-admitted negatives, 0 wrong-target picks; labels-only recall unchanged (96.4% / 90.9% /
  58.3%).
- Fake-run closes: `closed_rate` 1.0 and `false_closes` 0 on all three sets with `--triage`
  (with and without `--distractors`); plain mode (labels only) closes 96.4% / 90.9% / 58.3%.
  A fake run proves the plumbing and the close rules, **not the model**.
- Twin cases start from the same request (a resolved and an unresolved variant; same sender
  and subject, the wording may differ). With `--distractors`, a positive case closing its
  twin's copy is not counted as a false close; every other close of another case's thread is.
  `wrong_target_picks` still counts a named twin copy (the threshold definition is unchanged).

## Results
Run 2026-12-26 by the owner's helper on main `9162a29`: real Claude, the owner's config,
`--triage --distractors --real`, 0 LLM errors. The three fixture sets ran as separate processes
in parallel; otherwise as the documented command. Only the aggregates below are available
(no per-case detail; labels-only and llm-only recall are not recorded). "LLM-admitted
negatives" is `llm_admitted_incl_wrong_target`.

| set | closed_rate | false_closes | combined recall | LLM-admitted negatives | false_links | LLM calls |
|---|---|---|---|---|---|---|
| original (`cases.json`) | 0.857 | 18 | 1.0 | 0 | 5 | 145 |
| held-out (`heldout.json`) | 0.818 | 7 | 1.0 | 3 | 1 | 55 |
| held-out-2 (`heldout2.json`) | 0.75 | 2 | 0.917 | 4 | 2 | 58 |

## Verdict
**Missed.**

| set | candidate-recall threshold | auto-close threshold |
|---|---|---|
| original (`cases.json`) | met | missed |
| held-out (`heldout.json`) | met | missed |
| held-out-2 (`heldout2.json`) | missed | missed |

- Candidate recall (combined ≥ 90% and LLM-admitted negatives ≤ 3 on every set): missed.
  held-out-2 has 91.7% recall but 4 LLM-admitted negatives (> 3).
- Auto-close goal (`closed_rate` ≥ 0.9 and `false_closes` = 0 on every set): missed on all
  three sets.
- `[links] llm_candidates` stays `false` by default. The code stays in as experimental,
  behind the toggle.

Observation: on `cases.json` the triage call named 0 wrong targets and admitted 0 negatives,
yet there were 18 false closes and 5 false links. So most false closes are not from `settles`
picks: they come from the per-pair verdict / `auto_close` path, or from other cases' earlier
threads (distractors) being closed (`wrong_closes`). `false_closes` also counts negatives that
were only linked (`would_close`), not just ones actually closed (`Report.summary` in
`scripts/eval_linking.py`). Which cases are affected is unknown until a per-case diagnosis
(a separate task).
