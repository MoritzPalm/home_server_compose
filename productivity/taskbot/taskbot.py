"""Turn incoming mail into Vikunja tasks and reply drafts.

Mail is read over IMAP every few minutes from Proton Mail Bridge and, if configured, the
university mailbox. Claude decides for each new
inbox message whether it asks the mailbox owner to do something (-> a task in Vikunja) and
whether it wants an answer (-> a draft in that mailbox's Drafts, written from what the owner sent that
person before). Nothing is ever sent.

State lives in /data/taskbot.db; /data/style.md is a short description of how the owner writes,
generated once from the Sent folders and safe to edit by hand.
"""
import datetime
import email
import email.policy
import email.utils
import html
import imaplib
import os
import re
import sqlite3
import ssl
import time
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

import anthropic
import requests
from pydantic import BaseModel

DATA = Path(os.environ.get("DATA_DIR", "/data"))
VIKUNJA_URL = os.environ.get("VIKUNJA_URL", "http://vikunja:3456/api/v1")
VIKUNJA_TOKEN = os.environ.get("VIKUNJA_TOKEN", "")
VIKUNJA_PROJECT_ID = int(os.environ.get("VIKUNJA_PROJECT_ID", "1"))
MODEL = os.environ.get("TASKBOT_MODEL", "claude-opus-5-5")
WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "")
INTERVAL = int(os.environ.get("POLL_MINUTES", "5")) * 60
TZ = ZoneInfo(os.environ.get("TZ", "Europe/Berlin"))
SENT_BACKFILL = 500  # sent mails read on first start as style examples
EXAMPLES = 8  # sent mails shown per draft



def account(name, prefix, host, port, tls):
    user = os.environ.get(f"{prefix}_USER", "")
    return {
        "name": name,
        "host": os.environ.get(f"{prefix}_HOST", host),
        "port": int(os.environ.get(f"{prefix}_PORT", port)),
        "tls": tls,
        "user": user,
        "password": os.environ.get(f"{prefix}_PASSWORD", ""),
        "address": os.environ.get(f"{prefix}_ADDRESS", user).lower(),
    }


ACCOUNTS = [a for a in (
    account("proton", "IMAP", "protonmail-bridge", 143, "starttls"),
    account("uni", "UNI_IMAP", "faumail.fau.de", 993, "ssl"),
) if a["user"] and a["password"]]
OWN_ADDRESSES = {a["address"] for a in ACCOUNTS}

claude = anthropic.Anthropic()
# Refusals on the default model are retried on the API's default fallback.
LLM_OPTS = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}


class Triage(BaseModel):
    is_request: bool
    title: str
    details: str
    due_date: str | None
    needs_reply: bool


TRIAGE_PROMPT = """You sort the mailbox owner's incoming email. Decide two things:

is_request: does the sender ask the owner to do something concrete (send, decide, review, pay, \
show up, answer a question that needs work)? Pure information, receipts, confirmations and \
greetings are not requests.
needs_reply: would a person normally answer this mail? Automated mail never needs a reply.

For a request, title is a short imperative task in the mail's language ("Send Anna the slides"), \
details are one or two sentences with what exactly is wanted, and due_date is YYYY-MM-DD only \
when the mail states or clearly implies a deadline, else null. When it is not a request, \
title and details are empty strings."""

DRAFT_PROMPT = """You draft email replies for the mailbox owner. Write only the reply body, \
in the language of the incoming mail, matching the owner's tone, length, greeting and \
sign-off as shown in the style notes and examples. Never invent facts, dates or commitments: \
where the owner must decide or fill something in, write [in brackets] what is needed."""

STYLE_PROMPT = """Describe in at most ten short bullet points how this person writes email: \
languages and when each is used, formality per kind of recipient, typical length, greetings, \
sign-offs, punctuation and emoji habits. Describe, don't quote personal content."""


def log(msg):
    print(msg, flush=True)


def notify(msg):
    log(msg)
    if WEBHOOK:
        try:
            requests.post(WEBHOOK, json={"content": f"taskbot: {msg}"}, timeout=10)
        except requests.RequestException as e:
            log(f"discord notify failed: {e}")


# --- mail parsing ---------------------------------------------------------------------------

def address(header):
    return email.utils.parseaddr(str(header or ""))[1].lower()


def is_bulk(msg):
    if msg["List-Id"] or msg["List-Unsubscribe"]:
        return True
    if str(msg["Precedence"] or "").lower() in ("bulk", "list", "junk"):
        return True
    if str(msg["Auto-Submitted"] or "no").lower() != "no":
        return True
    return bool(re.match(r"(no-?reply|do-?not-?reply|mailer-daemon|notifications?)@", address(msg["From"])))


def body_text(msg):
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    text = part.get_content()
    if part.get_content_type() == "text/html":
        text = re.sub(r"(?is)<(script|style).*?</\1>", "", text)
        text = re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", text)
        text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


QUOTE_START = re.compile(
    r"^(>|-- ?$|-----\s*Original Message|_{10,}|On .{5,200} wrote:|Am .{5,200} schrieb .{0,200}:|Von: )",
    re.MULTILINE,
)


