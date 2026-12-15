"""Exercise real product handlers with only a local synthetic host and SQLite."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import mailhub_agentctl_handlers as handlers


def invocation(**arguments: Any) -> dict[str, Any]:
    return {
        "metadata": {"actor_user_id": "reader", "tenant_id": "b4-tenant"},
        "trace_id": "trace-1",
        "idempotency_key": "op-1",
        "validated_arguments": arguments,
    }


@pytest.fixture()
def host(monkeypatch: pytest.MonkeyPatch) -> Any:
    calls: list[tuple[str, str, str, str]] = []
    token = secrets.token_hex(24)

    class Host(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def do_GET(self) -> None:
            actor = self.headers.get("X-MailHub-Subject")
            calls.append(
                (
                    self.path,
                    actor,
                    self.headers.get("X-Trace-Id"),
                    self.headers.get("Idempotency-Key"),
                )
            )
            if (
                self.headers.get("Authorization") != "Bearer " + token
                or self.headers.get("X-MailHub-Tenant") != "b4-tenant"
                or actor not in {"reader", "agentctl-integration-smoke"}
            ):
                self.send_error(403)
                return
            item = {
                "topic": "试点",
                "owner": "陈工",
                "summary": "已确认",
                "kind": "plan",
                "due": None,
                "due_check": False,
                "closed": False,
                "risk": None,
                "source": "private-source",
                "quote": "private-quote",
            }
            if self.path == "/v1/mail-host/projects":
                value = [
                    {
                        "code": "DEMO-01",
                        "name": "试点",
                        "can_review": True,
                        "readers": ["private-user"],
                    }
                ]
            elif self.path == "/v1/mail-host/projects/DEMO-01/report?period=week":
                value = {
                    "text": "试点周报",
                    "period": "week",
                    "date": "2026-12-14",
                    "coverage": {"last_sync": None, "incomplete": True},
                    "items": [item],
                    "changes": [item],
                    "pending": ["private-event"],
                }
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"data": value}).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Host) as server:
        monkeypatch.setenv(
            "MAILHUB_HOST_BASE_URL", f"http://127.0.0.1:{server.server_port}"
        )
        monkeypatch.setenv("MAILHUB_HOST_SERVICE_TOKEN", token)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield calls
        finally:
            server.shutdown()
            thread.join()


def test_projects_require_governed_identity_and_host_authorization(
    host: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    forged = dict(invocation(), tenant_id="b4-tenant", subject_id="reader")
    del forged["metadata"]
    with pytest.raises(handlers.MailHubHandlerError, match="host_identity_missing"):
        asyncio.run(handlers.project_list(forged))
    cross_tenant = invocation()
    cross_tenant["metadata"]["tenant_id"] = "other"
    with pytest.raises(handlers.MailHubHandlerError, match="project_tenant_denied"):
        asyncio.run(handlers.project_list(cross_tenant))
    for args in (
        {"code": "../DEMO"},
        {"code": "DEMO-01", "actor_user_id": "admin"},
        {"code": "DEMO-01", "period": "week&include=raw"},
    ):
        with pytest.raises(
            handlers.MailHubHandlerError, match="project_arguments_invalid"
        ):
            asyncio.run(handlers.project_report(invocation(**args)))
    with pytest.raises(
        handlers.MailHubHandlerError, match="trace_or_idempotency_missing"
    ):
        asyncio.run(handlers.project_list(dict(invocation(), idempotency_key="")))
    assert not host
    with pytest.raises(handlers.MailHubHandlerError, match="project_access_denied"):
        asyncio.run(handlers.project_report(invocation(code="DENIED")))
    unauthorized = invocation()
    unauthorized["metadata"]["actor_user_id"] = "outsider"
    with pytest.raises(handlers.MailHubHandlerError, match="project_access_denied"):
        asyncio.run(handlers.project_list(unauthorized))
    monkeypatch.delenv("MAILHUB_HOST_SERVICE_TOKEN")
    with pytest.raises(
        handlers.MailHubHandlerError, match="host_service_token_missing"
    ):
        asyncio.run(handlers.project_list(invocation()))
    assert len(host) == 2


def test_projects_disclose_confirmed_fields_only(host: list[Any]) -> None:
    listing = asyncio.run(handlers.project_list(invocation()))
    result = asyncio.run(
        handlers.project_report(invocation(code="DEMO-01", period="week"))
    )
    assert host[-1] == (
        "/v1/mail-host/projects/DEMO-01/report?period=week",
        "reader",
        "trace-1",
        "op-1",
    )
    assert "private-" not in json.dumps([listing, result])
    assert result["report"]["coverage"]["incomplete"] is True
    assert result["report"]["items"][0]["owner"] == "陈工"


@pytest.mark.skipif(not shutil.which("agentctl"), reason="Agentctl CLI unavailable")
def test_agentctl_projects_offline_smoke(tmp_path: Path, host: list[Any]) -> None:
    manifest = Path(__file__).resolve().parents[1] / "agentctl.capabilities.yaml"
    config = tmp_path / "runtime.config.yaml"
    config.write_text(
        json.dumps(
            {
                "lite_mode": "assist",
                "product_integration": {
                    "store": {
                        "kind": "sqlite",
                        "path": str(tmp_path / "integration.sqlite"),
                    },
                    "capability_manifests": [str(manifest)],
                    "assurance_profile": "governed_execution",
                },
                "runtime_protocol": {
                    "assurance_profile": "governed_execution",
                    "config_provenance": {
                        "source": "file",
                        "ref": "config://runtime.config.yaml",
                        "loader": "agentctl.config.load_runtime_config",
                    },
                    "data_egress_declarations": [
                        {
                            "destination": "*",
                            "channel": "model",
                            "decision": "deny",
                            "purpose": "offline regression",
                            "data_categories": ["context", "prompt"],
                            "max_sensitivity": "D4",
                            "tenant_boundary": "same_tenant",
                            "region": "local",
                            "retention": "none",
                            "training_use": False,
                            "owner": "mailhub",
                            "review_version": "1",
                        }
                    ],
                },
                "frontdesk": {
                    "profile": {
                        "name": "coordinator_v2",
                        "core_state_mode": "standalone",
                    },
                    "features": {
                        "coordinator_v2": True,
                        "progressive_capability_context": True,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    env = {
        key: os.environ[key]
        for key in (
            "PATH",
            "SYSTEMROOT",
            "TEMP",
            "TMP",
            "MAILHUB_HOST_BASE_URL",
            "MAILHUB_HOST_SERVICE_TOKEN",
        )
        if key in os.environ
    }
    env.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", NO_PROXY="127.0.0.1")

    def cli(action: str, *args: str) -> dict[str, Any]:
        result = subprocess.run(
            [
                "agentctl",
                "integration",
                action,
                "--manifest",
                str(manifest),
                "--config",
                str(config),
                "--tenant",
                "b4-tenant",
                "--json",
                *args,
            ],
            env=env,
            cwd=tmp_path,
            capture_output=True,
            encoding="utf-8",
            timeout=45,
        )
        report = json.loads(result.stdout)
        assert result.returncode == 0, (
            report.get("errors")
            or [item for item in report.get("checks", []) if item["status"] == "fail"]
            or report.get("stages", {}).get("invoke")
        )
        return report

    assert cli("validate")["ok"]
    assert cli("apply")["summary"]["created"] == 5
    assert cli("apply")["summary"]["unchanged"] == 5
    doctor = cli("doctor")
    assert doctor["summary"]["fail"] == 0
    capabilities = doctor["frontdesk_integration"]["local_configuration"][
        "capabilities"
    ]
    assert all(
        item["required_scopes"] == ["mailhub.projects.read"] for item in capabilities
    )
    print(
        "doctor",
        doctor["summary"],
        [i["id"] for i in doctor["checks"] if i["status"] == "warn"],
    )
    for capability, query in (
        ("list", "查看授权项目列表"),
        ("report", "查看项目进展报告"),
    ):
        result = cli("smoke", "--query", query)
        assert result["selected_capability_id"] == "mailhub.projects." + capability
        assert result["stages"]["invoke"]["status"] == "pass"
        assert result["stages"]["evidence"]["status"] == "pass"
        assert "private-" not in json.dumps(result)
    assert len(host) == 2
    assert all(
        actor == "agentctl-integration-smoke" and trace and key
        for _, actor, trace, key in host
    )
