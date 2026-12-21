"""Loopback-only synthetic project inbox for the OPS HTTP integration suite."""

from __future__ import annotations

import os
import secrets
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from mailhub.projects import ProjectSpec

from local_host.config import HostSettings
from local_host.project_handoff import handoff_routes
from local_host.project_inbox import ACCOUNT, ProjectInbox
from local_host.project_store import ProjectError
from local_host.screening_store import ScreeningStore

SCOPE = "a" * 64
REVIEWER = "ops-reviewer"


def seed(inbox: ProjectInbox, *, approve: bool = True) -> str:
    inbox.data.set_config(
        ACCOUNT,
        dict(
            scope=SCOPE,
            credential_ref="synthetic",
            auto_sync=False,
            email_address="projects@example.test",
            imap_host="imap.example.test",
        ),
    )
    inbox.configure(
        ProjectSpec(
            code="DEMO", name="联调项目", reviewers=[REVIEWER], readers=["reader"]
        )
    )
    msg = EmailMessage()
    msg["From"] = "client@example.test"
    msg["Subject"] = "DEMO 设备交付"
    text = "请提交设备验收报告"
    msg.set_content(text)
    inbox.store.save(
        SCOPE,
        "1",
        1,
        "processed",
        dict(sender=msg["From"], subject=msg["Subject"], date="2026-12-20"),
        project="DEMO",
        raw=msg.as_bytes(),
        changes=[
            dict(
                topic="设备验收报告",
                summary=text,
                kind="plan",
                quote=text,
                owner="",
                due=None,
                source_part=1,
            )
        ],
    )
    change = inbox.store.events(SCOPE, "DEMO")[0]["id"]
    if approve:
        inbox.review("DEMO", change, True, None, REVIEWER)
    return str(change)


def fixture_app() -> FastAPI:
    root = Path(__file__).resolve().parents[2] / "work" / "unified"
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"fixture-{uuid4().hex}.db"
    settings = HostSettings(
        service_token=secrets.token_urlsafe(),
        encryption_secret=secrets.token_urlsafe(),
        database_path=path,
        mailhub_api_url="http://127.0.0.1:18373",
        gmail_enabled=False,
        gmail_client_id="",
        gmail_client_secret="",
        gmail_redirect_uri="",
        gmail_scopes=(),
        ai_gateway_url=None,
        ai_gateway_api_key="",
        ai_gateway_model="",
        ops_token=os.environ["MAILHUB_FIXTURE_TOKEN"],
        ops_verify_key=os.environ["MAILHUB_OPS_VERIFY_KEY"],
    )
    settings.validate()
    settings.validate_ops()
    store = ScreeningStore(path, settings.encryption_secret)
    store.initialize()
    inbox = ProjectInbox(SimpleNamespace(store=store, settings=settings))
    inbox.store.initialize()
    seed(inbox)
    app = FastAPI()

    @app.exception_handler(ProjectError)
    async def error(_request: Request, exc: ProjectError) -> JSONResponse:
        return JSONResponse(status_code=exc.status, content={"code": exc.code})

    app.include_router(handoff_routes(inbox))
    return app


if __name__ == "__main__":
    uvicorn.run(
        fixture_app(),
        host="127.0.0.1",
        port=int(os.getenv("MAILHUB_FIXTURE_PORT", "18373")),
    )
