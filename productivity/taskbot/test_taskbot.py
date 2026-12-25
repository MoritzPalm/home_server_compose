import email
import email.policy

import taskbot
from taskbot import body_text, build_draft, due_iso, is_bulk, strip_quote


def mail(headers="", body="Hallo", ctype="text/plain"):
    raw = f"From: Anna <anna@example.org>\nSubject: Folien\nMessage-ID: <1@x>\n{headers}Content-Type: {ctype}; charset=utf-8\n\n{body}"
    return email.message_from_string(raw, policy=email.policy.default)


def test_bulk_detection():
    assert not is_bulk(mail())
    assert is_bulk(mail("List-Unsubscribe: <mailto:u@x>\n"))
    assert is_bulk(mail("Auto-Submitted: auto-replied\n"))
    noreply = email.message_from_string("From: noreply@shop.de\n\nx", policy=email.policy.default)
    assert is_bulk(noreply)


def test_html_body_is_flattened():
    m = mail(body="<p>Kannst du mir&nbsp;die Folien schicken?</p><style>p{}</style>", ctype="text/html")
    assert body_text(m) == "Kannst du mir\xa0die Folien schicken?"


def test_strip_quote_keeps_own_words_only():
    assert strip_quote("Klar, mache ich.\n\nAm 3.12.2026 um 10:00 schrieb Anna <a@x>:\n> Folien?") == "Klar, mache ich."
    assert strip_quote("Sure.\n-- \nMoritz") == "Sure."
    assert strip_quote("No quote here") == "No quote here"


def test_draft_threads_on_original():
    d = build_draft(mail(), "Hi Anna", "me@example.org")
    assert d["To"] == "Anna <anna@example.org>"
    assert d["Subject"] == "Re: Folien"
    assert d["In-Reply-To"] == "<1@x>" and d["References"] == "<1@x>"


def test_due_date_end_of_day_local():
    assert due_iso("2027-01-15") == "2027-01-15T23:59:00+01:00"
    assert due_iso(None) is None and due_iso("Friday") is None


class FakeImap:
    def __init__(self, uids, validity="1"):
        self.uids, self.validity = uids, validity

    def select(self, folder, readonly=False):
        pass

    def response(self, code):
        return code, [self.validity.encode()]

    def uid(self, cmd, *args):
        return "OK", [" ".join(map(str, self.uids)).encode()]


def test_new_uids_first_run_then_incremental(tmp_path, monkeypatch):
    monkeypatch.setattr(taskbot, "DATA", tmp_path)
    db = taskbot.open_db()
    imap = FakeImap([3, 5, 9])
    assert taskbot.new_uids(imap, db, "INBOX", 0, "a:inbox") == []  # existing inbox is history
    assert taskbot.new_uids(imap, db, "Sent", 2, "a:sent") == [5, 9]  # backfill keeps the newest two
    imap.uids = [3, 5, 9, 12]
    assert taskbot.new_uids(imap, db, "INBOX", 0, "a:inbox") == [12]
    assert taskbot.new_uids(imap, db, "INBOX", 0, "b:inbox") == []  # mailboxes are tracked apart
    imap.validity = "2"  # mailbox rebuilt: start over instead of replaying it
    assert taskbot.new_uids(imap, db, "INBOX", 0, "a:inbox") == []
    assert taskbot.new_uids(FakeImap([], "7"), db, "Empty", 0, "a:empty") == []


def test_special_folder_finds_flagged_names():
    imap = FakeImap([])
    imap.list = lambda: ("OK", [
        b'(\\HasNoChildren) "/" INBOX',
        b'(\\HasNoChildren \\Sent) "." "Gesendete Objekte"',
        b'(\\Drafts) "." Entw&APw-rfe',
    ])
    assert taskbot.special_folder(imap, r"\Sent", "Sent") == '"Gesendete Objekte"'
    assert taskbot.special_folder(imap, r"\Drafts", "Drafts") == "Entw&APw-rfe"
    assert taskbot.special_folder(imap, r"\Junk", "Spam") == "Spam"


def test_busy_lines_keep_timed_busy_events_only():
    import datetime
    import icalendar
    utc = datetime.timezone.utc

    def ev(start, end=None, transp=None):
        e = icalendar.Event()
        e.add("dtstart", start)
        if end:
            e.add("dtend", end)
        if transp:
            e.add("transp", transp)
        return e

    events = [
        ev(datetime.datetime(2027, 1, 5, 13, 0, tzinfo=utc), datetime.datetime(2027, 1, 5, 14, 30, tzinfo=utc)),
        ev(datetime.datetime(2027, 1, 4, 8, 0, tzinfo=utc)),  # no end: one hour
        ev(datetime.date(2027, 1, 4), datetime.date(2027, 1, 5)),  # all day: birthday, holiday
        ev(datetime.datetime(2027, 1, 6, 9, 0, tzinfo=utc), transp="TRANSPARENT"),
    ]
    assert taskbot.busy_lines(events) == ["Mon 2027-01-04 09:00-10:00", "Tue 2027-01-05 14:00-15:30"]


def test_event_times():
    import datetime
    a = taskbot.Appointment(title="Prüfung", date="2027-02-10", start_time="10:00", end_time=None, location="")
    assert taskbot.event_times(a) == (datetime.datetime(2027, 2, 10, 9, 0, tzinfo=datetime.timezone.utc),
                                      datetime.datetime(2027, 2, 10, 10, 0, tzinfo=datetime.timezone.utc))
    a.start_time, a.end_time = None, None
    assert taskbot.event_times(a) == (datetime.date(2027, 2, 10), datetime.date(2027, 2, 11))
