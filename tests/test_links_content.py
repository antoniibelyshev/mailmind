"""Content labels for cross-sender candidates (design note §1, experiment 002)."""

import time

import pytest

from mailmind import db, links
from mailmind.sync import upsert_message

TS = 1_800_000_000  # Fri 2027-01-15 08:00 UTC
DAY = 86_400


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "t.db")
    yield c
    c.close()


def _msg(conn, tid, frm, subject, body, days_ago, to="me@example.org", label_ids="INBOX"):
    with conn:
        upsert_message(
            conn,
            {
                "id": f"{tid}-m",
                "thread_id": tid,
                "from_addr": frm,
                "to_addrs": to,
                "cc_addrs": "",
                "reply_to": "",
                "date": "",
                "subject": subject,
                "snippet": body[:20],
                "body_text": body,
                "label_ids": label_ids,
                "internal_date": (TS - int(days_ago * DAY)) * 1000,
            },
        )


# --- extractors -----------------------------------------------------------------------------


def test_ref_labels_normalise_ids_and_skip_dates_amounts_ranges():
    text = (
        "Invoice INV-20418 (EUR 1,250.00), ticket #4412, order #P-9087, ref 4410/221, "
        "order 55120. Due 25/01/2027 or 2027-01-31, stay 12-14 Nov, year 2026, 14:00."
    )
    assert links.ref_labels(text) == {"INV20418", "4412", "P9087", "4410/221", "55120"}
    assert links.ref_labels("Your payment of USD 36.00 to Hostline reference HL-5521") == {"HL5521"}


@pytest.mark.parametrize(
    ("text", "sent", "expected"),
    [
        # weekday + 12h time, resolved forward from a Monday
        ("Could we meet Tuesday at 3pm?", TS - 4 * DAY, {"2027-01-12", "2027-01-12T15"}),
        # German d.m. with "um"
        ("Ihr Termin am 12.11. um 8:15 ist bestaetigt.", TS, {"2027-11-12", "2027-11-12T08"}),
        # ISO date, explicit date wins over its weekday
        ("Booked for Wednesday 2027-01-20 15:00.", TS, {"2027-01-20", "2027-01-20T15"}),
        # French month name and "14h"
        ("jeudi 14 janvier 2027, 14h", TS - 3 * DAY, {"2027-01-14", "2027-01-14T14"}),
        # US month-first with year
        ("Please pay by January 31, 2027.", TS, {"2027-01-31"}),
        # day-only ordinal, rolls into next month once passed
        ("Lunch on the 9th at 12:30?", TS, {"2027-02-09", "2027-02-09T12"}),
        # "21 June" said in January: this year; far past dates are dropped
        ("Will you come on 21 June? Paid on 3 March 2026.", TS, {"2027-06-21"}),
    ],
)
def test_datetime_labels_resolve_against_message_date(text, sent, expected):
    assert links.datetime_labels(text, sent) == expected


def test_datetime_same_weekday_is_ambiguous_today_or_next_week():
    # sent on a Friday: "Friday 10:00" may be today or in a week
    got = links.datetime_labels("Friday 10:00 works", TS)
    assert {"2027-01-15T10", "2027-01-22T10"} <= got
    assert links.datetime_labels("Tuesday 3pm", None) == set()


def test_subject_tokens_strip_prefixes_stopwords_dates_and_ids():
    assert links.subject_tokens("Re: Fwd: Accepted: Q3 roadmap sync @ Tue 3pm") == {
        "roadmap",
        "sync",
    }
    assert links.subject_tokens("Invoice INV-20418 due 30 Sept") == {"invoice"}


def test_person_and_org_from_parties_body_and_forwarded_headers():
    labels = links.derive_content_labels(
        "Fwd: Booking confirmed",
        "Dana Keller has accepted.\n---------- Forwarded message ----------\nFrom: Hotel Aurora\n"
        "Your payment to CloudNest is done. Onsite with Raven HQ.",
        "Google Calendar <calendar-notification@google.example>",
        sent_at=TS,
    )
    assert ("person", "dana keller") in labels
    assert {("org", "hotelaurora"), ("org", "cloudnest"), ("org", "ravenhq")} <= labels
    assert ("person", "calendar-notification@google.example") in labels


def test_quoted_reply_header_contributes_the_original_sender():
    body = (
        "Works for me.\n\nOn Mon, 11 Jan 2027 at 09:12, Rahul Mehta <rahul@mehta.example> "
        "wrote:\n> Could we do a call on Wednesday at 4:30pm?"
    )
    labels = links.derive_content_labels("Re: call", body, "Anna <anna@berg.example>", sent_at=TS)
    assert {("person", "rahul@mehta.example"), ("person", "rahul mehta")} <= labels
    assert ("datetime", "2027-01-20T16") in labels


