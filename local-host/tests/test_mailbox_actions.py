"""All protocol calls terminate in a synthetic IMAP server."""

from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from local_host.mail_index import mail_key
from local_host import mailbox_actions
from local_host.mailbox_view import MailboxIndex, mailbox_routes
from local_host.screening_mail import _cached_raw, _raw_cache_key
from mailhub.connectors import imap_management
from test_mailbox_view import Inventory
from test_screening_mail import screening, settings  # noqa: F401


class Server:
    def __init__(self):
        self.epoch = b"42"
        self.flags = set()
        self.writes = []
        self.readonly = []
        self.move = True
        self.timeout = False
        self.evidence = b"42 1 36"

    def select(self, folder, *, readonly):
        self.readonly.append(readonly)
        return "OK", [b"4"]

    def capability(self):
        return "OK", [b"IMAP4rev1 MOVE" if self.move else b"IMAP4rev1"]

    def response(self, key):
        return key, [self.epoch if key == "UIDVALIDITY" else self.evidence]

    def uid(self, action, sequence, *args):
        if action == "FETCH":
            assert args == ("(UID FLAGS)",)
            flags = " ".join(self.flags)
            return "OK", [
                f"1 (FLAGS ({flags}) UID {uid})".encode() for uid in sequence.split(",")
            ]
        assert action in {"STORE", "MOVE"}
        self.writes.append((action, sequence, *args))
        if self.timeout:
            raise TimeoutError()
        if action == "STORE":
            update = self.flags.add if args[0].startswith("+") else self.flags.discard
            update(args[1][1:-1])
        return "OK", []

    def logout(self):
        pass


@pytest.fixture()
async def workspace(screening, monkeypatch):  # noqa: F811
    server = Server()
    monkeypatch.setattr(imap_management, "connect_imap", lambda *_: server)
    reader = Inventory()
    reader.list_folders = lambda _: [
        SimpleNamespace(folder_ref=ref, name=ref, selectable=True)
        for ref in ("INBOX", "Sent", "Trash", "Projects", "Archive", "Done")
    ]
    monkeypatch.setattr(screening, "reader", lambda _: reader)
    index = MailboxIndex(screening)
    index.ensure()
    await index.task
    app = FastAPI()
    app.include_router(mailbox_routes(index))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://localhost/mailbox/management/",
        cookies={"mailhub_workspace": "synthetic-session"},
    ) as client:

        async def post(endpoint, **payload):
            return await client.post(endpoint, json=payload)

        def key(ref, uid=1):
            return mail_key(index.account, (ref, "42", uid))

        yield SimpleNamespace(
            post=post,
            key=key,
            service=screening,
            server=server,
            client=client,
            index=index,
        )
    await index.close()


async def test_flags_require_consent_and_single_use_session_bound_grant(workspace):
    w = workspace
    ids = [w.key("INBOX"), w.key("INBOX", 2)]
    assert (await w.post("action", action="star", grant="a" * 64)).status_code == 409
    assert (await w.post("enable", ids=ids, consent=False)).status_code == 409
    assert (
        await w.post("enable", ids=[*ids, w.key("Done")], consent=True)
    ).status_code == 409
    assert not w.server.readonly
    for action, operator, flag in (
        ("star", "+", r"(\Flagged)"),
        ("read", "+", r"(\Seen)"),
        ("unread", "-", r"(\Seen)"),
        ("unstar", "-", r"(\Flagged)"),
    ):
        access = (await w.post("enable", ids=ids, consent=True)).json()
        assert access["blocked"] == "protected" and not access["targets"]
        assert w.server.readonly[-1]
        grant = access["grant"]
        assert (
            await w.post("action", grant=grant, action="move", destination="Done")
        ).status_code == 409
        assert (await w.post("action", grant=grant, action="delete")).status_code == 422
        w.client.cookies.set("mailhub_workspace", "other-session")
        assert (await w.post("action", grant=grant, action=action)).status_code == 409
        w.client.cookies.set("mailhub_workspace", "synthetic-session")
        assert (await w.post("action", grant=grant, action=action)).json() == {
            "status": "applied"
        }
        assert w.server.writes[-1] == ("STORE", "1,2", operator + "FLAGS.SILENT", flag)
        assert (await w.post("action", grant=grant, action=action)).status_code == 409
    assert len(w.server.writes) == 4 and not w.server.flags
    log = w.service.credentials.audit_records()
    assert log[0]["status"] == "applied" and log[1]["status"] == "executing"
    assert grant not in str(log) and "example.test" not in str(log)


async def test_only_confirmed_native_move_keeps_local_original(workspace):
    w = workspace
    access = (await w.post("enable", ids=[w.key("Projects")], consent=True)).json()
    assert access["targets"] == ["Archive", "Done"]
    action = dict(action="move", grant=access["grant"], destination="Archive")
    confirmation = (await w.post("action", **action)).json()["confirmation"]
    assert not w.server.writes
    assert (
        await w.post("action", **action, confirmation="invented")
    ).status_code == 409
    assert (await w.post("action", **action, confirmation=confirmation)).json() == {
        "status": "applied"
    }
    await w.index.task
    assert (
        await w.post("action", **action, confirmation=confirmation)
    ).status_code == 409
    assert w.server.writes == [("MOVE", "1", "Archive")]
    assert _cached_raw(
        w.service, _raw_cache_key("screening@example.test", "Projects", "42", 1)
    )


@pytest.mark.parametrize(
    "reason",
    [
        "disabled",
        "changed",
        "unsupported",
        "tampered",
        "account",
        "approval",
        "timeout",
        "no_receipt",
    ],
)
async def test_move_is_never_retried_or_emulated(workspace, reason):
    w = workspace
    access = (await w.post("enable", ids=[w.key("Projects")], consent=True)).json()
    action = dict(action="move", grant=access["grant"], destination="Archive")
    action["confirmation"] = (await w.post("action", **action)).json()["confirmation"]
    if reason == "disabled":
        await w.post("disable", grant=access["grant"])
    elif reason == "changed":
        w.server.epoch = b"43"
    elif reason == "unsupported":
        w.server.move = False
    elif reason == "tampered":
        action["destination"] = "Done"
    elif reason == "account":
        w.service.store.set_config("account", {})
    elif reason == "approval":
        w.service.credentials._require_four_eyes = True
    elif reason == "timeout":
        w.server.timeout = True
    else:
        w.server.evidence = None
    response = await w.post("action", **action)
    if reason in {"timeout", "no_receipt"}:
        assert response.json() == {"status": "unknown"}
        assert w.server.writes == [("MOVE", "1", "Archive")]
        await w.index.task
    else:
        assert response.status_code == 409
        assert not w.server.writes
    assert (await w.post("action", **action)).status_code == 409


async def test_four_eyes_host_never_opens_management(workspace):
    w = workspace
    w.service.settings = replace(w.service.settings, require_four_eyes=True)
    result = await w.post("enable", ids=[w.key("Projects")], consent=True)
    assert result.status_code == 409
    assert not w.server.readonly


async def test_grant_expires_before_any_mutating_command(workspace, monkeypatch):
    w = workspace
    now = mailbox_actions.time.monotonic()
    access = (await w.post("enable", ids=[w.key("Projects")], consent=True)).json()
    monkeypatch.setattr(
        mailbox_actions, "time", SimpleNamespace(monotonic=lambda: now + 301)
    )
    result = await w.post("action", grant=access["grant"], action="star")
    assert result.status_code == 409
    assert not w.server.writes and w.server.readonly == [True]
