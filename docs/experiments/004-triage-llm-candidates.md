# 004 — The triage call names which open request a new mail settles (LLM candidates)

Status: **measured 2026-12-26 (two runs), threshold missed.** No real LLM was called while building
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
twin counted as false. Twins are matched by sender and subject (or `same_request_as`).
Since TASK-8 (see the end of this record) `--distractors` does not load twins of the case's own
request at all, so there is nothing to exclude and `twin_closes` is gone from `--cases`.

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
  case's DB also holds the earlier threads of the set's other cases (open, triaged), except
  twins of its own request (see Accounting); the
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
  with `--distractors` makes 189 calls in total (107 + 38 + 44; without them 100 + 38 + 44, the
  difference being label candidates among other cases' earlier threads); the real run adds one
  verdict per wrong or negative pick.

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
  and subject, the wording may differ). With `--distractors`, no case loads a twin of its own
  request; every close of another case's thread counts as a false close.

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

### Run 2
Run 2026-12-26 with the owner's helper on main `307cad1`: real Claude, the owner's config,
`--triage --distractors --cases --real`, 0 LLM errors, the three sets as separate processes.

| set | closed_rate | actual_false_closes | false_closes (incl. linked-only) | combined recall | LLM-admitted negatives (incl. wrong-target) |
|---|---|---|---|---|---|
| original (`cases.json`) | 0.786 | 4 (1 negative, 3 distractor) | 7 | 1.0 | 0 |
| held-out (`heldout.json`) | 0.636 | 2 (both distractor) | 3 | 1.0 | 3 |
| held-out-2 (`heldout2.json`) | 0.75 | 0 | 2 | 0.917 | 4 |

Per case (fixture ids only):

- The actual false closes come from three cases. p06's later mail closed n06's earlier thread.
  n29's later mail closed its own earlier thread and p04's and n04's. h-n10's later mail closed
  h-p06's and h-n06's earlier threads (the two share one earlier mail).
- Recall is not the problem (combined about 1.0); the close step is. Of the 13 positives that
  stayed open, 10 had the stored verdict `resolved`: p03, p07, p08, p16, p17, p26, h-p03, h-p10,
  h-p11, h2-p09. Run 2 did not record which `auto_close` rule stopped them.

### Run 3
Run 2026-12-28 by the owner's helper on main `332bca8`: real Claude, the owner's config,
`--triage --distractors --cases --real`, 0 LLM errors, 192 calls, the three sets as separate
processes. This is the first real run after `item-has-other-requests` and the twin fix (TASK-8),
so it is comparable to neither run 1 nor run 2.

| set | closed_rate | actual_false_closes | false_closes (incl. linked-only) |
|---|---|---|---|
| original (`cases.json`) | 0.786 | 0 | 3 |
| held-out (`heldout.json`) | 0.727 | 0 | 1 |
| held-out-2 (`heldout2.json`) | 0.667 | 0 | 2 |

- No-false-close part of the goal (`actual_false_closes` 0): met on all three sets.
  `closed_rate` ≥ 0.9: missed on all three.
- The 13 of 51 positives that stayed open, by `blocked` rule (fixture ids):

| `blocked` | positives | detail |
|---|---|---|
| `later-asks-something` | 8: p07, p15, p17, p23, h-p03, h-p11, h2-p01, h2-p09 | all `resolved`, confidence 0.90-0.98 |
| `low-confidence` | 2: p03, p12 | both 0.80 |
| verdict only `related` | 2: h-p06, h2-p11 | |
| not linked | 1: h2-p10 | |

- What-if arithmetic for the owner's decision (no change made):
  - If `later-asks-something` no longer blocked a `resolved` pair, `closed_rate` would be
    26/28 = 0.929 (original), 10/11 = 0.909 (held-out) and 10/12 = 0.833 (held-out-2).
  - Lowering `auto_close_confidence` to 0.80 as well gives 28/28 on `cases.json` only.
  - held-out-2 needs at least 11/12, so it would also need h2-p10 or h2-p11 fixed.
  - These figures are upper bounds: `links.close_blocker` reports only the first rule that blocks
    a pair, so removing one does not show that no other condition (e.g. `later-from-owner` or
    `item-has-other-requests`, both checked after `later-asks-something`) would block the same
    pair, and they say nothing about new false closes, which only another real run can measure.
  - Any rule change needs another real run to check false closes.
- Update (TASK-30): the owner decided on 2026-12-28 to close such a pair and keep the new ask
  open. `later-asks-something` no longer exists: when the later mail is needs-action/needs-reply,
  `auto_close` closes the earlier request only and the later thread stays open (design note §3).
  One guard is new: `judged-in-other-order` (a verdict never closes the thread that was the later
  one when it was judged). The other rules, the thresholds and the prompts are unchanged. With the scripted fake
  answering needs-action for every later mail (`--triage --distractors`), `closed_rate` is 1.0
  and `actual_false_closes` 0 on all three sets. **No real-model run has measured this change**;
  the run 3 numbers and the verdict below stand.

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