def test_owner_is_never_a_label_and_own_mail_has_none():
    owner = {"me@example.org"}
    labels = links.derive_content_labels(
        "Hi",
        "Max Muster, see you.",
        "Bob <bob@acme.example>",
        to_addrs="Max Muster <me@example.org>",
        cc_addrs="carol@third.example",
        owner=owner,
        owner_names={"max muster"},
        sent_at=TS,
    )
    values = {v for _, v in labels}
    assert "me@example.org" not in values and "max muster" not in values
    assert "example" not in values  # the owner's own domain is no org label
    assert ("person", "carol@third.example") in labels  # Cc used once the owner is known
    # owner unknown: To/Cc are skipped (the owner would be shared by every mail)
    unknown = links.derive_content_labels("Hi", "", "Bob <bob@acme.example>", to_addrs=owner)
    assert ("person", "me@example.org") not in unknown
    assert links.derive_content_labels("Hi", "INV-1234", label_ids="INBOX,SENT") == set()


def test_labels_per_message_are_capped():
    body = " ".join(f"INV-{1000 + i}" for i in range(60))
    labels = links.derive_content_labels("x", body, sent_at=TS)
    assert len(labels) == links.MAX_CONTENT_LABELS
    assert labels == links.derive_content_labels("x", body, sent_at=TS)  # deterministic


# --- storage, backfill, candidates -------------------------------------------------------------


def test_backfill_labels_existing_mail_once_and_upsert_keeps_content_labels(conn):
    _msg(conn, "A", "Billing <b@cloudnest.example>", "Invoice INV-20418", "Pay INV-20418", 3)
    kinds = {r[0] for r in conn.execute("SELECT kind FROM message_labels")}
    assert kinds == {"addr", "domain", "name"}  # upsert stores sender labels only
    assert links.backfill_content_labels(conn) == 1
    assert links.backfill_content_labels(conn) == 0  # watermark: nothing new
    _msg(conn, "A", "Billing <b@cloudnest.example>", "Invoice INV-20418", "Pay INV-20418", 3)
    refs = conn.execute("SELECT value FROM message_labels WHERE kind = 'ref'").fetchall()
    assert [r[0] for r in refs] == ["INV20418"]  # re-upsert replaced only sender labels


def _set(conn, tid, **cols):
    sets = ", ".join(f"{k} = ?" for k in cols)
    with conn:
        conn.execute(f"UPDATE threads SET {sets} WHERE id = ?", (*cols.values(), tid))


def test_cross_sender_candidate_by_ref_and_rules(conn):
    _msg(conn, "REQ", "Billing <b@cloudnest.example>", "Invoice INV-20418 due", "Pay it.", 3)
    _msg(conn, "PAY", "Payments <r@paygate.example>", "Payment received", "INV-20418 paid.", 1)
    _set(conn, "REQ", category="needs-action")
    links.backfill_content_labels(conn)
    got = links.find_candidates(conn, "PAY")
    assert [c.thread_id for c in got] == ["REQ"] and ("ref", "INV20418") in got[0].shared
    assert links.find_candidates(conn, "REQ") == []  # only EARLIER requests
    _set(conn, "REQ", category="fyi")
    assert links.find_candidates(conn, "PAY") == []  # not an open request
    _set(conn, "REQ", category="needs-reply", done=1)
    assert links.find_candidates(conn, "PAY") == []
    _set(conn, "REQ", done=0, snoozed_until=int(time.time()) + 3600)
    assert links.find_candidates(conn, "PAY") == []
    _set(conn, "REQ", snoozed_until=None)
    assert links.find_candidates(conn, "PAY", window_days=1) == []  # outside the window


def test_cross_sender_needs_score_without_ref(conn):
    # ASK is sent on Tue 12 Jan ("Tuesday" = 12 or 19 Jan), the others on Wed/Thu (19 Jan)
    _msg(conn, "ASK", "Dana Keller <dana@brightwave.example>", "Q3 roadmap", "Tuesday 3pm?", 3)
    _msg(conn, "CAL", "Cal <c@calendar.example>", "Accepted: roadmap", "Tue 3pm. Dana Keller", 1)
    _msg(conn, "DEN", "Cal <c@calendar.example>", "Accepted: Dentist", "Tuesday 3pm.", 2)
    _set(conn, "ASK", category="needs-action")
    links.backfill_content_labels(conn)
    got = links.find_candidates(conn, "CAL")
    # DEN: same sender (task-25 path); ASK: other sender, day+hour 3 + person 2 + subject 1
    assert [(c.thread_id, c.score) for c in got] == [("DEN", 13), ("ASK", 6)]
    # the dentist shares only the slot with ASK (3 < 4): not a cross-sender candidate
    assert [c.thread_id for c in links.find_candidates(conn, "DEN")] == ["CAL"]


