from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from mailhub.connectors.imap_inventory import MessageBody
from mailhub.projects import BUSINESS_TZ, ProjectAgent, ProjectSpec, build_report
from pydantic import ValidationError

from local_host.ai import GatewayError
from local_host.app import create_host_app
from local_host.broker import build_broker
from local_host.config import HostSettings
from local_host.project_inbox import ProjectInbox
from local_host.project_tracking import discovery_key
from local_host.project_store import ProjectError
from local_host.resume_screening import ScreeningService, cache_key
from local_host.screening_mail import _cache_raw, _raw_cache_key
from local_host.screening_routes import sign_token
from local_host.stores import LocalStores

URL = "http://127.0.0.1:8090"
ROOT = "/api/workspace/projects"


def message(number: int, subject: str, body: str, parent: int | None = None) -> bytes:
    value = EmailMessage()
    value["Subject"] = subject
    value["Date"] = datetime(2026, 12, 15, 10, tzinfo=UTC)
    value["Message-ID"] = f"<m-{number}@example.org>"
    value["From"] = "client@example.org"
    value["To"] = "projects@example.org"
    if parent:
        value["In-Reply-To"] = f"<m-{parent}@example.org>"
    value.set_content(body)
    return value.as_bytes()


class Reader:
    def __init__(self, messages: list[bytes]) -> None:
        self.messages = messages
        self.pages: list[int] = []
        self.hidden: set[int] = set()

    def list_folders(self, cred: dict[str, str]) -> list[Any]:
        assert cred["username"] == "projects@example.org"
        return [SimpleNamespace(selectable=True, folder_ref='"INBOX"')]

    def read_page(
        self,
        credential: Any,
        *,
        uid_validity: str | None,
        after_uid: int,
        limit: int,
        registered_uids: set[int],
    ) -> Any:
        self.pages.append(after_uid)
        total = len(self.messages)
        pending = [
            i for i in range(total) if i + 1 not in registered_uids | self.hidden
        ]
        return SimpleNamespace(
            uid_validity="42",
            known_total_count=total,
            uid_search_count=total - len(self.hidden),
            has_more=len(pending) > limit,
            messages=[MessageBody(i + 1, self.messages[i]) for i in pending[:limit]],
        )

    def fetch_by_uid(self, cred: Any, folder: str, validity: str, uid: int) -> bytes:
        return self.messages[uid - 1]


@pytest.fixture()
def settings(tmp_path: Path) -> HostSettings:
    return HostSettings(
        service_token="test-svc-" + "a" * 30,
        encryption_secret="test-key-" + "b" * 30,
        database_path=tmp_path / "workspace.db",
        mailhub_api_url=URL,
        gmail_enabled=False,
        gmail_client_id="",
        gmail_client_secret="",
        gmail_redirect_uri=URL + "/oauth/gmail/callback",
        gmail_scopes=(),
        ai_gateway_url=None,
        ai_gateway_model="",
        ai_gateway_api_key="",
    )


def model_result(text: str) -> dict[str, Any]:
    kind = "risk" if "建议" in text else "plan"
    return {
        "changes": [
            {
                "topic": "设备验收",
                "kind": kind,
                "owner": "王工",
                "summary": text,
                "quote": text,
                "due": "2026-12-18" if "18" in text else "2026-12-22",
            }
        ]
    }


def test_earlier_mail_conflicts_and_proposals_cannot_replace_current_work() -> None:
    from local_host.project_discovery import apply_update, validate

    groups: list[dict[str, Any]] = []
    text = "请于2026-12-22前确认交期"
    initial = validate(
        {
            "decision": "new",
            "category": "持续业务",
            "name": "供应商交接 AB123456",
            "status": "待确认",
            "summary": text,
            "quote": text,
            "todos": [{"text": "确认交期", "quote": text, "due": "2026-12-22"}],
        },
        [text],
    )
    key = apply_update(groups, initial, {"id": "1", "at": "2026-12-14"}, set())
    assert key and groups[0]["name"] == "供应商交接"
    task = groups[0]["tasks"][0]
    for n, quote in enumerate(["交期已确认", "请确认交期是否已确认？"]):
        result = validate(
            {
                "decision": "existing",
                "project": key,
                "status": "有新沟通",
                "quote": quote,
                "summary": quote,
                "todos": [
                    {
                        "id": task["id"],
                        "text": "确认交期",
                        "done": True,
                        "quote": quote,
                    }
                ],
            },
            [quote],
        )
        source = {"id": str(n + 2), "at": "2026-12-13" if n == 0 else "2026-12-15"}
        assert apply_update(groups, result, source, {"another"}) is None
        assert apply_update(groups, result, source, {key}) == key
        assert not groups[0]["tasks"][0]["done"]
        assert groups[0]["tasks"][0]["due"] == "2026-12-22"
        if n == 0:
            assert groups[0]["status"] == "待确认"
    assert len(groups[0]["sources"]) == 3


