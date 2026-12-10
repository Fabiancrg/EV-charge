"""Watching a mailbox (IMAP) for the reimbursement documents the reimbursing companies send (Settings → Mailbox).

Settings live in the settings table ("imap"), the password is encrypted (secretbox). Every few minutes the new
messages of the folder are read; each CSV / PDF attachment that is a known document becomes an entry of the
inbox (InboxDocument), waiting for approval on the Payments page: nothing is imported without a person's go.
The folder is only read (BODY.PEEK): no message is marked as read, moved or deleted.
"""

from __future__ import annotations

import asyncio
import email
import imaplib
import logging
import ssl
from datetime import UTC, date, datetime, timedelta
from email import policy
from email.message import EmailMessage
from email.utils import parseaddr, parsedate_to_datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .i18n import msg as _msg
from .models import InboxDocument, ReimbursementDocument
from .pricing import get_setting, set_setting
from .reconcile import MAX_FILE_BYTES, DocumentError, parse_document
from .secretbox import decrypt_json, encrypt_json

log = logging.getLogger(__name__)

DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "host": "",
    "port": 993,
    "security": "ssl",  # ssl | starttls | none
    "username": "",
    "folder": "INBOX",
    "senders": "",  # only messages from these addresses or domains (comma separated); empty: any sender
    "lookback_days": 60,  # on the first read: how far back to look
    "verify_certificate": True,
    "timeout": 20,
}
MAX_PER_POLL = 200  # messages read at most in one go (the rest comes with the next poll)


class MailboxError(Exception):
    """Shown to the user (bad settings, server refused…)."""


def get_config(db: Session) -> dict[str, Any]:
    return {**DEFAULTS, **get_setting(db, "imap", {})}


def get_password(db: Session) -> str:
    return decrypt_json(get_setting(db, "imap_secret", None)).get("password", "")


def save_config(db: Session, cfg: dict[str, Any], password: str | None, clear_password: bool = False) -> None:
    old = get_config(db)
    set_setting(db, "imap", {k: cfg.get(k, v) for k, v in DEFAULTS.items()})
    if (cfg.get("host"), cfg.get("username"), cfg.get("folder")) != (old["host"], old["username"], old["folder"]):
        set_setting(db, "imap_state", {})  # another mailbox: read it from the start
    if clear_password:
        set_setting(db, "imap_secret", None)
    elif password:
        set_setting(db, "imap_secret", encrypt_json({"password": password}))


def mailbox_enabled(db: Session) -> bool:
    cfg = get_config(db)
    return bool(cfg["enabled"] and cfg["host"] and cfg["username"])


def sender_allowed(sender: str, allowed: str) -> bool:
    """The sender's address matches one of the entries (an address, a domain, or @domain); no entry: anyone."""
    entries = [e.strip().lower() for e in allowed.replace(";", ",").replace("\n", ",").split(",") if e.strip()]
    address = parseaddr(sender)[1].lower()
    if not entries:
        return True
    return any(address == e or address.endswith("@" + e.lstrip("@")) for e in entries)


# ── IMAP ─────────────────────────────────────────────────────────────────────


def _connect(cfg: dict[str, Any], password: str) -> imaplib.IMAP4:
    context = ssl.create_default_context()
    if not cfg["verify_certificate"]:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    try:
        if cfg["security"] == "ssl":
            conn: imaplib.IMAP4 = imaplib.IMAP4_SSL(cfg["host"], cfg["port"], ssl_context=context, timeout=cfg["timeout"])
        else:
            conn = imaplib.IMAP4(cfg["host"], cfg["port"], timeout=cfg["timeout"])
            if cfg["security"] == "starttls":
                conn.starttls(ssl_context=context)
        conn.login(cfg["username"], password)
    except imaplib.IMAP4.error as e:
        raise MailboxError(_msg("The mail server refused the login or the command: {error}", error=_text(e))) from None
    except (OSError, ssl.SSLError) as e:
        raise MailboxError(_msg("Can't reach the mail server: {error}", error=e)) from None
    return conn


def _text(error: Exception) -> str:
    return " ".join(a.decode("utf-8", "replace") if isinstance(a, bytes) else str(a) for a in error.args)


def _select(conn: imaplib.IMAP4, folder: str) -> int:
    """Open the folder read-only; returns its UIDVALIDITY."""
    status, _ = conn.select(f'"{folder}"', readonly=True)
    if status != "OK":
        raise MailboxError(_msg("The folder {folder} doesn't exist in this mailbox", folder=folder))
    _, data = conn.response("UIDVALIDITY")
    try:
        return int(data[0])
    except (TypeError, ValueError, IndexError):
        return 0


def check_connection(cfg: dict[str, Any], password: str) -> int:
    """Log in and open the folder; returns the number of messages in it."""
    conn = _connect(cfg, password)
    try:
        _select(conn, cfg["folder"])
        _, data = conn.search(None, "ALL")
        return len((data[0] or b"").split())
    except imaplib.IMAP4.error as e:
        raise MailboxError(_msg("The mail server refused the login or the command: {error}", error=_text(e))) from None
    finally:
        _close(conn)


def _close(conn: imaplib.IMAP4) -> None:
    try:
        conn.logout()
    except Exception:  # noqa: BLE001 — the connection may be gone already
        log.debug("IMAP logout failed", exc_info=True)