def test_content_score_counts_datetime_person_org_once():
    shared = {
        ("datetime", "2027-01-19"),
        ("datetime", "2027-01-19T15"),
        ("person", "a"),
        ("person", "b"),
        ("org", "x"),
        ("org", "y"),
        ("subj", "roadmap"),
        ("subj", "sync"),
    }
    assert links.content_score(shared) == 3 + 2 + 2 + 2
    assert links.content_score({("ref", "1"), ("datetime", "2027-01-19")}) == 7


# --- reply evidence and subject orgs (experiment 003) ----------------------------------------


def test_header_labels_own_id_and_replied_ids():
    got = links.header_labels("<a@x.example>", "<b@y.example>", "<c@z.example> <b@y.example>")
    assert got == {("mid", "a@x.example"), ("re", "b@y.example"), ("re", "c@z.example")}
    assert links.header_labels("", "", "") == set()


def test_split_quotes_gmail_outlook_and_forward():
    own, quoted = links.split_quotes("Yes.\n\nOn Mon, Anna <a@b.example> wrote:\n> Line one\n> two")
    assert own.strip() == "Yes." and quoted == ["Line one\ntwo"]
    outlook = "Done.\n\nFrom: Felix <f@b.example>\nSent: Monday\nSubject: x\n\nPlease send it"
    assert links.split_quotes(outlook)[1] == ["Please send it"]
    fwd = "FYI\n---------- Forwarded message ---------\nFrom: A <a@b.example>\nDate: x\n\nBody"
    assert links.split_quotes(fwd)[1] == ["Body"]


def test_quote_labels_match_wrapped_quote_but_not_short_texts():
    original = "Could we do a call on Wednesday at half past four to review the proposal?"
    later = "Ok\n\nOn Mon, R <r@m.ex> wrote:\n> Could we do a call on Wednesday\n> at half past"
    assert ("body", links.text_fingerprint(original)) in links.quote_labels(original)
    assert ("quote", links.text_fingerprint(original)) in links.quote_labels(later)
    assert links.quote_labels("Thanks, see you then.") == set()


def test_subject_orgs_anywhere_in_subject():
    assert {"greenleaf", "greenleafgardens"} <= links.subject_orgs("Greenleaf Gardens: paid")
    assert "fairwind" in links.subject_orgs("Completed: Supplier contract - Fairwind")
    assert links.subject_orgs("Re: your invoice 2027") == set()


def _hdr(conn, tid, msgid="", irt="", refs=""):
    with conn:
        links.store_header_labels(conn, f"{tid}-m", tid, msgid, irt, refs)


def test_cross_sender_candidate_by_in_reply_to_and_quote(conn):
    _msg(conn, "ASK", "Marta <marta@novak.example>", "Kitchen quote", "Pick A or B please.", 5)
    _msg(conn, "ANS", "Piotr <p@home.example>", "Go ahead", "We take B.", 2)
    _set(conn, "ASK", category="needs-reply")
    links.backfill_content_labels(conn)
    assert links.find_candidates(conn, "ANS") == []
    _hdr(conn, "ASK", msgid="<q1@novak.example>")
    _hdr(conn, "ANS", msgid="<r1@home.example>", irt="<q1@novak.example>")
    got = links.find_candidates(conn, "ANS")
    assert [c.thread_id for c in got] == ["ASK"] and ("re", "q1@novak.example") in got[0].shared
    assert links.find_candidates(conn, "ASK") == []  # directional: the reply is later

    body = "Could you send me the signed delivery note for the speaker shipment please?"
    _msg(conn, "REQ", "Felix <f@braun.example>", "Delivery note", body, 5)
    _msg(conn, "FWD", "Office <o@meridian.example>", "Attached", f"Here.\n\n> {body}", 2)
    _set(conn, "REQ", category="needs-action")
    links.backfill_content_labels(conn)
    got = links.find_candidates(conn, "FWD")
    assert "REQ" in [c.thread_id for c in got]
    assert any(k == "quote" for k, _ in next(c for c in got if c.thread_id == "REQ").shared)


def test_subject_org_counts_three_and_body_org_two():
    assert links.content_score({("org", "fairwind"), ("subj", "contract")}) == 3
    assert links.content_score({("sorg", "fairwind"), ("org", "x"), ("subj", "contract")}) == 4
    assert links.content_score({("re", "a@b"), ("quote", "f")}) == 10