def strip_quote(text):
    """Own words only: cut at the first quoted line, signature or forwarded header."""
    m = QUOTE_START.search(text)
    return (text[: m.start()] if m else text).strip()


def build_draft(original, body, from_addr):
    reply = EmailMessage()
    reply["From"] = from_addr
    reply["To"] = original["Reply-To"] or original["From"]
    subject = str(original["Subject"] or "")
    reply["Subject"] = subject if re.match(r"(?i)(re|aw):", subject) else f"Re: {subject}"
    if original["Message-ID"]:
        reply["In-Reply-To"] = original["Message-ID"]
        reply["References"] = f"{original['References'] or ''} {original['Message-ID']}".strip()
    reply["Date"] = email.utils.formatdate(localtime=True)
    reply.set_content(body)
    return reply


def due_iso(day):
    try:
        d = datetime.date.fromisoformat(day or "")
    except ValueError:
        return None
    return datetime.datetime.combine(d, datetime.time(23, 59), tzinfo=TZ).isoformat()


# --- state ----------------------------------------------------------------------------------

def open_db():
    db = sqlite3.connect(DATA / "taskbot.db")
    db.executescript(
        """create table if not exists state (key text primary key, value text);
           create table if not exists sent (msgid text primary key, recipient text, date text, body text);"""
    )
    return db