def fetch_new(cfg: dict[str, Any], password: str, state: dict[str, Any]) -> tuple[list[tuple[int, bytes]], dict[str, Any]]:
    """The messages that arrived since the last read: [(uid, raw message)], and the state to keep (UIDVALIDITY, last UID).
    The first read goes back lookback_days. Blocking: run it in a thread."""
    conn = _connect(cfg, password)
    try:
        validity = _select(conn, cfg["folder"])
        last = state.get("last_uid", 0) if state.get("uidvalidity") == validity else 0
        if last:
            _, data = conn.uid("SEARCH", None, f"UID {last + 1}:*")
        else:
            since = (date.today() - timedelta(days=int(cfg["lookback_days"]))).strftime("%d-%b-%Y")
            _, data = conn.uid("SEARCH", None, "SINCE", since)
        uids = sorted(int(u) for u in (data[0] or b"").split() if int(u) > last)[:MAX_PER_POLL]
        messages: list[tuple[int, bytes]] = []
        for uid in uids:
            status, parts = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
            if status == "OK" and parts and isinstance(parts[0], tuple):
                messages.append((uid, parts[0][1]))
        newest = uids[-1] if uids else last
        # When some messages are left for the next poll, resume after the last one read
        return messages, {"uidvalidity": validity, "last_uid": newest}
    except imaplib.IMAP4.error as e:
        raise MailboxError(_msg("The mail server refused the login or the command: {error}", error=_text(e))) from None
    finally:
        _close(conn)


# ── Messages → inbox ─────────────────────────────────────────────────────────


def _is_candidate(name: str, content_type: str) -> bool:
    return name.lower().endswith((".csv", ".pdf", ".txt")) or content_type in ("application/pdf", "text/csv")


def ingest(db: Session, raw: bytes, allowed_senders: str = "") -> int:
    """Add the documents attached to a message to the inbox; returns how many are new. A message from another
    sender, without attachment, or whose documents are already imported or waiting adds nothing."""
    message = email.message_from_bytes(raw, policy=policy.default)
    assert isinstance(message, EmailMessage)
    sender = str(message.get("From", "")).strip()
    if not sender_allowed(sender, allowed_senders):
        return 0
    message_id = str(message.get("Message-ID", "")).strip()[:300]
    subject = str(message.get("Subject", ""))[:500] or None
    try:
        received = parsedate_to_datetime(str(message["Date"])).astimezone(UTC) if message.get("Date") else None
    except (TypeError, ValueError):
        received = None
    added = 0
    for part in message.iter_attachments():
        name = (part.get_filename() or "").strip()
        if not name or not _is_candidate(name, part.get_content_type()):
            continue
        content = part.get_payload(decode=True)
        if not isinstance(content, bytes) or not content:
            continue
        key = message_id or f"{sender}|{received}|{subject}"
        name = name[:255]
        if db.scalar(select(InboxDocument.id).where(InboxDocument.message_id == key, InboxDocument.filename == name)):
            continue
        entry = InboxDocument(message_id=key, sender=sender[:300] or None, subject=subject, received_at=received, filename=name)
        try:
            if len(content) > MAX_FILE_BYTES:
                raise DocumentError(_msg("The file is too large (10 MB at most)."))
            parsed = parse_document(name, content)
        except DocumentError as e:
            entry.status, entry.error = "unreadable", str(e)  # kept (without the file) so the person sees what was skipped
        except Exception as e:  # noqa: BLE001 — a damaged file must not stop the other messages
            log.warning("Unreadable attachment %s: %s", name, e)
            entry.status, entry.error = "unreadable", str(e)[:300]
        else:
            if db.scalar(select(ReimbursementDocument.id).where(ReimbursementDocument.source == parsed.source, ReimbursementDocument.number == parsed.number)):
                continue  # already imported (by hand)
            if db.scalar(select(InboxDocument.id).where(InboxDocument.source == parsed.source, InboxDocument.number == parsed.number, InboxDocument.status == "pending")):
                continue  # the same document in another message
            entry.content, entry.source, entry.number, entry.issuer, entry.amount = content, parsed.source, parsed.number, parsed.issuer, parsed.amount
        db.add(entry)
        db.flush()
        added += 1 if entry.status == "pending" else 0
    return added


def _read(cfg: dict[str, Any], password: str, state: dict[str, Any]) -> tuple[list[tuple[int, bytes]], dict[str, Any]]:
    return fetch_new(cfg, password, state)


async def poll(session_factory: Any) -> int:
    """One reading of the mailbox; returns the number of documents added to the inbox (0 when it is off or fails)."""
    with session_factory() as db:
        if not mailbox_enabled(db):
            return 0
        cfg, password, state = get_config(db), get_password(db), get_setting(db, "imap_state", {})
    messages, new_state = await asyncio.to_thread(_read, cfg, password, state)
    added = 0
    with session_factory() as db:
        for _uid, raw in messages:
            try:
                added += ingest(db, raw, cfg["senders"])
            except Exception:  # noqa: BLE001 — one odd message must not block the mailbox
                log.exception("Mailbox: a message could not be read")
        set_setting(db, "imap_state", {**new_state, "checked_at": datetime.now(UTC).isoformat(), "error": None})
        db.commit()
    if added:
        log.info("Mailbox: %s new reimbursement document(s) waiting for approval", added)
    return added


async def poll_safe(session_factory: Any) -> int:
    try:
        return await poll(session_factory)
    except MailboxError as e:
        log.warning("Mailbox: %s", e)
        with session_factory() as db:
            state = get_setting(db, "imap_state", {})
            set_setting(db, "imap_state", {**state, "checked_at": datetime.now(UTC).isoformat(), "error": str(e)})
            db.commit()
    except Exception:  # noqa: BLE001
        log.exception("Mailbox: unexpected error")
    return 0


async def poll_loop(session_factory: Any, interval: int) -> None:
    while True:
        await poll_safe(session_factory)
        await asyncio.sleep(interval)