Run 2 (2026-12-26): **missed** on all three sets (`closed_rate` < 0.9); the toggle stays off.

Run 3 (2026-12-28): missed (closed_rate); no actual false closes; the toggle stays off.

## Offline analysis of run 2 (no model calls)

The eval with `--cases` now reports `blocked` (first blocking `auto_close` rule from
`links.close_blocker`, which `auto_close` itself uses; confidence; later category) and, for
every actual close, `close` / `via`, confidence and later category (see the module doc). Run 2
predates this, so the causes below are what a real run has to confirm.

### The 10 `resolved` positives that stayed open
Ruled out from the fixtures: the window and ordering rules (every later mail is 1 to 3 days
newer), the earlier thread's category (all needs-action / needs-reply) and owner-sent later
mail (none). What can still apply, with the cases whose mail shape makes it plausible
(a hypothesis, not a measurement):

| rule | to confirm in a real run |
|---|---|
| `low-confidence` (< 0.85) | possible for all 10; p03 is a likely one (the reply names another day and time than the request) |
| `later-noise` | automated notices: p07, p08, p17, h-p10 |
| `later-asks-something` (needs-action / needs-reply) | invitations p16, h-p10; replies p03, p26, h-p03, h-p11; h2-p09 (quotes the request) |

A later thread merged into another item is judged by that item's category, so it shows up
under the last two rules. A `rule` of null would mean `auto_close` never saw the verdict.

### False closes
- **n29** (own thread, 61 days old): the window rule did hold for n29's own pair. The close
  of p04's or n04's pair runs `state.mark_done` on the **whole linked item**, and n29's older
  invoice is in that item (same sender). Reproduced with a fake: n29's own pair only
  `related`, its earlier thread still done (`via: item`). This is production behaviour, as the
  `auto_close` docstring describes it ("its whole linked item"), not an eval error, so it is
  left unchanged. It does mean that rules 1, 2 and 6 do not protect the other requests in an
  item. The p04 and n04 closes themselves are model verdicts: a stale copy of an invoice was
  taken to settle them.
- **p06 -> n06**: fixture ambiguity. Both earlier mails come from the same sender and ask to
  pay invoice HL-5521 (USD 36.00), and p06's later mail is the payment of exactly that. n06
  now declares `same_request_as: p06`, so this close counts under `twin_closes`. No mail text
  changed. Run 2's numbers above use the old accounting; under the new one `cases.json` would
  have 3 actual false closes, not 4.
- **h-n10**: reported as a model false close (a "signed and filed" notice closing a "signing
  appointment" request). For the owner: the notice is for the Becker lease agreement, and the
  appointment in h-p06 / h-n06 is to sign a lease at Becker's office, so the close can be
  argued either way. The fixture is unchanged.

### What the evidence justifies
No change to thresholds, rules or prompts yet: nothing shows which rule blocks the 10
positives. Next step: an owner-run repeat of the command above, then decide from `blocked`
(lower `auto_close_confidence`, or change how the later category gates the close). One
candidate change does not depend on that run, for the owner to decide: have an auto-close
skip (or apply its rules to) the other open requests of a linked item.

Update (2026-12-26): on the owner's decision, `auto_close` now skips the close when the linked
item has another open request (blocking rule `item-has-other-requests`), so the n29 `via: item`
close above no longer happens. Not yet measured with a real model; the numbers above predate it.
It also lowers `closed_rate` with `--distractors`: a positive whose request has a verbatim twin in
another case now has two open requests in its item and stays open. With the scripted fake: 17/28,
6/11 and 6/12 positives closed (before: all), below the 0.9 threshold above, which is unchanged.

### Twins are no longer distractors (TASK-8, 2026-12-26)
A twin in the case's DB was this case's own request stored twice, an eval artifact: the copy was
linked into the item as a second open request and rule `item-has-other-requests` skipped the
close whatever the model did. `scripts/eval_linking.py --distractors` now leaves twins of the
case's own earlier thread (`same_request`) out; the other distractors stay, and `auto_close`, the
thresholds and the prompts are unchanged. A negative case keeps its own copy of the request, so
closing it still counts (`false_closes_negative_closed`).

- **Earlier `--distractors` numbers (runs 1 and 2, and the fake's 17/28, 6/11, 6/12 above) are
  not comparable** with numbers from now on: the lists, the wrong-target picks, the closes and
  the call counts differ.
- Scripted fake, `--triage` with and without `--distractors`: `closed_rate` 1.0 and
  `actual_false_closes` 0 on all three sets (pinned in `tests/test_eval_linking.py`).
- **No real-model run has measured this change**; the verdict above stands.
- Known limit: two copies of *another* case's request are both still loaded. If they end up in
  one item, rule `item-has-other-requests` keeps it open, so distractor false closes can be
  understated compared with a mailbox that holds that request once.
