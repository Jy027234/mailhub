"""Resolve account endpoints without reusing another provider's global defaults."""

from __future__ import annotations

_CONSUMER_DOMAINS = {
    "163.com": "163.com",
    "126.com": "126.com",
    "yeah.net": "yeah.net",
    "gmail.com": "gmail.com",
    "googlemail.com": "gmail.com",
    "qq.com": "qq.com",
    "foxmail.com": "qq.com",
}


def _endpoint(
    protocol: str, account: str, configured_host: str, configured_port: int, default_port: int
) -> tuple[str, int]:
    domain = account.strip().rsplit("@", 1)[-1].casefold()
    provider = _CONSUMER_DOMAINS.get(domain)
    configured = configured_host.strip().casefold().rstrip(".")
    host = f"{protocol}.{provider}" if provider else configured
    port = configured_port if host == configured else default_port
    if not host or (not provider and host in _CONSUMER_HOSTS):
        raise ValueError(f"{protocol}_host_unconfigured")
    if (
        len(host) > 253
        or any(ord(char) < 33 or ord(char) == 127 for char in host)
        or not 1 <= port <= 65535
    ):
        raise ValueError(f"{protocol}_configuration_invalid")
    return host, port


_CONSUMER_HOSTS = {
    f"{protocol}.{domain}" for protocol in ("imap", "smtp") for domain in _CONSUMER_DOMAINS
}


def imap_endpoint(
    account: str, configured_host: str = "", configured_port: int = 993
) -> tuple[str, int]:
    return _endpoint("imap", account, configured_host, configured_port, 993)


def smtp_endpoint(
    account: str, configured_host: str = "", configured_port: int = 465
) -> tuple[str, int]:
    return _endpoint("smtp", account, configured_host, configured_port, 465)
