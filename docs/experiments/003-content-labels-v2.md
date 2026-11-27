# 003 — Content labels v2: reply/quote evidence and subject orgs (cross-sender recall)

## Hypothesis
The content labels of experiment 002 (`c863cb9`, reverted on main by `4c56fa5`) plus two
general signals — reply/quote evidence (In-Reply-To/References or a quoted original pointing
at the earlier thread's message) and org names anywhere in the later mail's subject — reach
≥ 93% cross-sender candidate recall without the cross-sender rule adding more than a few hard
negatives. Negatives admitted by the unchanged same-sender path (task-25) are out of scope: the
LLM verdict guards them.

**Acceptance threshold** (from the task): original recall ≥ 93% (26/28), held-out ≥ 80%,
held-out-2 **first run** ≥ 80%; negatives added by the cross-sender rule ≤ 2/30 original and
≤ 3 per held-out set. Missed → revert the code on the branch, land only this record and the
fixtures.

## Setup
- Fixtures: `cases.json` (28 pos / 30 neg), `heldout.json` (11 / 11, from 002, no longer
  blind) and the new **`heldout2.json` (12 / 12)**, written and committed (`953d138`) before
  the 002 code was cherry-picked or any extractor touched. New shapes: replies whose subject
  changed but whose `In-Reply-To`/`References` point at the earlier message (fixtures carry an
  optional `message_id` on the earlier and `in_reply_to`/`references` on the later mail),
  Outlook-style and `>` quoted originals, the earlier party named at the start of the later
  subject, pt/it mail, alphanumeric booking codes, meter ids, hyphenated order numbers, and
  matching negatives (reply that postpones, quote of a different mail, forward that asks a
  follow-up question, same org in a newsletter subject, similar org name, other codes/slots).
- Runner: `uv run python scripts/eval_linking.py --fixtures …`, fake LLM (deterministic, one
  run each). No real LLM was called.
- Base: `main` @ `b7c625d`.
- Branch (both reverted, see Verdict):
  - `965cc05` = `git cherry-pick c863cb9` (content labels, storage, backfill, tests; unchanged).
  - `7ae2455` = the new signals:
    - **Header labels**: `mime.parse_message` returns `rfc822_msgid`, `in_reply_to`,
      `references`; `upsert_message` stores them via `links.store_header_labels` as
      `message_labels` kinds `mid` (own Message-ID) and `re` (In-Reply-To + last 20
      References ids). No schema change / migration (mail synced before the change has none;
      the raw headers are not stored anywhere else).
    - **Quote labels**: `split_quotes` cuts a body at the first `>` line, `On … wrote:` line,
      `---- … ----` separator / `Begin forwarded message:`, or Outlook `From:` + `Sent:/Date:/To:`
      header block, and drops leading header lines of each quote. `body` = hash of the first
      10 words of the own text, `quote` = hash of the first 10 words of each quoted original
      (≤ 5; texts under 10 words get none). Stored with the content labels, also for SENT mail.
    - **Subject orgs**: `sorg` = org forms of capitalised phrases anywhere in the subject
      (stopwords, generic/legal words and tokens with digits dropped; owner's org excluded).
    - `find_candidates` matches these directionally (later `re` ↔ earlier `mid`, `quote` ↔
      `body`, `sorg` ↔ `org`); `re`/`quote` admit a cross-sender pair like a shared `ref`
      (score 5 each); a subject org counts 3 instead of org's 2 (once). The same-sender path,
      the threshold 4 and the 30-day/open/closable conditions are unchanged.
    - `eval_linking.py` reports, per negative reaching the LLM, whether the same-sender or the
      cross-sender rule admitted it (summary keys `negatives_same_sender` /
      `negatives_cross_sender`).
  - Tests: 302 passed on `7ae2455` (new tests for header labels, quote splitting/fingerprints,
    subject orgs, In-Reply-To and quote candidates, scoring, eval breakdown; task-25's
    `tests/test_links.py` unchanged and passing). One test in `test_eval_linking.py` that used
    p15 as "always missed" was switched to p19, which is still missed.

## Results

Candidate recall (positives) and negatives reaching the LLM, split by the admitting rule
(same-sender / cross-sender). On main every candidate comes from the same-sender path.

| fixture set | metric | base (main) | 002 revived (`965cc05`) | branch (`7ae2455`) |
|-------------|--------|-------------|-------------------------|--------------------|
| original | candidate recall | 35.7% (10/28) | 89.3% (25/28) | **96.4% (27/28)** |
| original | negatives at the LLM (same / cross) | 13 (13 / 0) | 13 | **13 (13 / 0)** |
| original | LLM calls | 23 | 38 | 40 |
| held-out | candidate recall | 0.0% (0/11) | 90.9% (10/11) | **90.9% (10/11)** |
| held-out | negatives at the LLM (same / cross) | 1 (1 / 0) | 4 | **4 (1 / 3)** |
| held-out | LLM calls | 1 | 14 | 14 |
| held-out-2 | candidate recall | 0.0% (0/12) | 33.3% (4/12) | **58.3% (7/12)**, first run |
| held-out-2 | negatives at the LLM (same / cross) | 0 (0 / 0) | 2 | **3 (0 / 3)** |
| held-out-2 | LLM calls | 0 | 6 | 10 |

False links / false closes: 0 / 0 everywhere (the fake LLM answers from labels; this says
nothing about a real model). The 002-revived column for held-out-2 was read as a summary only
(no per-case output) before the new signals were written, to keep the set blind.

**Held-out-2 first run = 58.3% (7/12)** is the blind result. It was run once, after the
implementation was final on the original and held-out sets. Afterwards a unit test exposed one
bug (a `---- Forwarded message ----` separator directly followed by a `From:`/`Date:` header
block opened an empty extra quote); the fix changed no eval number (same 27/28, 10/11, 7/12).
No tuning against held-out-2 was done.

Missed positives (branch):
- original: p19 (Zola RSVP: date + `rsvp` = 3). p09 and p15 are now found via the subject
  org (`Raven HQ`, `Fairwind`: 3 + one subject word = 4).
- held-out: h-p09 (carrier hand-in for a return: org + `parcel` = 3).
- held-out-2:
  - h2-p04 (`Greenleaf Gardens: payment sent` after an overdue notice): subject org 3 alone;
    the amount `180.00` is not a label → 3.
  - h2-p05 (it refund): subject org 3; the ref is `662190` in the request but `RIMB-662190`
    in the bank mail, normalised to different values → 3.
  - h2-p07 (meter reading): the meter id `1EBZ0099` starts with a digit and is not a ref;
    the utility and the portal share no org → 0.
  - h2-p08 (file-sharing access request → requester thanks): person + `access` = 3.
  - h2-p10 (rail booking): `TL8K2Q` (letters and digits mixed) is not a ref → 0.

Found on held-out-2 by the new signals: h2-p01 and h2-p11 (In-Reply-To with a new subject),
h2-p02 (References chain only), h2-p03 (Outlook quote), h2-p09 (`>` quote); h2-p06 and h2-p12
carry no reply evidence and were found by content labels.

Negatives reaching the LLM (branch):
- original: n01, n03, n09, n10, n11, n12, n20, n22, n23, n26, n27, n29, n30 — all 13
  same-sender (identical to main). Cross-sender added: **0**.
- held-out: h-n08 same-sender; cross-sender **3**: h-n01 (same utility, other period:
  org + person + subject word), h-n03 (reply that declines, quoting the original), h-n11
  (same slot + `site`). Same three as in 002.
- held-out-2: cross-sender **3**: h2-n01 (In-Reply-To reply that postpones), h2-n12 (forward
  quoting the request and asking a follow-up), both admitted by reply evidence as designed
  (the verdict must say "not settled"); h2-n03 (quotes a *different* mail of the requester):
  not admitted by the quote match but by 002's person + org from the quoted `From:` header
  = 4.

## Verdict
**Threshold missed** → both code commits are reverted on the branch (`git revert`); this
record and `tests/fixtures/linking/heldout2.json` land.

| criterion | target | measured | |
|-----------|--------|----------|-|
| original recall | ≥ 93% (26/28) | 96.4% (27/28) | met |
| held-out recall | ≥ 80% | 90.9% (10/11) | met |
| held-out-2 recall, first run | ≥ 80% | 58.3% (7/12) | **missed** |
| original negatives added by cross-sender | ≤ 2/30 | 0/30 | met |
| held-out negatives added by cross-sender | ≤ 3 | 3/11 | met |
| held-out-2 negatives added by cross-sender | ≤ 3 | 3/12 | met |

The hypothesis holds on the two sets the labels were developed against and on the reply shapes
it targets: every held-out-2 positive with In-Reply-To/References or a quoted original was
found, and the cross-sender rule stays within the negative budget everywhere. It does not
generalise to unseen shapes: on held-out-2, 5 of 12 positives carry no reply evidence and
their shared content falls short of 4 or is not recognised as a reference at all.

## Next steps (for the owner / coordinator)
1. Reference extraction is the main gap on unseen mail (3 of 5 held-out-2 misses): accept
   mixed alphanumeric codes (`TL8K2Q`, `1EBZ0099`; ≥ 2 digits and ≥ 2 letters, length 5–12)
   and match a bare number against the digit tail of a prefixed id (`662190` ~
   `RIMB-662190`). Both are general rules, but they must be measured on a fresh held-out set
   (held-out-2 is no longer blind for them) together with their false-positive cost (postcodes,
   product codes, tracking numbers).
2. Subject org alone (3) is not enough for payment notices (h2-p04). An amount label (same
   amount and currency) is a candidate fourth signal; 002's n06/h-n07 are its natural hard
   negatives.
3. Reply evidence is cheap and precise for what it targets; it could be landed on its own
   (it adds only reply-shaped negatives that the LLM verdict must reject). The header labels
   only exist for mail synced after the change (no backfill possible without refetching).
4. To revive: `git cherry-pick 965cc05 7ae2455` (or `c863cb9` then `7ae2455`).

## Landed
Landed by coordinator decision (task-39, cherry-pick of `965cc05` and `7ae2455`) as the precise
deterministic base for cross-sender candidates. The experiment missed only the blind
generalisation threshold; the branch column was reproduced with `scripts/eval_linking.py`
(original 27/28, held-out 10/11, held-out-2 7/12; cross-sender negatives 0 / 3 / 3). The blind
generalisation gap is addressed by experiment 004.
