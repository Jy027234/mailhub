"""Pre-launch checks inside the exact image and secret mounts used for the pilot."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

import httpx
from fastapi import FastAPI
from mailhub_online import _core_url, _pilot_tenants, create_app
from pilot_gateway import _read_config
from sqlalchemy.engine import make_url


def check_config(*, full: bool) -> str:
    origin = _core_url(os.environ["MAILHUB_PUBLIC_ORIGIN"])
    core = _core_url(os.environ["MAILHUB_CORE_URL"])
    if origin.lower() == core.lower():
        raise ValueError("origin_collision")
    tenants = _pilot_tenants(os.environ["MAILHUB_PILOT_TENANTS"])
    model_path = os.environ.get("MAILHUB_AGENTCTL_CONFIG")
    sync_path = os.environ.get("MAILHUB_SYNC_CONFIG")
    if full and not (model_path and sync_path):
        raise ValueError("missing_full_config")
    if model_path:
        gateway_url, mapping = _read_config(model_path)
        if not set(mapping) <= tenants or (full and set(mapping) != tenants):
            raise ValueError("model_tenants")
        if gateway_url.lower() in (origin.lower(), core.lower()):
            raise ValueError("origin_collision")
    if sync_path:
        import json

        reader = make_url(os.environ["MAILHUB_DATABASE_URL"])
        writer = make_url(json.loads(Path(sync_path).read_text("utf-8-sig"))["database_url"])
        if writer.username != "mailhub_sync" or reader.username == writer.username:
            raise ValueError("database_role")
        if any(
            not url.database or url.drivername != "postgresql+asyncpg" for url in (reader, writer)
        ):
            raise ValueError("database_url")
        if (reader.host, reader.port or 5432, reader.database) != (
            writer.host,
            writer.port or 5432,
            writer.database,
        ):
            raise ValueError("database_target")
    return origin


async def check_app(app: FastAPI, origin: str) -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin) as client:
        for path in (
            "/readyz",
            "/workspace/",
            "/static/delivery.js",
            "/static/app.js",
            "/static/app.css",
        ):
            result = await client.get(path)
            if result.status_code != 200 or not result.content:
                raise RuntimeError("not_ready")
        for path in ("/v1/account", "/v1/mail/messages", "/v1/mail/outbox"):
            denied = await client.get(path)
            if denied.status_code != 401 or denied.headers.get("cache-control") != "no-store":
                raise RuntimeError("access_boundary")
        denied = await client.post(
            "/v1/auth/login", json={"identifier": "check", "password": "check"}
        )
        if denied.status_code != 403:
            raise RuntimeError("origin_boundary")


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--full", action="store_true", help="Require sync and AI for every invited tenant"
    )
    parser.add_argument("--config-only", action="store_true", help="No network calls")
    options = parser.parse_args()
    stage = "试点组织、服务地址、数据库角色与配置文件"
    try:
        origin = check_config(full=options.full)
        stage = "应用配置、授权范围与运行依赖"
        app = create_app()
        if options.config_only:
            print("配置读取通过，未连接外部服务。")
            return 0
        stage = "数据库迁移、运行角色与行级隔离"
        async with asyncio.timeout(45), app.router.lifespan_context(app):
            stage = "Core 就绪、静态资源、匿名访问及请求来源校验"
            await check_app(app, origin)
    except Exception:
        # Secrets, connection strings and service responses never enter the report.
        print(f"预检失败，请检查{stage}。", file=sys.stderr)
        return 1
    print("基础预检通过。邀请、模型、收发信与 OCR 仍需在目标环境单独验收。")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
