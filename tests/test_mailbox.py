"""Reimbursement documents received by e-mail: read from an IMAP mailbox, approved on the Payments page."""

import asyncio
from email.message import EmailMessage

from test_documents import _statuses, _upload, eneco_csv, home  # noqa: F401

from ev_charge import mailbox
from ev_charge.database import SessionLocal
from ev_charge.models import InboxDocument

BASE = "/api/reimbursement-documents"
SETTINGS = {"enabled": True, "host": "imap.example.com", "port": 993, "security": "ssl", "username": "docs", "password": "pw", "senders": "eneco.com"}


def message(attachments, sender="Billing <billing@eneco.com>", message_id="<1@eneco.com>", subject="Your document"):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Message-ID"], m["Date"] = sender, "docs@home.example", subject, message_id, "Tue, 10 Nov 2026 09:00:00 +0000"
    m.set_content("See attached.")
    for name, content in attachments:
        kind = {"pdf": ("application", "pdf"), "png": ("image", "png")}.get(name.rsplit(".", 1)[1], ("text", "csv"))
        m.add_attachment(content, maintype=kind[0], subtype=kind[1], filename=name)
    return m.as_bytes()


def ingest(raw, senders="eneco.com"):
    with SessionLocal() as db:
        added = mailbox.ingest(db, raw, senders)
        db.commit()
    return added


def test_sender_filter():
    assert mailbox.sender_allowed("Billing <Billing@Eneco.com>", "eneco.com")
    assert mailbox.sender_allowed("a@sub.eneco.com", "@eneco.com") is False  # a domain, not its subdomains
    assert mailbox.sender_allowed("a@eneco.com", "x@y.com, @eneco.com")
    assert mailbox.sender_allowed("billing@eneco.com", "billing@eneco.com")
    assert not mailbox.sender_allowed("billing@other.com", "eneco.com") and mailbox.sender_allowed("anyone@other.com", "")


def test_ingest_adds_the_documents_once(client):
    raw = message([("BEX26-000001.csv", eneco_csv()), ("logo.png", b"\x89PNG"), ("notes.csv", b"a;b\n1;2\n")])
    assert ingest(raw) == 1  # the document; the image is ignored; the unreadable CSV is kept apart
    assert ingest(raw) == 0  # the same message again
    assert ingest(message([("BEX26-000001.csv", eneco_csv())], message_id="<2@eneco.com>")) == 0  # the same document in another message
    assert ingest(message([("BEX26-000009.csv", eneco_csv(number="BEX26-000009"))], sender="x@other.com", message_id="<3@x>")) == 0  # not an allowed sender
    assert ingest(message([("BEX26-000009.csv", eneco_csv(number="BEX26-000009"))], sender="x@other.com", message_id="<3@x>"), senders="") == 1
    items = client.get(f"{BASE}/inbox").json()["items"]
    assert sorted((i["status"], i["number"] or i["filename"]) for i in items) == [("pending", "BEX26-000001"), ("pending", "BEX26-000009"), ("unreadable", "notes.csv")]
    first = next(i for i in items if i["number"] == "BEX26-000001")
    assert (first["source"], first["issuer"], first["amount"], first["sender"]) == ("eneco", "Eneco eMobility B.V.", 7.86, "Billing <billing@eneco.com>")


def test_approve_imports_and_reject_dismisses(client, home):  # noqa: F811
    ingest(message([("a.csv", eneco_csv())]))
    ingest(message([("b.csv", eneco_csv(number="BEX26-000002"))], message_id="<2@eneco.com>"))
    first, second = sorted(client.get(f"{BASE}/inbox").json()["items"], key=lambda i: i["number"])
    assert client.get(f"{BASE}/inbox/{first['id']}/file").content == eneco_csv()

    # Nothing is imported until it is approved
    assert client.get(BASE).json()["documents"] == []
    assert set(_statuses(client).values()) == {"recorded", None}

    # Approved: the usual import, with the file of the inbox
    content = client.get(f"{BASE}/inbox/{first['id']}/file").content
    r = _upload(client, content, name=first["filename"], charger_id=home["charger"]["id"], inbox_id=first["id"])
    assert r.status_code == 201, r.text
    assert [d["number"] for d in client.get(BASE).json()["documents"]] == ["BEX26-000001"]
    assert [i["number"] for i in client.get(f"{BASE}/inbox").json()["items"]] == ["BEX26-000002"]
    assert client.get(f"{BASE}/inbox/{first['id']}/file").status_code == 404  # imported: its file is dropped
    with SessionLocal() as db:
        row = db.get(InboxDocument, first["id"])
        assert (row.status, row.content, row.document_id is not None, row.decided_by_id is not None) == ("imported", None, True, True)
    assert _upload(client, content, charger_id=home["charger"]["id"], inbox_id=first["id"]).status_code == 404  # not pending any more

    assert client.post(f"{BASE}/inbox/{second['id']}/reject").status_code == 204
    assert client.get(f"{BASE}/inbox").json()["items"] == []
    assert client.post(f"{BASE}/inbox/{first['id']}/reject").status_code == 409  # already imported
    assert client.post(f"{BASE}/inbox/999/reject").status_code == 404


