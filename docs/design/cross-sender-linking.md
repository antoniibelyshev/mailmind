# Cross-sender linking and auto-close (design note)

Status: proposal, waiting for the owner's OK. Goal: when a later mail from **another sender**
settles an earlier action-needed mail (meeting request → calendar/assistant confirmation,
invoice → payment receipt, interview slots → ATS confirmation, support ticket → resolution by
another agent), mailmind links them, marks the earlier item done, and tells the owner briefly,
with an Undo.

## Today (links.py, task-25)

Candidates share a *sender-identity* label (address, registrable domain, display name) within 90
days; one cached LLM verdict per pair says `related`; related threads merge into one item.
Different senders share no label, so a confirmation from `calendar-notification@…` or an ATS
never becomes a candidate, and links only merge — nothing is closed. Baseline on the fixtures:
see `docs/experiments/001-cross-sender-linking-baseline.md` (candidate recall 36%).

## 1. Candidate search across senders

Keep the sender labels and add **content labels** in the same `message_labels` table (new
`kind`s), derived deterministically per message from subject + body (+ quoted/forwarded text):

| kind | what | weight |
|------|------|--------|
| `ref` | reference/order/invoice/ticket/booking numbers (`INV-20418`, `#4412`, `AUR-5530`), normalised | 5 |
| `datetime` | dates and times resolved against the message date (`Tuesday 3pm`, `12.11. 8:15`) to a day (+ hour) | 2 (day) / 3 (day+hour) |
| `person` | participant addresses (From/To/Cc/Reply-To and names in the body) other than the owner | 2 |
| `org` | org names: sender-identity labels of *every* party, incl. forwarded-from and "to X" in receipts | 2 |
| `subj` | subject tokens after stripping `Re:/Fwd:/Accepted:` and stopwords (a few rare tokens, e.g. `roadmap`, `onsite`) | 1 each |

- **The owner is a shared participant of every mail**, so it is never a label; it only scopes
  the search (mail to/from the owner).
- Candidate = earlier thread that is **open and `needs_action`/`needs_reply`** with ≥1 strong
  label (`ref`) or a score ≥ 4 from weaker ones (e.g. same day+hour and a shared subject token), in a
  shorter window than same-sender linking (default 30 days before the later mail), max 5.
- Scoring only ranks; every candidate still gets an LLM verdict. Recall is the first thing to
  measure (`scripts/eval_linking.py`), because a pair that is not a candidate can never close.
- Messy mail: forwarded mail is parsed for the original headers/body (labels of the
  forwarded-from party count); reply-only mail (`confirmed for Tuesday 3pm`) has no subject
  tokens, so it relies on the quoted original, Gmail thread/`In-Reply-To` (cheap, strongest
  signal when present) and datetime + participant overlap.

## 2. LLM verdict extension

`assess_pair` today returns `related`. Add `resolves` to the tool schema:

```
related: bool, resolves: bool, confidence: 0..1, reason: str   # reason = the one-line "why"
```

`resolves = true` means *the later mail settles what the earlier mail asked of the owner* (a
confirmation, payment receipt, completed task, a "fixed" notice), not merely that it is the same
topic. The prompt gets the same untrusted-data guard as today and explicit negatives (same
company/other order, reminders, "still waiting", rejections/other roles, newsletters). Prompt
shows the earlier thread's `needs_action` text so the model judges *that* request. One call per
pair, cached in `thread_links` as today.

## 3. Auto-close rule

Close the **earlier** thread only when all hold:

1. earlier thread is open (not done/snoozed), triaged `needs_action` or `needs_reply`;
2. verdict `related` and `resolves` with confidence ≥ 0.85 (higher than the 0.6 for merging);
3. the later mail is newer, not from the owner, and not a newsletter/noise;
4. the pair was a candidate by the rules in §1 (the LLM is never asked about arbitrary pairs);
5. not previously undone for this pair (`unlinked`/`reopened` verdicts are final), and the
   verdict was given for this order of the two threads (see "New mail in the settled thread").

Anything below the threshold or with `related` only stays as today (merged or ignored). The
close uses `state.mark_done` (local only, Gmail untouched) and links the pair so the item shows
the confirmation. A later mail that itself needs action stays open and is not suppressed.

### When the settling mail asks something new (owner decision, 2026-12-28)

"Paid, thanks; please also sign X" closes the earlier request by the same rules (confidence
≥ 0.85) and **the new ask stays open**. Before, such a mail blocked the close
(`later-asks-something`, 8 of the 13 misses of run 3 in record 004).

