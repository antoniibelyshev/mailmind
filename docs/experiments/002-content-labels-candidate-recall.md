# 002 — Content labels for cross-sender candidate recall (design §1)

## Hypothesis
Deterministic content labels (reference numbers, resolved dates/times, participants, org names
incl. forwarded-from parties, rare subject tokens) let the cross-sender candidate search find
≥ 93% of the request→resolution pairs while keeping most hard negatives away from the LLM.

**Acceptance threshold** (from the task): candidate recall ≥ 93% (26/28) on the original
positives and ≥ 80% on the held-out positives, with at most 10/30 original negatives and at
most a third of the held-out negatives reaching the LLM. Missed → revert the code, land only
this record.

## Setup
- Fixtures: `tests/fixtures/linking/cases.json` (28 positive / 30 negative, from 001) and the
  new held-out set `tests/fixtures/linking/heldout.json` (11 positive / 11 negative). The
  held-out set was written and committed (`3462458`) **before** the extractors were run or
  tuned. It uses other vendors, es/fr/nl/de mail, ISO, dd/mm, d.m. and relative dates, a 12h
  clock and reply-only confirmations (with and without the quoted original).
- Runner: `uv run python scripts/eval_linking.py [--fixtures …]`, fake LLM (deterministic, one
  run each). No real LLM was called.