def test_inbox_is_for_administrators(client, car, make_driver):
    ingest(message([("a.csv", eneco_csv())]))
    item = client.get(f"{BASE}/inbox").json()["items"][0]
    driver = make_driver([car["id"]])
    assert driver.get(f"{BASE}/inbox").status_code == 403
    assert driver.get(f"{BASE}/inbox/{item['id']}/file").status_code == 403
    assert driver.post(f"{BASE}/inbox/{item['id']}/reject").status_code == 403
    assert driver.get("/api/settings/mailbox").status_code == 403


def test_settings_roundtrip_hide_the_password(client):
    assert client.put("/api/settings/mailbox", json={"enabled": True}).status_code == 422  # a server and a user are needed
    r = client.put("/api/settings/mailbox", json=SETTINGS)
    assert r.status_code == 200, r.text
    out = r.json()
    assert (out["host"], out["has_password"], out["folder"], out["senders"]) == ("imap.example.com", True, "INBOX", "eneco.com") and "password" not in out
    out = client.put("/api/settings/mailbox", json=SETTINGS | {"password": ""}).json()
    assert out["has_password"]  # empty: unchanged
    assert not client.put("/api/settings/mailbox", json=SETTINGS | {"clear_password": True}).json()["has_password"]


class FakeImap:
    """A mailbox of {uid: raw message}, enough of imaplib for mailbox.fetch_new."""

    validity = 7

    def __init__(self, messages):
        self.messages = messages
        self.searches = []

    def select(self, folder, readonly=False):
        assert readonly  # the mailbox is never changed
        return "OK", [b"1"]

    def response(self, name):
        return name, [str(self.validity).encode()]

    def search(self, charset, *criteria):
        return "OK", [b" ".join(str(u).encode() for u in self.messages)]

    def uid(self, command, *args):
        if command == "SEARCH":
            self.searches.append(args)
            low = int(args[1].split(":")[0].split()[-1]) if args[1].startswith("UID") else 0
            return "OK", [b" ".join(str(u).encode() for u in self.messages if u >= low or low == 0)]
        assert args[1] == "(BODY.PEEK[])"
        return "OK", [(b"1 (UID %s BODY[] {1}" % args[0].encode(), self.messages[int(args[0])]), b")"]

    def logout(self):
        pass


def test_poll_reads_only_new_messages(client, monkeypatch):
    box = FakeImap({1: message([("a.csv", eneco_csv())])})
    monkeypatch.setattr(mailbox, "_connect", lambda cfg, password: box)
    assert asyncio.run(mailbox.poll_safe(SessionLocal)) == 0  # not enabled yet
    assert client.put("/api/settings/mailbox", json=SETTINGS).status_code == 200

    assert asyncio.run(mailbox.poll_safe(SessionLocal)) == 1
    assert box.searches[-1][1] == "SINCE"  # the first read goes back a number of days
    assert asyncio.run(mailbox.poll_safe(SessionLocal)) == 0  # nothing new
    assert box.searches[-1] == (None, "UID 2:*")  # resumes after the last message read

    box.messages[2] = message([("b.csv", eneco_csv(number="BEX26-000002"))], message_id="<2@eneco.com>")
    assert asyncio.run(mailbox.poll_safe(SessionLocal)) == 1
    assert sorted(i["number"] for i in client.get(f"{BASE}/inbox").json()["items"]) == ["BEX26-000001", "BEX26-000002"]
    assert client.get("/api/settings/mailbox").json()["error"] is None

    # A mailbox that was emptied and recreated (another UIDVALIDITY) is read from the start; documents known aren't added twice
    FakeImap.validity = 8
    try:
        assert asyncio.run(mailbox.poll_safe(SessionLocal)) == 0
    finally:
        FakeImap.validity = 7


def test_a_failing_server_is_reported(client, monkeypatch):
    def refuse(cfg, password):
        raise mailbox.MailboxError("The mail server refused the login")

    monkeypatch.setattr(mailbox, "_connect", refuse)
    client.put("/api/settings/mailbox", json=SETTINGS)
    assert asyncio.run(mailbox.poll_safe(SessionLocal)) == 0
    assert "refused the login" in client.get("/api/settings/mailbox").json()["error"]
    assert client.post("/api/settings/mailbox/test", json=SETTINGS).status_code == 422
    assert client.post("/api/settings/mailbox/poll").status_code == 422
