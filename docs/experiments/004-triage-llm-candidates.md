# 004 — The triage call names which open request a new mail settles (LLM candidates)

Status: **built, awaiting the owner-run measurement.** No real LLM was called while building
this; the numbers below the threshold are filled in by a later task from the job result.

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
- **LLM-admitted negatives ≤ 3 per set** (`negatives_llm_admitted`: negatives whose earlier
  thread the triage call named in `settles`).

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
  files `--json` prints one summary per file name. Fake for tests: `FixtureTriageLLM` (names
  exactly the labelled earlier thread when listed and the case resolves).

## Owner-run job (the measurement)
Command, from the repository root on the owner's machine (logged-in Claude Code or
`ANTHROPIC_API_KEY`, the owner's normal `~/.config/mailmind/config.toml`, whose
`[models] triage` model is used for both the triage and the verdict calls; the toggle is
forced on by the script, the config file needs no change):

```
uv run python scripts/eval_linking.py --triage --real --json \
  --fixtures tests/fixtures/linking/cases.json \
  --fixtures tests/fixtures/linking/heldout.json \
  --fixtures tests/fixtures/linking/heldout2.json \
  > docs/experiments/004-result.json
```

- wallMinutes: ~30 (about 180 sequential calls); not exclusive (temp DBs only, the owner's
  mailmind DB is never opened); resultFile: `docs/experiments/004-result.json`.
- Expected cost: **one triage call per fixture case = 104 triage calls** (58 + 22 + 24), plus
  one verdict call per uncached candidate pair. The fake run makes 175 calls in total
  (99 + 37 + 39: 104 triage + 71 verdicts); the real run adds at most one verdict per
  negative the model names (≤ 104 more in the worst case, ~180 expected).

## Setup notes / known limits
- Each case runs in its own temp DB, so the triage call sees exactly one open item (the
  earlier thread, when it is open). In real use up to 40 are listed; the measurement is
  therefore optimistic on precision. A distractor variant (all open earlier threads of a set
  in one DB) is a possible follow-up if the threshold is met.
- Pairs that the labels already linked before triage are merged into the item and are not
  listed again, so `llm` alone mostly counts the label misses and `both` stays near 0 with
  a correct verdict; the threshold is on `combined`.
- Earlier threads triaged `fyi` (some original-set negatives) are not open requests and are
  never listed.
- Fake-run sanity check (not the measurement): combined recall 100% on all three sets,
  0 LLM-admitted negatives, 0 false links; labels-only recall unchanged (96.4% / 90.9% /
  58.3%).

## Results
_To be filled in from `docs/experiments/004-result.json` by a later task._

| set | labels | llm | combined | LLM-admitted negatives | verdict |
|---|---|---|---|---|---|
| original (`cases.json`) | | | | | |
| held-out (`heldout.json`) | | | | | |
| held-out-2 (`heldout2.json`) | | | | | |

## Verdict
_Pending the owner-run job._