Model: the pair stays one linked item, and `done` is per thread. If the later thread is triaged
`needs_action`/`needs_reply`, `auto_close` marks only the earlier thread and the item's older
threads done, instead of `mark_done` on the item. The newest thread stands for the item, so
the digest, `list`, the assistant and MCP show the new ask without any change. No migration. Splitting
the pair instead was rejected: it loses the context and the cached verdict that prevents a
second close. What follows from it:

- **Settled thread**: `done`, `auto_closed_by` set and no mail newer than the settling one
  (`links.settled_of`). It keeps its own state while the rest of the item is open.
- **Alerts**: the settling mail is silent only if it asks nothing. The close is announced as
  usual, with Undo.
- **Re-triage** never changes the settled thread. An ask the owner already marked done stays
  done if its mail closes the earlier request only later (a late link).
- **Done / snooze** on the item apply to all its open threads; Done on the settled thread's id (e.g.
  the button of its old alert) does not touch the new ask, and a snooze is not copied to it.
  Snoozing the settled thread's id ("Remind later" on its old alert, the assistant, MCP) changes
  nothing and says that it was closed automatically and must be reopened first: a done thread
  sends no reminder, and the new ask must not be hidden in its place.
- **Undo** reopens only the settled request and splits the pair; the new ask keeps its state (open,
  snoozed or done). Reopening a done new ask by its own id leaves the earlier close alone.
- **Unlink** of the settled thread from the thread that settled it voids the close: the request
  takes the item's state again.
- **New mail in the settled thread** ("thank you, payment received") makes it the newer thread.
  The cached verdict says "the new ask's mail settles the request", not the reverse, so it closes
  nothing in the new order (`links.judged_earlier`, read from the pair's stored signature; no
  migration). The pair is not judged again: a mail there that really settles the new ask leaves
  it open for the owner. The item stays open and, as for any linked item, its newest thread (now
  the first request's) stands for it, with a triage that reads the messages of both threads. Done
  on it applies to both threads again, because the first close no longer stands.
- The other rules are unchanged: a third open request in the item still blocks the close.

## 4. Telling the owner

Only relevant updates reach the owner: no message for the confirmation mail itself when it
closed something, no digest line for the closed item. One short Telegram message per close, e.g.

> ✓ Closed: *Q3 roadmap meeting — Dana asked Tuesday 3pm.* Why: calendar accepted for Tue 3pm.
> [Undo]

The Undo button reuses task-28's callback mechanism (`action_keyboard`, new code `u`); it reopens
the earlier thread and records the pair as unlinked. Several closes in one cycle go into one
message with one Undo each. Quiet hours batch them into the digest ("Closed automatically").

## 5. Undo

- Telegram: the Undo button (above).
- CLI: `mailmind reopen <thread_id>` (also reachable as an extension of `mailmind unlink`).
- Assistant / MCP: new `reopen_thread` tool next to `mark_done`/`unlink_thread` (state tools).

Undo = `done=0`, clear the auto-close fields, store verdict `unlinked` for the pair (never
re-linked, same as today), re-triage the earlier thread.

## 6. Data model changes (one migration)

- `thread_links.verdict` gets `'resolved'` (related + resolves) — the CHECK constraint needs a
  table rebuild; plus `resolves` stored implicitly by the verdict.
- `threads`: `auto_closed_by TEXT` (later thread id), `auto_closed_at INTEGER`,
  `auto_close_reason TEXT`; cleared on undo.
- `threads.auto_closed_by_last INTEGER` (added later): the later thread's `last_message_at` at close
  time. Alerts for that thread are off only until newer mail arrives in it.
- New `message_labels.kind` values (`ref`, `datetime`, `person`, `org`, `subj`): no schema change,
  backfilled like sender labels.
- `notified_at`-style marker so each close is announced once.

## 7. Evaluation

`scripts/eval_linking.py` + `tests/fixtures/linking/cases.json` (28 request→resolution pairs
from a different sender, 30 hard negatives). Target from the goal: ≥ 90% linked **and** closed,
0 false closes. Stage 1 (fake LLM) measures candidate recall; the owner runs `--real` once the
candidate step is implemented.

## Open questions for the owner

1. Confidence threshold 0.85 for closing: stricter (never close, only propose with a button), or looser?
2. Should a close be announced immediately, or only in the digest (quiet-by-default)?
3. Reply-only mails ("confirmed for Tuesday 3pm"): is relying on the Gmail thread/quote enough, or accept lower recall here?
4. Content labels read bodies: any mail classes (finance, health) to exclude from auto-close?
5. Window for the earlier request: 30 days enough?
6. Should linking also close `fyi`/`needs-reply` items automatically, or only `needs_action`?
