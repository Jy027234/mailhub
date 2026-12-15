from pathlib import Path
import time

import httpx
import pytest

from local_host.app import create_host_app
from local_host.broker import build_broker
from local_host.calendar_import import _events
from local_host.config import HostSettings
from local_host.project_store import ProjectError
from local_host.screening_routes import sign_token
from local_host.stores import LocalStores

URL = "http://127.0.0.1:8090"
ROOT = "/api/workspace/projects"
PATH = ROOT + "/discovery/calendar-import"


def calendar(*events: str) -> str:
    return "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            *(f"BEGIN:VEVENT\r\n{e}\r\nEND:VEVENT" for e in events),
            "END:VCALENDAR",
            "",
        ]
    )


@pytest.mark.parametrize(
    "text",
    [
        "bad",
        calendar("UID:x")[:-6],
        calendar(*(["UID:x"] * 501)),
        calendar("UID:x").replace("VERSION", "METHOD:CANCEL\nVERSION"),
    ],
)
def test_reject_invalid_file(text: str) -> None:
    with pytest.raises(ProjectError):
        _events(text)


@pytest.mark.asyncio
async def test_ics_preview_import_and_local_changes(tmp_path: Path) -> None:
    settings = HostSettings(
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
    stores = LocalStores(settings.database_path, settings.encryption_secret)
    app = create_host_app(
        settings, stores, build_broker(settings, settings.database_path)
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=URL,
            headers={"Origin": URL},
        ) as client,
    ):
        app.state.resume_screening.store.set_config(
            "account",
            {
                "email_address": "test@example.org",
                "imap_host": "imap.example.org",
                "imap_port": 993,
                "credential_ref": "x",
            },
        )
        assert (await client.post(PATH, json={})).status_code == 401
        token = sign_token(settings.service_token, "launch", int(time.time()) + 60)
        assert (
            await client.post("/api/workspace/session", json={"token": token})
        ).is_success
        scope = (await client.get(ROOT)).json()["tracking"]["scope"]
        event = "UID:1\nSUMMARY:项目\\,\n 验收\nDTSTART:20261214T233000Z"
        text = calendar(
            event,
            "UID:2\nSUMMARY:培训\nDTSTART;VALUE=DATE:20261216",
            "UID:3\nSUMMARY:跟进\nDTSTART;TZID=Asia/Shanghai:20261216T123000",
            event.replace("UID:1", "UID:4") + "\nRRULE:FREQ=DAILY",
            event.replace("UID:1", "UID:5").replace(
                "DTSTART:", "DTSTART;TZID=Europe/London:"
            ),
            "UID:6",
            "UID:6",
            "UID:7\nSUMMARY:测试\nDTSTART;VALUE=DATE:20260229",
        )
        body = {"scope": scope, "text": text}
        assert (
            await client.post(PATH, json={**body, "scope": "0" * 16})
        ).status_code == 409
        preview = (await client.post(PATH, json=body)).json()
        assert "discovery" not in (await client.get(ROOT)).json()
        rows = preview["rows"]
        assert rows[0] == {
            "action": "新增",
            "day": "2026-12-15",
            "clock": "07:30",
            "title": "项目,验收",
        }
        assert rows[1]["clock"] == "" and rows[2]["clock"] == "12:30"
        assert all(row["reason"] for row in rows[3:])
        assert (
            await client.post(PATH, json={**body, "revision": preview["revision"]})
        ).json() == {"saved": 3}
        assert (await client.post(PATH, json=body)).json()["rows"][0][
            "reason"
        ] == "无变化"
        saved = (await client.get(ROOT)).json()["discovery"]["events"][0]
        body["text"] = calendar(event.replace("项目", "二次"))
        revision = (await client.post(PATH, json=body)).json()["revision"]
        assert (
            await client.post(PATH, json={**body, "revision": revision})
        ).json() == {"saved": 1}
        latest = (await client.get(ROOT)).json()["discovery"]["events"]
        assert (
            len(latest) == 3
            and latest[0]["id"] == saved["id"]
            and latest[0]["title"] == "二次,验收"
        )
        body["text"] = calendar(event)
        stale = (await client.post(PATH, json=body)).json()["revision"]
        for remove, reason in [(False, "本地已编辑"), (True, "本地已删除")]:
            assert (
                await client.post(
                    ROOT + "/discovery/event",
                    json={**saved, "scope": scope, "title": "手动", "remove": remove},
                )
            ).is_success
            assert (
                await client.post(PATH, json={**body, "revision": stale})
            ).status_code == 409
            assert (await client.post(PATH, json=body)).json()["rows"][0][
                "reason"
            ] == reason
