"""Public destinations for the hosted workspace and its background jobs.

Install only in a dedicated hosted process using the standard asyncio resolver.
Native transports also require the deployment's outbound firewall.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import socket
import sys

import httpx
from fastapi import HTTPException

_CORE = "core.mailhub.internal"
_PREFIX = "/api/workspace/"
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_IDENTITY = {
    "subject_id",
    "tenant_id",
    "user_id",
    "subject_user_id",
    "subject_tenant_id",
}
_installed = False


def _public(value: str) -> bool:
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        return (
            ip.scope_id is None
            and ip.ipv4_mapped is None
            and ip.sixtofour is None
            and ip.teredo is None
            and not ip.is_site_local
        )
    # Azure's platform virtual address is routed locally even on public subnets.
    return value != "168.63.129.16"


def install_network_policy() -> None:
    """Recheck every resolution, including after saving a mailbox or model.

    AnyIO can skip DNS for numeric targets. The connect hook also checks the
    final address, allowing only the operator's Core/ParseCore service on 443.
    """
    global _installed
    if _installed:
        return
    # These desktop settings would otherwise apply to every hosted identity.
    for key in list(os.environ):
        if key.upper() in {
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "MAILHUB_KNOWLEDGE_DIR",
            "MAILHUB_WECOM_TOKEN",
            "MAILHUB_DINGTALK_TOKEN",
            "MAILHUB_DINGTALK_SECRET",
            "MAILHUB_PARSECORE_PYTHON",
        }:
            os.environ.pop(key)

    resolve = socket.getaddrinfo
    core_addresses = frozenset()

    def public_addresses(host, port, family=0, type=0, proto=0, flags=0):
        nonlocal core_addresses
        rows = resolve(host, port, family, type, proto, flags)
        if flags & socket.AI_PASSIVE:
            return rows
        if host in (_CORE, _CORE.encode()) and port == 443:
            core_addresses = frozenset(row[4][0] for row in rows)
        elif not rows or any(not _public(row[4][0]) for row in rows):
            raise socket.gaierror(socket.EAI_NONAME, "destination unavailable")
        return rows

    def check_connection(event, args):
        if event != "socket.connect":
            return
        sock, address = args
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            host, port = address[:2]
            if not _public(host) and not (port == 443 and host in core_addresses):
                raise PermissionError("destination unavailable")

    socket.getaddrinfo = public_addresses
    sys.addaudithook(check_connection)
    _installed = True


async def _destination(host: str, port: int, code: str) -> None:
    if not isinstance(host, str) or type(port) is not int or not 1 <= port <= 65535:
        raise HTTPException(422, code)
    host = host.lower().rstrip(".")
    labels = host.split(".")
    if (
        len(host) > 253
        or len(labels) < 2
        or labels[-1] in {"localhost", "local", "internal", "lan", "home", "arpa"}
        or not labels[-1][0:1].isalpha()
        or not all(_LABEL.fullmatch(label) for label in labels)
    ):
        raise HTTPException(422, code)
    try:
        rows = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM),
            timeout=5,
        )
    except (OSError, UnicodeError):
        raise HTTPException(422, code) from None
    if not rows or any(not _public(row[4][0]) for row in rows):
        raise HTTPException(422, code)


async def validate_request(path: str, method: str, body: bytes, *, integrations=None) -> None:
    """Check the same decoded path and JSON bytes passed to the internal ASGI app."""
    if (
        not path.startswith(_PREFIX)
        or any(part in {"", ".", "..", "session"} for part in path[len(_PREFIX) :].split("/"))
        or re.search(r"[%\\?#\x00-\x20\x7f]", path)
    ):
        raise HTTPException(404, "not_found")
    if not body:
        return  # Required fields are validated by the original route models.
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        raise HTTPException(422, "request_invalid") from None
    if not isinstance(data, dict):
        raise HTTPException(422, "request_invalid")
    if _IDENTITY.intersection(data):
        raise HTTPException(403, "invalid_principal")
    if method != "POST":
        return
    route = path[len(_PREFIX) :]
    if route in {"connect", "connect/check", "projects/connect"}:
        for protocol, default in (("imap", 993), ("smtp", 465)):
            host = data.get(protocol + "_host", "")
            if host != "":
                await _destination(
                    host,
                    data.get(protocol + "_port", default),
                    protocol + "_host_unconfigured",
                )
    elif route in {"gateway", "gateway/profiles"}:
        code = "model_gateway_url_invalid"
        url = data.get("base_url")
        if not isinstance(url, str) or re.search(r"[\\?#\x00-\x20\x7f]", url):
            raise HTTPException(422, code)
        try:
            target = httpx.URL(url)
        except (ValueError, httpx.InvalidURL):
            raise HTTPException(422, code) from None
        if (
            target.scheme != "https"
            or not target.host
            or target.userinfo
            or "@" in url.partition("//")[2].partition("/")[0]
        ):
            raise HTTPException(422, code)
        await _destination(
            target.raw_host.decode("ascii"),
            443 if target.port is None else target.port,
            code,
        )
    elif route == "assistant":
        # A shared desktop bot would receive notifications from unrelated users.
        if (
            data.get("action") == "channel"
            and data.get("id")
            and not (
                data["id"] in ("wecom", "dingtalk")
                and (integrations or {}).get("MAILHUB_" + data["id"].upper() + "_TOKEN")
            )
        ):
            raise HTTPException(403, "reference_unavailable")
        if data.get("action") in ("gather", "subscribe") and os.getenv("MAILHUB_KNOWLEDGE_DIR"):
            raise HTTPException(403, "reference_unavailable")
