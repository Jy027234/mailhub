"""Explicit browser gate. Build the workspace to work/unified/browser-build first."""

import os
import secrets
import socket
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path

import httpx
import uvicorn
from fastapi.staticfiles import StaticFiles

from local_host.screening_routes import sign_token
from serve_project_bridge import seed
from test_project_handoff import ITEMS, OPS, SignRequests, host, proof
from test_project_inbox import settings  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]


def test_reply_in_built_workspace(settings):  # noqa: F811
    signer = SignRequests()
    config = replace(
        settings,
        service_token=secrets.token_urlsafe(),
        encryption_secret=secrets.token_urlsafe(),
        ops_token=secrets.token_urlsafe(),
        ops_verify_key=signer.public,
    )
    app = host(config)
    route = next(r for r in app.routes if getattr(r, "path", "") == "/workspace")
    route.app = StaticFiles(directory=ROOT / "work/unified/browser-build", html=True)
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]})
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(0.1)
            assert server.started
            change = seed(app.state.project_inbox)
            decision = proof()
            headers = {**OPS, "Authorization": "Bearer " + config.ops_token}
            with httpx.Client(
                trust_env=False, base_url=url, headers=headers, auth=signer
            ) as client:
                endpoint = f"{ITEMS}/{change}/reply-draft"
                draft = client.post(endpoint, json=decision)
                assert draft.status_code == 200
                launch = sign_token(
                    config.service_token, "launch", int(time.time()) + 90
                )
                subprocess.run(
                    ["node", "scripts/check-project-reply.mjs"],
                    cwd=ROOT / "packages/mailhub/ui",
                    env={
                        **os.environ,
                        "MAILHUB_TEST_ORIGIN": url,
                        "MAILHUB_TEST_LOGIN": launch,
                    },
                    timeout=65,
                    check=True,
                )
                assert draft.json() == client.post(endpoint, json=decision).json()
                assert app.state.mail_outbox.list() == []
        finally:
            server.should_exit = True
            thread.join(10)
            assert not thread.is_alive()
