"""Use synthetic DNS results only. No mailbox, bot or model credentials needed."""

import asyncio
import json
import os
import socket
import sys

import httpx
import pytest
from fastapi import HTTPException

import egress


def check(route, **data):
    asyncio.run(
        egress.validate_request("/api/workspace/" + route, "POST", json.dumps(data).encode())
    )


@pytest.fixture
def addresses(monkeypatch):
    ips = ["8.8.8.8", "2606:4700:4700::1111"]

    def resolve(host, port, *args, **kwargs):
        return [
            (
                socket.AF_INET6 if ":" in ip else socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                (ip, port),
            )
            for ip in ips
        ]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    return ips


def test_public_destinations_and_existing_actions(addresses, monkeypatch):
    monkeypatch.delenv("MAILHUB_KNOWLEDGE_DIR", raising=False)
    check("connect", email_address="user@qq.com")
    check(
        "connect/check",
        imap_host="imap.example.org",
        imap_port=1993,
        smtp_host="smtp.example.org",
        smtp_port=1465,
    )
    check("projects/connect", imap_host="mail.example.org")
    check("gateway", base_url="https://model.example.org/v1")
    check("gateway/profiles", base_url="https://model.example.org:8443/api")
    check("assistant", action="gather", text="manual notes")
    check("assistant", action="subscribe")
    check("assistant", action="channel", id="")
    check("projects/configure", owner="local label", reviewers=["reviewer"])
    check("chat", message="http://localhost is text")


@pytest.mark.parametrize(
    "url",
    [
        "http://model.example.org",
        "https:",
        "file:///etc/passwd",
        "https://core.mailhub.internal",
        "https://localhost",
        "https://127.0.0.1",
        "https://[::1]",
        "https://127.1",
        "https://0x7f000001",
        "https://user:password@example.org",
        "https://@example.org",
        "https://example.org:0",
        "https://example.org:65536",
        "https://example.org\\@localhost",
        "https://example.org/?secret=1",
        "https://example.org/#fragment",
        "https://example.org\n",
    ],
)
def test_invalid_gateway(addresses, url):
    with pytest.raises(HTTPException, match="model_gateway_url_invalid"):
        check("gateway/profiles", base_url=url)


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1",
        "10.0.0.3",
        "172.16.0.2",
        "192.168.1.100",
        "100.64.0.1",
        "169.254.169.254",
        "168.63.129.16",
        "224.0.0.1",
        "::1",
        "fc00::1",
        "fe80::1",
        "ff02::1",
        "::ffff:127.0.0.1",
        "64:ff9b::a00:1",
    ],
)
def test_mixed_answers_fail_closed(addresses, ip):
    addresses.append(ip)
    for route, data in [
        ("connect", {"smtp_host": "smtp.example.org"}),
        ("connect/check", {"imap_host": "imap.example.org"}),
        ("projects/connect", {"imap_host": "imap.example.org"}),
        ("gateway", {"base_url": "https://model.example.org"}),
    ]:
        with pytest.raises(HTTPException) as error:
            check(route, **data)
        assert error.value.status_code == 422


def test_private_workspace_boundaries(monkeypatch):
    for path in ["session", "../v1", "gateway%2fprofiles", "gateway//profiles"]:
        with pytest.raises(HTTPException, match="not_found"):
            check(path)
    with pytest.raises(HTTPException, match="invalid_principal"):
        check("assistant", user_id="other")
    with pytest.raises(HTTPException, match="reference_unavailable"):
        check("assistant", action="channel", id="wecom")
    monkeypatch.setenv("MAILHUB_KNOWLEDGE_DIR", "desktop-only")
    for action in ("gather", "subscribe"):
        with pytest.raises(HTTPException, match="reference_unavailable"):
            check("assistant", action=action)


@pytest.fixture
def policy(monkeypatch, addresses):
    # Capture the hook: installing a permanent audit hook inside pytest would
    # affect unrelated tests and their loopback clients.
    callbacks = []
    monkeypatch.setattr(sys, "addaudithook", callbacks.append)
    monkeypatch.setattr(egress, "_installed", False)
    for key in (
        "MAILHUB_KNOWLEDGE_DIR",
        "MAILHUB_WECOM_TOKEN",
        "MAILHUB_DINGTALK_TOKEN",
        "MAILHUB_DINGTALK_SECRET",
        "MAILHUB_PARSECORE_PYTHON",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
    ):
        monkeypatch.setenv(key, "desktop-only")
    egress.install_network_policy()
    egress.install_network_policy()
    assert len(callbacks) == 1
    assert "MAILHUB_KNOWLEDGE_DIR" not in os.environ
    assert "MAILHUB_WECOM_TOKEN" not in os.environ
    assert "HTTPS_PROXY" not in os.environ
    return callbacks[0]


def test_rebinding_after_save_is_blocked_for_mail_and_model(policy, addresses, monkeypatch):
    check("connect", imap_host="mail.example.org", smtp_host="mail.example.org")
    check("gateway", base_url="https://model.example.org/v1")
    addresses[:] = ["10.1.2.3"]

    def never_connect(*args, **kwargs):
        pytest.fail("unsafe DNS result reached socket.connect")

    async def model_request():
        # Windows creates a loopback socket pair when starting the event loop.
        monkeypatch.setattr(socket.socket, "connect", never_connect)
        for port in (465, 587, 993):
            with pytest.raises(socket.gaierror):
                socket.create_connection(("mail.example.org", port))
        async with httpx.AsyncClient(trust_env=False) as client:
            await client.get("https://model.example.org/v1")

    with pytest.raises(httpx.ConnectError):
        asyncio.run(model_request())


def test_connection_hook_rejects_literals_except_resolved_core_on_https(policy, addresses):
    addresses[:] = ["10.1.2.3"]
    with socket.socket() as sock:

        def connect(ip, port):
            policy("socket.connect", (sock, (ip, port)))

        with pytest.raises(PermissionError):
            connect("10.1.2.3", 443)
        socket.getaddrinfo(b"core.mailhub.internal", 443)
        connect("10.1.2.3", 443)
        connect("8.8.8.8", 993)
        with pytest.raises(PermissionError):
            connect("10.1.2.3", 993)
        with pytest.raises(PermissionError):
            connect("127.0.0.1", 443)
    for host, port in [
        ("10.1.2.3", 443),
        ("core.mailhub.internal", 993),
        ("other.example.org", 443),
    ]:
        with pytest.raises(socket.gaierror):
            socket.getaddrinfo(host, port)