@pytest.mark.asyncio
async def test_live_discovery_tracks_existing_new_and_calendar(
    settings: HostSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace
    from mailhub.connectors.imap_inventory import HeaderDelta, MessageHeader

    settings = replace(
        settings,
        ai_gateway_url="https://example.test",
        ai_gateway_model="fixture",
        ai_gateway_api_key="fixture",
    )
    stores = LocalStores(settings.database_path, settings.encryption_secret)
    app = create_host_app(
        settings, stores, build_broker(settings, settings.database_path)
    )
    tracker = app.state.project_inbox.tracker
    service = app.state.resume_screening
    mails = {
        1: message(1, "工装报价", "请在5日内报价"),
        2: message(2, "简历投递", "招聘资料"),
        3: message(1, "工装报价", "请在5日内报价"),
    }
    fetched = []
    calls = []

    class LiveReader:
        def read_new_headers(self, cred, folder, *, validity, registered):
            headers = tuple(
                MessageHeader(
                    i,
                    128,
                    "简历投递" if i == 2 else "业务邮件",
                    "test@example.org",
                    None,
                    datetime(2026, 12, 9 + i, tzinfo=UTC),
                    None,
                    f"<m-{1 if i == 3 else i}@example.org>",
                )
                for i in mails
                if i not in registered
            )
            return HeaderDelta("1", headers, 120, len(mails), 0, 0)

        def fetch_by_uid(self, cred, folder, validity, uid, *, max_bytes):
            fetched.append(uid)
            return mails[uid]

    async def model(settings, *, payload, **kwargs):
        body = payload["parts"][1]
        calls.append(body)
        if body == "归属有待确认":
            return {"decision": "review"}
        if body == "交接已经完成":
            target = next(p for p in payload["projects"] if p["name"] == "新交接")
            assert payload["thread"] == [target["id"]]
            return dict(
                decision="existing",
                project=target["id"],
                summary=body,
                status=body,
                quote=body,
            )
        if "5日内" in body:
            return dict(
                decision="new",
                name="工装",
                status="待报价",
                summary=body,
                quote=body,
                todos=[dict(text="正式报价", quote=body)],
            )
        if "已发送" in body:
            proj = payload["projects"][0]
            assert payload["thread"] == [proj["id"]]
            return dict(
                decision="existing",
                project=proj["id"],
                summary=body,
                status="已报价",
                quote=body,
                todos=[
                    dict(
                        id=proj["open"][0]["id"], text="正式报价", quote=body, done=True
                    )
                ],
            )
        if calls.count(body) == 1:
            return dict(
                decision="new",
                name="检验",
                status="验收",
                quote="不存在的证据",
                summary=body,
            )
        return dict(
            decision="new",
            name="检验",
            status="待验收",
            summary=body,
            quote=body,
            todos=[dict(text="设备验收", quote=body, due="2026-12-19")],
        )

    monkeypatch.setattr(service, "reader", lambda _: LiveReader())
    monkeypatch.setattr(
        service, "credential", lambda _: {"username": "test@example.org"}
    )
    monkeypatch.setattr("local_host.project_tracking.call_structured_model", model)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=URL,
            headers={"Origin": URL},
        ) as client,
    ):
        account = dict(
            email_address="test@example.org",
            imap_host="imap.example.org",
            imap_port=993,
            credential_ref="local",
            folders=[{"name": "INBOX", "folder_ref": "INBOX"}],
        )
        service.store.set_config("account", account)
        control = ROOT + "/discovery/"
        scope = {"scope": tracker.scope()}
        assert (
            await client.post(control + "automation", json={**scope, "enabled": True})
        ).status_code == 401
        token = sign_token(settings.service_token, "launch", int(time.time()) + 60)
        assert (
            await client.post("/api/workspace/session", json={"token": token})
        ).is_success

        async def post(path, **body):
            r = await client.post(control + path, json={**scope, **body})
            assert r.is_success, r.text

        async def report():
            if tracker.task:
                await tracker.task
            return (await client.get(ROOT)).json()

        await post("automation", enabled=True)
        first = await report()
        assert first["tracking"]["enabled"]
        assert first["tracking"]["excluded"] == first["tracking"]["duplicates"] == 1
        assert fetched == [1]
        task = first["discovery"]["groups"][0]["tasks"][0]
        assert task["due"] == "2026-12-15" and task["estimated"]
        await post("task", id=task["id"], done=False, due="2026-12-14")
        assert (await report())["discovery"]["priorities"][0]["due"] == "2026-12-14"
        mails.update(
            {
                4: message(4, "回复", "报价已发送", 1),
                5: message(5, "检验", "请在2026年12月19日验收"),
            }
        )
        await post("sync")
        second = await report()
        assert second["tracking"]["retry"] == 1
        assert second["discovery"]["business"] == 2
        assert second["discovery"]["groups"][0]["tasks"][0]["done"]
        await post("sync")
        third = await report()
        assert third["tracking"]["retry"] == 0
        assert len(third["discovery"]["groups"]) == 2
        assert third["discovery"]["priorities"][0]["due"] == "2026-12-19"
        assert third["discovery"]["business"] == 3 and fetched == [1, 4, 5, 5]
        await post("sync")
        assert (await report())["discovery"] == third["discovery"]
        assert len(calls) == 4
        original = third["discovery"]["groups"][0]["sources"][0]["id"]
        assert (
            await client.get(control + "sources/" + original + "/raw")
        ).content == mails[4]
        event = dict(day="2026-12-19", title="交接", clock="10:30")
        await post("event", **event)
        saved = (await report())["discovery"]["events"][0]
        assert saved["clock"] == "10:30"
        await post("event", **{**saved, "title": "已变更"})
        assert (await report())["discovery"]["events"][0]["title"] == "已变更"
        assert (
            await client.post(
                control + "event", json={**scope, **event, "day": "2026-02-30"}
            )
        ).status_code == 422
        q = await client.post("/api/workspace/chat", json={"message": "打开项目日历"})
        assert q.json()["project_tab"] == "calendar"
        await post("event", **saved, remove=True)
        assert not (await report())["discovery"]["events"]
        await post("automation", enabled=False)
        assert not (await report())["tracking"]["enabled"]
        mails[6] = message(6, "交接事项", "归属有待确认")
        await post("sync")
        review = (await report())["discovery"]["review"][0]
        sid = review["id"]
        owner = third["discovery"]["groups"][0]["id"]
        mid = cache_key("<m-6@example.org>")
        key = discovery_key(account)
        state = service.store.config(key)
        assert state["message_keys"][sid] == mid and state["ids"][mid] == ""
        # Legacy review items retain the encrypted original but no reverse index.
        del state["message_keys"][sid]
        service.store.set_config(key, state)
        path = control + "assignment"
        assign = {**scope, "id": sid, "action": "existing", "project": owner}
        assert (
            await client.post(path, json={**assign, "scope": "a" * 16})
        ).status_code == 409
        assert (
            await client.post(path, json={**assign, "project": "a" * 12})
        ).status_code == 409
        assert (
            await client.post(path, json={**assign, "action": "ignore"})
        ).status_code == 422
        tracker.live_key, tracker.live = key, state
        assert (await client.post(path, json=assign)).status_code == 409
        tracker.live_key, tracker.live = "", {}
        assert (await client.post(path, json=assign)).is_success
        assert (await client.post(path, json=assign)).status_code == 409
        current = (await report())["discovery"]
        assert not current["review"] and current["business"] == 4
        assert current["groups"][0]["tasks"] == third["discovery"]["groups"][0]["tasks"]
        assert current["groups"][0]["sources"][0]["id"] == sid
        assert service.store.config(key)["ids"][mid] == owner
        assert mid not in str(current)
        token = current["assignments"][0]["token"]
        await post("assignment", id=sid, action="undo", token=token)
        assert (await report())["discovery"]["review"] == [review]
        await post("assignment", id=sid, action="ignore")
        ignored = (await report())["discovery"]
        assert not ignored["review"] and ignored["business"] == 3
        assert service.store.config(key)["ids"][mid] == ""
        assert (await client.get(control + "sources/" + sid + "/raw")).content == mails[
            6
        ]
        undo = {**scope, "id": sid, "action": "undo", "token": token}
        assert (await client.post(path, json=undo)).status_code == 409
        await post(
            "assignment",
            id=sid,
            action="undo",
            token=ignored["assignments"][0]["token"],
        )
        await post("assignment", id=sid, action="new", name="新交接")
        created = (await report())["discovery"]
        assert created["groups"][-1]["name"] == "新交接"
        mails[7] = message(7, "回复交接", "交接已经完成", 6)
        await post("sync")
        after = (await report())["discovery"]
        assert len(after["groups"][-1]["sources"]) == 2
        await post(
            "assignment",
            id=sid,
            action="undo",
            token=created["assignments"][0]["token"],
        )
        corrected = (await report())["discovery"]
        assert corrected["review"] == [review]
        assert len(corrected["groups"][-1]["sources"]) == 1
        assert corrected["groups"][-1]["status"] == "交接已经完成"
        assert service.store.config(key)["ids"][mid] == ""
        service.store.set_config("account", {**account, "credential_ref": "different"})
        assert (await client.post(path, json=assign)).status_code == 409
        assert (
            await client.post(control + "automation", json={**scope, "enabled": True})
        ).status_code == 409
        assert "discovery" not in (await report())
        assert (
            await client.get(control + "sources/" + original + "/raw")
        ).status_code == 404
        assert not (await client.get("/api/workspace/chat")).json()["messages"]


