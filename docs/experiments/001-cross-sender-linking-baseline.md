# 001 — Cross-sender linking: baseline on current links.py

## Hypothesis
Current `links.py` (sender-identity labels, 90-day window, max 5 candidates) cannot reach the
goal (≥ 90% of request→resolution pairs from a different sender linked and closed): it finds
a confirmation only when sender labels overlap, and never closes anything.

## Setup
- Fixtures: `tests/fixtures/linking/cases.json`, 28 positive pairs (different senders), 30 hard
  negatives (same company / similar subject or date, not resolving). One temp DB per case.
- Runner: `uv run python scripts/eval_linking.py` (fake LLM from fixture labels, asked only for
  pairs that reach it as candidates, so only candidate recall is measured). No real LLM.
- Code under test: `links.refresh_links` unchanged (commit base `b6d0d76`).

## Results (fake LLM)
| metric | value |
|--------|-------|
| candidate recall | 35.7% (10/28) |
| link rate | 35.7% |
| would-close rate (needs_action earlier) | 35.7% |
| closed (actual) | 0% (links.py never closes) |
| negatives reaching the LLM | 13 / 30 |
| false links / false closes | 0 / 0 (fake LLM answers from labels, so this says nothing about a real model yet) |

Missed (no shared sender label): p01, p04–p09, p13–p19, p21, p22, p24, p28 — calendar
services, payment providers, ATS, shipping, workflow tools, i.e. exactly the cross-sender cases.
Found: pairs where both mails come from the same company domain (support agents, assistants, same-domain
receipts).

## Verdict
Baseline ≈ 36% candidate recall vs. the 90% goal; hypothesis holds. Next: content labels
(reference numbers, dates, participants, subject tokens) per `docs/design/cross-sender-linking.md`,
then an owner-run `--real` measurement of verdict quality and false closes.