def get_state(db, key):
    row = db.execute("select value from state where key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_state(db, key, value):
    db.execute("insert or replace into state values (?, ?)", (key, str(value)))
    db.commit()


# --- IMAP -----------------------------------------------------------------------------------

def connect(acct):
    if acct["tls"] == "ssl":
        imap = imaplib.IMAP4_SSL(acct["host"], acct["port"], ssl_context=ssl.create_default_context())
    else:
        imap = imaplib.IMAP4(acct["host"], acct["port"])
        # Bridge's certificate is self-signed and the hop stays on the stack's internal network.
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        imap.starttls(ctx)
    imap.login(acct["user"], acct["password"])
    return imap


LIST_LINE = re.compile(r'\((?P<flags>[^)]*)\) (?:"[^"]*"|NIL) (?P<name>.+)')


def special_folder(imap, flag, default):
    """Folder marked with an RFC 6154 flag such as \\Sent, as a name select() accepts."""
    _, rows = imap.list()
    for row in rows or []:
        m = LIST_LINE.match(row.decode(errors="replace") if isinstance(row, bytes) else "")
        if m and flag.lower() in m["flags"].lower().split():
            return m["name"]
    return default


def new_uids(imap, db, folder, first_run_keep, key):
    """UIDs in folder newer than the last one seen. On first sight of a folder (or after its
    UIDVALIDITY changed) only the newest first_run_keep messages count as new."""
    imap.select(folder, readonly=True)
    validity = imap.response("UIDVALIDITY")[1][0].decode()
    _, data = imap.uid("search", None, "ALL")
    uids = [int(u) for u in data[0].split()]
    if get_state(db, f"{key}:validity") != validity:
        set_state(db, f"{key}:validity", validity)
        set_state(db, f"{key}:last", uids[-first_run_keep - 1] if len(uids) > first_run_keep else 0)
    last = int(get_state(db, f"{key}:last"))
    return [u for u in uids if u > last]


def fetch(imap, uid):
    _, data = imap.uid("fetch", str(uid), "(BODY.PEEK[])")
    return email.message_from_bytes(data[0][1], policy=email.policy.default)


def sync_sent(imap, db, acct):
    key = f"{acct['name']}:sent"
    for uid in new_uids(imap, db, special_folder(imap, r"\Sent", "Sent"), SENT_BACKFILL, key):
        msg = fetch(imap, uid)
        body = strip_quote(body_text(msg))
        if body:
            db.execute(
                "insert or ignore into sent values (?, ?, ?, ?)",
                (msg["Message-ID"] or f"uid-{uid}", address(msg["To"]), msg["Date"] or "", body),
            )
        set_state(db, f"{key}:last", uid)


# --- Claude ---------------------------------------------------------------------------------

def mail_for_prompt(msg):
    return (
        f"From: {msg['From']}\nTo: {msg['To']}\nDate: {msg['Date']}\nSubject: {msg['Subject']}\n\n"
        f"{body_text(msg)}"
    )


def triage(msg):
    today = datetime.datetime.now(TZ).date().isoformat()
    r = claude.beta.messages.parse(
        model=MODEL,
        max_tokens=4000,
        system=TRIAGE_PROMPT,
        output_config={"effort": "low"},
        output_format=Triage,
        messages=[{"role": "user", "content": f"Today is {today}.\n\n{mail_for_prompt(msg)}"}],
        **LLM_OPTS,
    )
    return None if r.stop_reason == "refusal" else r.parsed_output


def style_note(db):
    path = DATA / "style.md"
    if not path.exists():
        rows = db.execute("select body from sent order by rowid desc limit 40").fetchall()
        if not rows:
            return ""
        r = claude.beta.messages.create(
            model=MODEL,
            max_tokens=4000,
            system=STYLE_PROMPT,
            messages=[{"role": "user", "content": "\n\n=====\n\n".join(b for (b,) in rows)}],
            **LLM_OPTS,
        )
        if r.stop_reason == "refusal":
            return ""
        path.write_text("".join(b.text for b in r.content if b.type == "text"))
    return path.read_text()


def draft(db, msg):
    sender = address(msg["Reply-To"] or msg["From"])
    rows = db.execute(
        "select body from sent where recipient = ? order by rowid desc limit ?", (sender, EXAMPLES)
    ).fetchall() or db.execute("select body from sent order by rowid desc limit ?", (EXAMPLES,)).fetchall()
    examples = "\n\n".join(f"<example>\n{b}\n</example>" for (b,) in rows)
    r = claude.beta.messages.create(
        model=MODEL,
        max_tokens=8000,
        system=DRAFT_PROMPT,
        output_config={"effort": "medium"},
        messages=[{
            "role": "user",
            "content": f"<style_notes>\n{style_note(db)}\n</style_notes>\n\n"
                       f"<owner_examples>\n{examples}\n</owner_examples>\n\n"
                       f"<incoming>\n{mail_for_prompt(msg)}\n</incoming>",
        }],
        **LLM_OPTS,
    )
    if r.stop_reason == "refusal":
        return None
    return "".join(b.text for b in r.content if b.type == "text").strip() or None


# --- Vikunja --------------------------------------------------------------------------------

def create_task(t, msg, drafted, acct):
    lines = [
        f"<p>{html.escape(t.details)}</p>",
        f"<p>From {html.escape(str(msg['From']))}, {html.escape(str(msg['Date']))}<br>"
        f"Subject: {html.escape(str(msg['Subject']))}</p>",
    ]
    if drafted:
        lines.append(f"<p>A reply draft is in the {acct['name']} Drafts folder.</p>")
    body = {"title": t.title, "description": "".join(lines)}
    if due := due_iso(t.due_date):
        body["due_date"] = due
    r = requests.put(
        f"{VIKUNJA_URL}/projects/{VIKUNJA_PROJECT_ID}/tasks",
        json=body,
        headers={"Authorization": f"Bearer {VIKUNJA_TOKEN}"},
        timeout=30,
    )
    r.raise_for_status()


# --- main -----------------------------------------------------------------------------------

def handle(imap, db, msg, acct):
    if is_bulk(msg):
        return
    tag = f"[{acct['name']}]"
    t = triage(msg)
    if t is None:
        notify(f"{tag} could not sort mail '{msg['Subject']}' from {address(msg['From'])}; skipped")
        return
    drafted = False
    if t.needs_reply and address(msg["From"]) not in OWN_ADDRESSES:
        if body := draft(db, msg):
            imap.append(special_folder(imap, r"\Drafts", "Drafts"), r"(\Draft \Seen)",
                        imaplib.Time2Internaldate(time.time()),
                        build_draft(msg, body, acct["address"]).as_bytes())
            drafted = True
    if t.is_request:
        create_task(t, msg, drafted, acct)
        notify(f"{tag} task: {t.title} (from {address(msg['From'])})" + (", draft saved" if drafted else ""))
    elif drafted:
        notify(f"{tag} draft saved: {msg['Subject']}")


# Outages and config errors: stop this run and retry the same mail next time.
RETRY_LATER = (
    OSError, imaplib.IMAP4.error, requests.RequestException, anthropic.APIConnectionError,
    anthropic.RateLimitError, anthropic.InternalServerError, anthropic.AuthenticationError,
    anthropic.PermissionDeniedError,
)


def run(db, acct):
    imap = connect(acct)
    key = f"{acct['name']}:inbox"
    try:
        sync_sent(imap, db, acct)
        # Mail already in the inbox at first start is history, not work.
        for uid in new_uids(imap, db, "INBOX", 0, key):
            msg = fetch(imap, uid)
            # A mail forwarded from one mailbox to the other is handled once.
            seen = f"seen:{msg['Message-ID']}" if msg["Message-ID"] else None
            if not (seen and get_state(db, seen)):
                try:
                    handle(imap, db, msg, acct)
                except RETRY_LATER:
                    raise
                except Exception as e:  # one unreadable mail must not block every later one
                    notify(f"[{acct['name']}] skipped mail '{msg['Subject']}': {type(e).__name__}: {e}")
                if seen:
                    set_state(db, seen, 1)
            set_state(db, f"{key}:last", uid)
    finally:
        try:
            imap.logout()
        except (imaplib.IMAP4.error, OSError):
            pass


def main():
    if not (ACCOUNTS and VIKUNJA_TOKEN):
        log("VIKUNJA_TOKEN and at least one mailbox (IMAP_USER/IMAP_PASSWORD) must be set; waiting")
    db = open_db()
    while True:
        if ACCOUNTS and VIKUNJA_TOKEN:
            ok = True
            for acct in ACCOUNTS:  # one mailbox being down must not stop the other
                try:
                    run(db, acct)
                except RETRY_LATER as e:
                    ok = False
                    log(f"{acct['name']}: run failed: {type(e).__name__}: {e}")
            if ok:
                (DATA / "last_success").touch()
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