@pytest.mark.asyncio
async def test_personal_report_is_bound_to_its_connection(
    settings: HostSettings,
) -> None:
    stores = LocalStores(settings.database_path, settings.encryption_secret)
    app = create_host_app(
        settings, stores, build_broker(settings, settings.database_path)
    )
    account = {
        "email_address": "owner@example.org",
        "imap_host": "imap.example.org",
        "imap_port": 993,
        "credential_ref": "original",
        "folders": [{"folder_ref": "INBOX"}],
    }
    ref = {"folder": "INBOX", "validity": "42", "uid": 3}
    original = message(3, "Receipt", "Application received")
    service = app.state.resume_screening
    path = ROOT + "/discovery/sources/7"
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=URL,
            headers={"Origin": URL},
        ) as client,
    ):
        service.store.set_config("account", account)
        service.store.set_config(
            discovery_key(account),
            {"report": {"title": "Private"}, "sources": {"7": ref}},
        )
        _cache_raw(service, _raw_cache_key(account["email_address"], **ref), original)
        assert (await client.get(path)).status_code == 401
        token = sign_token(settings.service_token, "launch", int(time.time()) + 60)
        assert (
            await client.post("/api/workspace/session", json={"token": token})
        ).is_success
        dash = (await client.get(ROOT)).json()
        assert dash["discovery"] == {"title": "Private"}
        assert "sources" not in dash
        assert (await client.get(path)).json()["subject"] == "Receipt"
        assert (await client.get(path + "/raw")).content == original
        assert (await client.get(ROOT + "/discovery/sources/3")).status_code == 404
        service.store.set_config("account", {**account, "folders": []})
        assert (await client.get(path)).status_code == 404
        for other in ({**account, "credential_ref": "new"}, {}):
            service.store.set_config("account", other)
            assert "discovery" not in (await client.get(ROOT)).json()
            assert (await client.get(path + "/raw")).status_code == 404


