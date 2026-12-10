"""Mailbox (IMAP) settings: where the reimbursement documents are received, test and read now."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from .. import audit, mailbox
from ..auth import Principal, require
from ..database import SessionLocal, get_db
from ..i18n import msg
from ..pricing import get_setting

router = APIRouter(prefix="/api/settings/mailbox", tags=["settings"])


class MailboxSettings(BaseModel):
    enabled: bool = False
    host: str = Field(default="", max_length=255)
    port: int = Field(default=993, ge=1, le=65535)
    security: str = Field(default="ssl", pattern="^(ssl|starttls|none)$")
    username: str = Field(default="", max_length=255)
    password: str | None = Field(default=None, max_length=500)  # write-only; empty: unchanged
    clear_password: bool = False
    folder: str = Field(default="INBOX", max_length=200)
    senders: str = Field(default="", max_length=1000)
    lookback_days: int = Field(default=60, ge=1, le=365)
    verify_certificate: bool = True

    @field_validator("host", "username", "folder", "senders", mode="before")
    @classmethod
    def _none_is_empty(cls, value: object) -> object:
        return "" if value is None else value  # the form sends empty fields as null


def _out(db: Session) -> dict[str, Any]:
    state = get_setting(db, "imap_state", {})
    return {**mailbox.get_config(db), "has_password": bool(mailbox.get_password(db)), "checked_at": state.get("checked_at"), "error": state.get("error")}


def _validate(body: MailboxSettings) -> None:
    if body.enabled and not (body.host.strip() and body.username.strip()):
        raise HTTPException(422, msg("To watch a mailbox, fill in the IMAP server and the username"))


def _clean(body: MailboxSettings) -> dict[str, Any]:
    cfg = body.model_dump(exclude={"password", "clear_password"})
    for key in ("host", "username", "folder", "senders"):
        cfg[key] = cfg[key].strip()
    cfg["folder"] = cfg["folder"] or "INBOX"
    return cfg


@router.get("")
def get_mailbox(_: Principal = Depends(require("settings:manage")), db: Session = Depends(get_db)) -> dict[str, Any]:
    return _out(db)


@router.put("")
def put_mailbox(body: MailboxSettings, request: Request, _: Principal = Depends(require("settings:manage")), db: Session = Depends(get_db)) -> dict[str, Any]:
    _validate(body)
    cfg = _clean(body)
    mailbox.save_config(db, cfg, (body.password or "").strip() or None, body.clear_password)
    audit.record(db, request, "settings.mailbox", details=cfg | {"password": "changed" if body.password else ("cleared" if body.clear_password else "unchanged")})
    db.commit()
    return _out(db)


@router.post("/test")
async def test_mailbox(body: MailboxSettings, request: Request, _: Principal = Depends(require("settings:manage")), db: Session = Depends(get_db)) -> dict[str, str]:
    """Log in with the settings of the form (saved or not) and open the folder."""
    import asyncio

    _validate(body.model_copy(update={"enabled": True}))
    cfg = {**mailbox.get_config(db), **_clean(body)}
    password = "" if body.clear_password else ((body.password or "").strip() or mailbox.get_password(db))
    try:
        count = await asyncio.to_thread(mailbox.check_connection, cfg, password)
    except mailbox.MailboxError as e:
        audit.record(db, request, "settings.mailbox_test", details={"ok": False, "error": str(e)})
        db.commit()
        raise HTTPException(422, str(e)) from None
    audit.record(db, request, "settings.mailbox_test", details={"ok": True})
    db.commit()
    return {"message": msg("Connected: the folder {folder} holds {n} message(s)", folder=cfg["folder"], n=count)}


@router.post("/poll")
async def poll_now(request: Request, _: Principal = Depends(require("settings:manage")), db: Session = Depends(get_db)) -> dict[str, Any]:
    """Read the mailbox now (saved settings) instead of waiting for the next time."""
    if not mailbox.mailbox_enabled(db):
        raise HTTPException(422, msg("The mailbox isn't enabled"))
    try:
        added = await mailbox.poll(SessionLocal)
    except mailbox.MailboxError as e:
        raise HTTPException(422, str(e)) from None
    return {"added": added}
