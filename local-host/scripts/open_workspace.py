"""Create a short-lived local workspace shortcut without exposing shared secrets."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

import httpx

LOCAL = Path(__file__).resolve().parents[1]
ROOT = LOCAL.parent
sys.path[:0] = [str(LOCAL), str(ROOT / "packages/mailhub/src")]

from local_host.config import HostSettings  # noqa: E402
from local_host.resume_screening import cache_key  # noqa: E402
from local_host.screening_routes import sign_token  # noqa: E402
from local_host.screening_store import ScreeningStore, cache_identity  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--credential-file", type=Path)
    parser.add_argument("--coverage-evidence", type=Path)
    parser.add_argument("--port", type=int, default=8090)
    args = parser.parse_args()
    if args.credential_file:
        args.credential_file = args.credential_file.resolve()
    if args.coverage_evidence:
        args.coverage_evidence = args.coverage_evidence.resolve()
    for line in (LOCAL / ".env").read_text(encoding="utf-8-sig").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            name, value = line.split("=", 1)
            os.environ.setdefault(name.strip(), value.strip().strip('"').strip("'"))
    os.chdir(LOCAL)
    settings = HostSettings.from_env()
    origin = f"http://127.0.0.1:{args.port}"
    with httpx.Client(
        base_url=origin, timeout=60, trust_env=False, headers={"Origin": origin}
    ) as client:
        token = sign_token(settings.service_token, "launch", int(time.time()) + 60)
        client.post("/api/workspace/session", json={"token": token}).raise_for_status()
        status = client.get("/api/workspace/status").json()
        if args.credential_file:
            rows = [
                s.strip()
                for s in args.credential_file.read_text(
                    encoding="utf-8-sig"
                ).splitlines()
                if s.strip()
            ]
            if len(rows) < 2:
                raise SystemExit("credential_file_format_invalid")
            match = re.search(r"[\w.+-]+@[\w.-]+", rows[0])
            if not match:
                raise SystemExit("credential_file_format_invalid")
            email = match.group()
            password = re.sub(r"^[\u4e00-\u9fff]{1,10}[：:]\s*", "", rows[1])
            if not status["account"]["connected"]:
                response = client.post(
                    "/api/workspace/connect",
                    json={"email_address": email, "authorization_code": password},
                )
                if response.status_code != 200:
                    raise SystemExit(
                        "mailbox_connect_failed:"
                        + response.json().get("code", "unknown")
                    )
            elif status["account"]["email_address"] != email:
                raise SystemExit("existing_workspace_account_differs")
        if args.coverage_evidence:
            store = ScreeningStore(settings.database_path, settings.encryption_secret)
            account = store.config("account")
            if account:
                evidence = json.loads(
                    args.coverage_evidence.read_text(encoding="utf-8-sig")
                )
                items = (
                    evidence
                    if isinstance(evidence, list)
                    else evidence.get("folders", [evidence])
                )
                for item in items:
                    folder = item.get("folder")
                    total = item.get("reported_total")
                    if isinstance(folder, str) and isinstance(total, int):
                        folder = next(
                            (
                                f["folder_ref"]
                                for f in account["folders"]
                                if folder in {f["name"], f["folder_ref"]}
                            ),
                            folder,
                        )
                        key = "coverage:" + cache_key(cache_identity(account), folder)
                        previous = store.config(key) or {}
                        store.set_config(
                            key,
                            {
                                "reported_total": max(
                                    total, previous.get("reported_total", 0)
                                ),
                                "observed_at": item.get("observed_at"),
                            },
                        )
        health = client.post("/api/workspace/gateway/check").json()
        print(json.dumps({"gateway": health}, ensure_ascii=False))
    launch = sign_token(settings.service_token, "launch", int(time.time()) + 600)
    url = origin + "/workspace/#login=" + launch
    shortcut = LOCAL / "data" / "MailHub.url"
    shortcut.parent.mkdir(parents=True, exist_ok=True)
    shortcut.write_text("[InternetShortcut]\nURL=" + url + "\n", encoding="utf-8")
    print("Workspace shortcut: " + str(shortcut))


if __name__ == "__main__":
    main()