@pytest.mark.asyncio
async def test_readonly_project_flow_and_scoped_reports(
    settings: HostSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    mail1 = message(1, "P-17 验收", "客户确认18日验收")
    reader = Reader(
        [
            mail1,
            message(2, "回复", "建议22日验收", 1),
            message(3, "P-17 新日期", "客户同意22日验收"),
            message(4, "转发 P-17", "仅转发\n> 客户确认18日验收"),
            mail1,
            message(5, "P-17 P-18", "两项目共同讨论"),
            message(6, "P-17 验证码", "123456"),
            message(7, "未归属", "追加事项"),
        ]
    )
    calls = []

    async def analyze(
        settings: Any, *, payload: dict[str, Any], **kwargs: Any
    ) -> dict[str, Any]:
        text = payload["subject_body_attachments"][1]
        calls.append(text)
        return {"changes": []} if text == "仅转发" else model_result(text)

    monkeypatch.setattr("local_host.project_inbox.call_structured_model", analyze)
    stores = LocalStores(settings.database_path, settings.encryption_secret)
    app = create_host_app(
        settings, stores, build_broker(settings, settings.database_path)
    )
    inbox: ProjectInbox = app.state.project_inbox
    monkeypatch.setattr(inbox.workspace, "reader", lambda _: reader)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=URL,
            headers={"Origin": URL},
        ) as client,
    ):
        assert (await client.get(ROOT)).status_code == 401
        token = sign_token(settings.service_token, "launch", int(time.time()) + 60)
        assert (
            await client.post("/api/workspace/session", json={"token": token})
        ).is_success
        body = {
            "email_address": "projects@example.org",
            "authorization_code": "fake-app-password",
            "imap_host": "imap.example.org",
            "auto_sync": False,
        }
        assert (
            await client.post(
                ROOT + "/connect", headers={"Origin": "https://other.test"}, json=body
            )
        ).status_code == 403
        assert (await client.post(ROOT + "/connect", json=body)).is_success
        assert not inbox.workspace.status()["account"]["connected"]
        for code in ["P-17", "P-18"]:
            assert (
                await client.post(
                    ROOT + "/configure",
                    json={
                        "code": code,
                        "name": "设备交付" + code,
                        "readers": ["reader-" + code],
                        "reviewers": ["review-" + code],
                    },
                )
            ).is_success
        assert (await client.post(ROOT + "/sync", json={})).status_code == 202
        await inbox.task
        first = await client.get(ROOT)
        assert (
            "fake-app-password" not in first.text and "credential_ref" not in first.text
        )
        assert first.headers["cache-control"] == "no-store"
        dash = first.json()
        assert dash["coverage"]["counts"] == {
            "processed": 4,
            "duplicate": 1,
            "unassigned": 1,
            "ambiguous": 1,
            "excluded": 1,
        }
        assert calls == [
            "客户确认18日验收",
            "建议22日验收",
            "客户同意22日验收",
            "仅转发",
        ]
        assert not dash["report"]["changes"]
        assert "客户确认18日验收" not in dash["report"]["text"]
        for due in ["2026-12-18", "2026-12-18", "2026-12-22"]:
            pending = dash["report"]["pending"][0]
            payload = {
                "id": pending["id"],
                "approve": True,
                "expected_revision": pending["expected_revision"],
            }
            approved = await client.post(ROOT + "/P-17/review", json=payload)
            assert approved.status_code == 200
            assert (
                await client.post(ROOT + "/P-17/review", json=payload)
            ).status_code == 409
            dash = (await client.get(ROOT)).json()
            assert dash["report"]["items"][0]["due"] == due
        chat = await client.post(
            "/api/workspace/chat", json={"message": "汇总 P-17 本周项目进展，生成周报"}
        )
        assert chat.json()["view"] == "projects"
        assert chat.json()["period"] == "week"
        assert chat.json()["project_code"] == "P-17"
        events = inbox.store.events(inbox.account()["scope"], "P-17")
        before = build_report(
            "设备", events, "all", datetime(2026, 12, 21, 15, 59, tzinfo=UTC)
        )
        after = build_report(
            "设备", events, "all", datetime(2026, 12, 21, 16, tzinfo=UTC)
        )
        assert not before["items"][0]["due_check"] and after["items"][0]["due_check"]
        assert not after["items"][0]["closed"]
        assert "由 2026-12-18 改至 2026-12-22" in after["text"]
        assert "建议22日验收" not in after["text"]
        assert len(after["changes"]) == 3
        source = events[0]["source"]
        assert (await client.get(ROOT + f"/P-17/sources/{source}/raw")).content == mail1
        assert (await client.get(ROOT + f"/P-18/sources/{source}")).status_code == 404
        url = "/v1/mail-host/projects"
        headers = {
            "Authorization": "Bearer " + settings.service_token,
            "X-MailHub-Tenant": "b4-tenant",
            "X-MailHub-Subject": "reader-P-17",
        }
        assert (await client.get(url)).status_code == 401
        assert len((await client.get(url, headers=headers)).json()["data"]) == 1
        forbidden = await client.get(url + "/P-18/report", headers=headers)
        assert forbidden.status_code == 404
        allowed = await client.get(url + "/P-17/report", headers=headers)
        assert allowed.status_code == 200
        assert "quote" not in allowed.text and "client@example" not in allowed.text
        review_headers = {**headers, "X-MailHub-Subject": "review-P-17"}
        activity = url + "/P-17/events"
        assert (await client.get(activity)).status_code == 401
        assert (
            await client.get(url + "/P-18/events", headers=headers)
        ).status_code == 404
        feed = (await client.get(activity, headers=headers)).json()["data"]
        assert feed["items"] and all(
            i["status"] == "approved" and "actor" not in i for i in feed["items"]
        )
        assert not (
            await client.get(
                activity, params={"after": feed["next_cursor"]}, headers=headers
            )
        ).json()["data"]["items"]
        audit = (
            await client.get(activity, headers=review_headers, params={"limit": 1})
        ).json()["data"]
        assert audit["has_more"] and audit["items"][0]["status"] == "pending"
        assert "quote" not in audit["items"][0]
        # Reader cursors must resume exactly once per approved change, even
        # though the underlying log contains hidden reviewer events too.
        cursor = 0
        resumed = []
        for _ in range(4):
            page = (
                await client.get(
                    activity, headers=headers, params={"limit": 1, "after": cursor}
                )
            ).json()["data"]
            resumed.extend(page["items"])
            cursor = page["next_cursor"]
            if not page["has_more"]:
                break
        assert len(resumed) == 3 and resumed == feed["items"]
        original = url + f"/P-17/sources/{source}"
        assert (await client.get(original, headers=headers)).status_code == 404
        assert (await client.get(original, headers=review_headers)).status_code == 200
        assert (
            await client.get(url + f"/P-18/sources/{source}", headers=review_headers)
        ).status_code == 404
        # Also deny a reviewer of another project requesting this source
        # through an otherwise authorized project path.
        other_reviewer = {**headers, "X-MailHub-Subject": "review-P-18"}
        assert (
            await client.get(url + f"/P-18/sources/{source}", headers=other_reviewer)
        ).status_code == 404
        assert (await client.get(activity, headers=other_reviewer)).status_code == 404
        assert (
            await client.post(ROOT + "/P-18/claim", json={"source": int(source)})
        ).status_code == 404
        spec = inbox.specs(inbox.account())["P-17"]

        async def revoked_during_parse(*args, **kwargs):
            inbox.configure(spec.model_copy(update={"reviewers": []}))
            return {"subject": "must not escape"}

        with monkeypatch.context() as temporary:
            temporary.setattr(
                "local_host.project_routes.present_message", revoked_during_parse
            )
            denied = await client.get(original, headers=review_headers)
            assert denied.status_code == 404 and "must not escape" not in denied.text
        inbox.configure(spec)
        with pytest.raises(ProjectError):
            inbox.review("P-17", events[0]["id"], False, None, "reader-P-17")
        assert (
            await client.get(url, headers={**headers, "X-MailHub-Tenant": "other"})
        ).status_code == 403
        assert (await client.post(ROOT + "/sync", json={})).is_success
        await inbox.task
        assert reader.pages == [0, 8] and len(calls) == 4
        claim = dash["unassigned"][0]
        assert (
            await client.post(ROOT + "/P-17/claim", json={"source": int(claim["id"])})
        ).is_success
        await inbox.task
        assert calls[-1] == "追加事项"
        assert (
            await client.post(ROOT + "/P-18/claim", json={"source": int(claim["id"])})
        ).status_code == 404
        pending = inbox.report("P-17", "week")["pending"][0]
        decision = {
            "id": pending["id"],
            "approve": False,
            "expected_revision": pending["expected_revision"],
        }
        assert (
            await client.post(url + "/P-17/review", headers=headers, json=decision)
        ).status_code == 404
        assert (
            await client.post(
                url + "/P-17/review", headers=review_headers, json=decision
            )
        ).is_success
        assert "追加事项" not in inbox.report("P-17", "week")["text"]
        assert (await client.post(ROOT + "/disconnect", json={})).is_success
        assert not (await client.get(ROOT)).json()["projects"]