- Base: `main` @ `f1998d8` (main's script and code, run from an exported copy).
- Branch: implementation commit `c863cb9` (reverted in the next commit, see Verdict). Summary
  of what it did:
  - `links.derive_content_labels`: `ref` (letter-prefixed ids `INV-20418`, `#4412`, bare
    numbers with ≥ 4 digits that are not dates, years, amounts or ranges); `datetime`
    (weekdays en/de/fr/es/nl, `d.m.`, `d/m[/y]`, ISO, `21 June`, `January 31, 2027`,
    `the 9th`, resolved against the message date to a day plus `THH` when a time follows
    within 25 chars; kept only from 7 days before to 366 days after the message; a weekday
    equal to the message's own weekday gets both today and +7 days); `person` (party
    addresses, person-like display names, capitalised name pairs in the body, `From:` lines
    of forwarded mail and `… <addr> wrote:` quote headers); `org` (non-shared party domains,
    display names and capitalised phrases after `to/from/with/at/bei/aan/a/…`, as the joined
    name plus words ≥ 4 chars); `subj` (≤ 6 subject words after stripping `Re:/Fwd:/Accepted:`,
    stopwords, dates and ids). At most 30 labels per message. The owner (addresses and names
    from SENT mail) is never a label; To/Cc are only used when the owner is known; SENT mail
    gets no content labels.
  - Stored in `message_labels` under the new kinds (no schema change) by `label_thread`
    (called by `refresh_links`), plus `backfill_content_labels`, a rowid watermark in
    `sync_state` that labels existing mail once and newly synced mail on the next link
    refresh. `store_labels` was narrowed to replace only sender kinds.
  - `find_candidates`: the same-sender path is unchanged. A pair that shares only content
    labels is a candidate if the other thread is **earlier**, open (not done, not snoozed),
    `needs-action`/`needs-reply`, within 30 days (at most `window_days`), and shares a `ref`
    or scores ≥ 4 (ref 5 each; datetime 3 with hour / 2 day-only, once; person 2 once; org 2
    once; subj 1 each).
  - The eval runs `backfill_content_labels` before `label_thread`, as `refresh_links` does.
  - Tests: 295 passed on `c863cb9` (`tests/test_links_content.py`: extractor, owner, cap,
    backfill and candidate-rule tests; task-25's `tests/test_links.py` unchanged and passing).

## Results

| fixture set | metric | base (main) | branch, first run | branch, final |
|-------------|--------|-------------|-------------------|---------------|
| original | candidate recall | 35.7% (10/28) | 78.6% (22/28) | **89.3% (25/28)** |
| original | negatives reaching the LLM | 13 / 30 | 13 / 30 | **13 / 30** |
| original | LLM calls | 23 | 35 | 38 |
| held-out | candidate recall | 0.0% (0/11) | 90.9% (10/11) | **90.9% (10/11)** |
| held-out | negatives reaching the LLM | 1 / 11 | 4 / 11 | **4 / 11** |
| held-out | LLM calls | 1 | 14 | 14 |

False links / false closes: 0 / 0 everywhere (the fake LLM answers from labels; this says
nothing about a real model).

"First run" is the first implementation as written, before looking at any per-case result.
Between the first and final run, four general fixes were made after inspecting the misses
in **both** sets (so the final held-out number is no longer fully blind; the first-run
held-out number is):
1. a bare reference followed by a sentence period (`order 55120.`) was rejected as if it
   were a decimal;
2. org/person phrases were matched across a line break (`to Veloshop\nYou paid`);
3. `Dr.` broke an org mention (`bei Dr. Weiss`);
4. a weekday named on the same weekday as the message resolved only to +7 days; now it is
   both today and +7 days (ambiguous).

Plus one fix with no effect on the numbers: date ranges such as `12-14 Nov` were read as
reference `1214`.

Missed positives (final): p09 (Calendly onsite: org + one subject word = 3, no date in the
request), p15 (DocuSign contract: only the subject word `contract` is shared; `Fairwind` is
in the later subject but not after a preposition), p19 (Zola RSVP: date + `rsvp` = 3),
h-p09 (carrier hand-in for a return: org + `parcel` = 3).

Negatives reaching the LLM (final):
- original: n01, n03, n09, n10, n11, n12, n20, n22, n23, n26, n27, n29, n30. **All 13 come
  through the unchanged same-sender path** (the same 13 as on main). The new cross-sender
  rule added none.
- held-out: h-n01 (same utility, other period: org + person + subject word = 5), h-n03
  (reply that declines, with the quoted original), h-n08 (same shop newsletter, same-sender
  path), h-n11 (same slot + shared subject word `site` = 4).

Counterfactual (computed from the stored labels on `c863cb9`, **not implemented**): if
same-sender pairs had to meet the cross-sender rule too, original recall would be 23/28 and
negatives 5/30; held-out recall 10/11, negatives 4/11.

## Verdict
**Threshold missed** → the code change is reverted on the branch; this record and the
held-out fixtures land.

| criterion | target | measured | |
|-----------|--------|----------|-|
| original recall | ≥ 93% (26/28) | 89.3% (25/28) | missed |
| held-out recall | ≥ 80% | 90.9% (10/11) | met |
| original negatives at the LLM | ≤ 10/30 | 13/30 | missed |
| held-out negatives at the LLM | ≤ 1/3 (≤ 3/11) | 4/11 | missed |

The hypothesis holds in part. Content labels lift cross-sender recall from 36% to 89% on the
original set and from 0% to 91% on unseen shapes, without adding any original negative. The
negative budget cannot be met as the task is scoped, though: the 13 original negatives
already reach the LLM through the task-25 same-sender path. That path must stay unchanged
(its tests pin that any shared domain label is a candidate, e.g. a same-domain newsletter),
so ≤ 10/30 needs a same-sender rule change. The counterfactual shows this would cost two
same-domain positives (p20, p25).

## Next steps (for the owner / coordinator)
1. Decide whether same-sender candidates may also require content support (counterfactual:
   5/30 negatives, -2 positives), which means changing task-25 tests on purpose; or relax the
   negative budget to count only cross-sender negatives.
2. The remaining recall misses need a weaker rule than design §1 (org + one subject word or
   date + one subject word = 3). Lowering the threshold to 3 would also admit h-n02, h-n05,
   h-n09, n08 and n17 (slot-only matches). One option: treat `In-Reply-To`/Gmail-thread
   evidence as strong, as the design's open question 3 suggests.
3. To revive the implementation: `git cherry-pick c863cb9` (the extractors, storage, backfill
   and tests are complete and pass on their own).