@pytest.mark.asyncio
async def test_resume_after_failure_without_starvation_or_backdating(
    settings: HostSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    reader = Reader([message(i, "P-17 验收", f"第{i}封确认") for i in range(1, 26)])

    def service() -> ProjectInbox:
        stores = LocalStores(settings.database_path, settings.encryption_secret)
        stores.initialize()
        workspace = ScreeningService(settings, stores)
        workspace.initialize()
        monkeypatch.setattr(workspace, "reader", lambda _: reader)
        inbox = ProjectInbox(workspace)
        inbox.store.initialize()
        return inbox

    inbox = service()
    attempts = []

    async def model(
        settings: Any, *, payload: dict[str, Any], **kwargs: Any
    ) -> dict[str, Any]:
        text = payload["subject_body_attachments"][1]
        attempts.append(text)
        if len(attempts) == 1:
            raise GatewayError("model_gateway_unavailable")
        if len(attempts) == 2:
            return model_result("无依据的结论")
        return model_result(text)

    monkeypatch.setattr("local_host.project_inbox.call_structured_model", model)
    await inbox.connect("projects@example.org", "testing", "imap.example.org", False)
    inbox.configure(ProjectSpec(code="P-17", name="设备"))
    inbox.start()
    await inbox.task
    assert reader.pages == [0, 10, 20]
    dashboard = inbox.dashboard(None, "week")
    assert dashboard["coverage"]["counts"] == {"retry": 2, "processed": 23}
    assert dashboard["report"]["coverage"]["incomplete"]
    pending = dashboard["report"]["pending"][-1]
    inbox.review("P-17", pending["id"], True, None)
    restored = service()
    restored.start()
    await restored.task
    updated = restored.dashboard(None, "week")
    assert updated["coverage"]["counts"] == {"processed": 25}
    assert not updated["report"]["coverage"]["incomplete"]
    stale = updated["report"]["pending"][0]
    assert stale["stale"]
    with pytest.raises(ProjectError, match="project_revision_conflict"):
        restored.review("P-17", stale["id"], True, pending["id"])
    assert attempts[-2:] == ["第1封确认", "第2封确认"]
    before = restored.store.activity(restored.account()["scope"], "P-17", 0, 200, True)
    restored.start(reset=True)
    await restored.task
    assert (
        restored.store.activity(restored.account()["scope"], "P-17", 0, 200, True)
        == before
    )
    assert len(attempts) == 27
    assert restored.dashboard(None, "week")["coverage"]["cursor"] == 25


@pytest.mark.asyncio
async def test_reset_preserves_claimed_retry_and_emits_one_event(
    settings: HostSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores = LocalStores(settings.database_path, settings.encryption_secret)
    stores.initialize()
    workspace = ScreeningService(settings, stores)
    workspace.initialize()
    inbox = ProjectInbox(workspace)
    inbox.store.initialize()
    reader = Reader([message(1, "物流进度", "确认已经交接")])
    monkeypatch.setattr(workspace, "reader", lambda _: reader)
    attempts = []

    async def model(*args, **kwargs):
        attempts.append(kwargs["payload"]["project"])
        if len(attempts) == 1:
            raise GatewayError("model_gateway_unavailable")
        return model_result("确认已经交接")

    monkeypatch.setattr("local_host.project_inbox.call_structured_model", model)
    await inbox.connect("projects@example.org", "test", "imap.example.org", False)
    inbox.configure(ProjectSpec(code="P-17", name="交接"))
    inbox.start()
    await inbox.task
    sid = int(inbox.dashboard(None, "week")["unassigned"][0]["id"])
    inbox.start(claim=(sid, "P-17"))
    await inbox.task
    assert inbox.dashboard(None, "week")["coverage"]["counts"] == {"retry": 1}
    inbox.start(reset=True)
    await inbox.task
    dashboard = inbox.dashboard(None, "week")
    assert dashboard["coverage"]["counts"] == {"processed": 1}
    assert dashboard["coverage"]["error"] is None
    assert attempts == ["交接", "交接"]
    assert dashboard["report"]["pending"][0]["source"] == str(sid)
    assert (
        len(
            inbox.store.activity(inbox.account()["scope"], "P-17", 0, 20, True)["items"]
        )
        == 1
    )


@pytest.mark.asyncio
async def test_scope_expansion_older_mail_and_attachment_only_evidence(
    settings: HostSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    older = EmailMessage()
    older["Subject"] = "设备交付"
    older["Message-ID"] = "<early@example.org>"
    older["To"] = "agent-17@example.org"
    older.set_content("<p>请查收附件</p>", subtype="html")
    older.add_attachment("原计划18日交付", filename="计划.txt")
    reader = Reader([older.as_bytes(), message(2, "P-17 设备", "最新计划22日交付")])
    reader.hidden = {1}
    stores = LocalStores(settings.database_path, settings.encryption_secret)
    stores.initialize()
    workspace = ScreeningService(settings, stores)
    workspace.initialize()
    inbox = ProjectInbox(workspace)
    inbox.store.initialize()
    monkeypatch.setattr(workspace, "reader", lambda _: reader)

    async def model(
        settings: Any, *, payload: dict[str, Any], **kwargs: Any
    ) -> dict[str, Any]:
        parts = payload["subject_body_attachments"]
        return model_result(parts[-1].strip())

    monkeypatch.setattr("local_host.project_inbox.call_structured_model", model)
    await inbox.connect("projects@example.org", "testing", "imap.example.org", False)
    inbox.configure(ProjectSpec(code="P-17", name="设备", alias="agent-17@example.org"))
    inbox.start()
    await inbox.task
    first = inbox.report("P-17", "all")
    assert first["coverage"]["incomplete"]
    inbox.review("P-17", first["pending"][0]["id"], True, None)
    reader.hidden.clear()
    inbox.start()
    await inbox.task
    final = inbox.report("P-17", "all")
    assert not final["coverage"]["incomplete"]
    assert final["items"][0]["due"] == "2026-12-22"
    assert final["pending"][0]["stale"]
    assert final["pending"][0]["source_part"] == 2
    assert "原计划18日交付" not in final["text"]


@pytest.mark.parametrize(
    "policy",
    [
        {"kinds": []},
        {"kinds": ["risk", "risk"]},
        {"kinds": ["send"]},
        {"include_attachments": "false"},
        {"responsibility": "X" * 301},
        {"report_time": "24:00"},
        {"cadence": "hour"},
        {"auto_approve": True},
    ],
)
def test_project_agent_rejects_invalid_scope_and_authority(
    policy: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError):
        ProjectSpec.model_validate({"code": "P-17", "name": "设备", "agent": policy})


def test_project_agent_reporting_windows_use_beijing_calendar() -> None:
    friday = datetime(2026, 12, 18, 10, tzinfo=UTC)
    weekly = ProjectAgent(cadence="week")
    assert not ProjectAgent().report_due(friday, None)
    assert not weekly.report_due(friday - timedelta(seconds=1), None)
    assert weekly.report_due(friday, None)
    assert weekly.report_due(friday + timedelta(days=2), None)
    latest = {"date": "2026-12-18", "period": "week"}
    assert not weekly.report_due(friday + timedelta(days=2), latest)
    assert not weekly.report_due(friday + timedelta(days=3), latest)
    assert weekly.report_due(friday + timedelta(days=7), latest)
    daily = ProjectAgent(cadence="day", report_time="00:00")
    latest = {"date": "2026-12-18", "period": "day"}
    assert not daily.report_due(friday + timedelta(hours=5, minutes=59), latest)
    assert daily.report_due(friday + timedelta(hours=6), latest)


@pytest.mark.asyncio
async def test_project_agent_limits_model_input_suggestions_and_scheduled_text(
    settings: HostSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores = LocalStores(settings.database_path, settings.encryption_secret)
    stores.initialize()
    workspace = ScreeningService(settings, stores)
    workspace.initialize()
    inbox = ProjectInbox(workspace)
    inbox.store.initialize()
    first = EmailMessage()
    first["Subject"] = "P-17 交付"
    first.set_content("请查收附件")
    first.add_attachment("附件独有计划", filename="计划.txt")
    reader = Reader([first.as_bytes()])
    monkeypatch.setattr(workspace, "reader", lambda _: reader)
    calls: list[dict[str, Any]] = []

    async def analyze(
        settings: Any, *, payload: dict[str, Any], **kwargs: Any
    ) -> dict[str, Any]:
        calls.append(payload)
        if len(calls) == 1:
            return model_result("附件独有计划")
        result = model_result(payload["subject_body_attachments"][1])
        result["changes"].append(
            {**result["changes"][0], "kind": "plan", "summary": "范围外的计划"}
        )
        return result

    monkeypatch.setattr("local_host.project_inbox.call_structured_model", analyze)
    await inbox.connect("projects@example.org", "testing", "imap.example.org", False)
    base = ProjectSpec(code="P-17", name="设备", readers=["reader"])
    inbox.configure(base)
    inbox.configure(ProjectSpec(code="P-18", name="其他"))
    inbox.start()
    await inbox.task
    assert "附件独有计划" in calls[0]["subject_body_attachments"][-1]
    with pytest.raises(ProjectError, match="project_sensitive_responsibility"):
        inbox.configure(
            base.model_copy(
                update={"agent": ProjectAgent(responsibility="密码=secret123")}
            )
        )
    agent = ProjectAgent(
        responsibility="只看交付风险",
        kinds=["risk"],
        include_attachments=False,
        cadence="day",
        report_time="00:00",
    )
    inbox.configure(base.model_copy(update={"agent": agent}))
    inbox.configure(base)  # Older clients omit the agent while editing access.
    account = inbox.account()
    assert inbox.specs(account)["P-17"].agent == agent
    second = EmailMessage()
    second["Subject"] = "P-17 回复"
    second.set_content("建议延期")
    second.add_attachment("不应提供给模型", filename="说明.txt")
    conflict = EmailMessage()
    conflict["Subject"] = "P-17 往来"
    conflict.set_content("建议延期")
    conflict.add_attachment("另涉 P-18", filename="其他.txt")
    reader.messages.extend(
        [second.as_bytes(), conflict.as_bytes(), message(4, "P-18", "其他建议")]
    )
    inbox.start()
    await inbox.task
    assert len(calls) == 3
    assert calls[1]["responsibility"] == "只看交付风险"
    assert calls[1]["allowed_kinds"] == ["risk"]
    assert calls[1]["subject_body_attachments"] == ["P-17 回复", "建议延期"]
    assert not calls[1]["recent"]
    assert not calls[2]["responsibility"] and not calls[2]["recent"]
    dash = inbox.dashboard("P-17", "day")
    assert dash["coverage"]["counts"]["ambiguous"] == 1
    pending = dash["report"]["pending"]
    assert [p["kind"] for p in pending] == ["plan", "risk"]
    assert pending[0]["source_part"] == 2
    inbox.review("P-17", pending[1]["id"], True, None)
    approved = inbox.report("P-17", "all")["changes"][0]
    now = datetime.fromisoformat(approved["reviewed_at"]).astimezone(BUSINESS_TZ)
    inbox._scheduled_reports(account, now)
    snapshot = inbox.dashboard("P-17", "week")["scheduled_report"]
    assert set(snapshot) == {"period", "date", "text", "generated_at"}
    assert snapshot["period"] == "day" and "建议延期" in snapshot["text"]
    assert "附件独有计划" not in snapshot["text"] and "其他建议" not in snapshot["text"]
    assert inbox.dashboard("P-18", "week")["scheduled_report"] is None
    assert "只看交付风险" not in str(inbox.report("P-17", "day", "reader"))
    inbox._scheduled_reports(account, now.replace(hour=23, minute=59, second=59))
    assert inbox.dashboard("P-17", "day")["scheduled_report"] == snapshot
    inbox.disconnect()
    await inbox.connect("projects@example.org", "testing", "other.example.org", False)
    inbox.configure(base)
    assert inbox.dashboard("P-17", "day")["scheduled_report"] is None
