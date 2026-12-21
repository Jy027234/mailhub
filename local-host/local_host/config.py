"""Environment-backed settings for the local MailHub host."""

from __future__ import annotations

import os
import re
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

from local_host.outbound import folder_list

# The standalone host inherits its operator's settings. A hosted request or
# background task must use only its own workspace's explicitly bound values.
integration_settings: ContextVar[dict[str, str] | None] = ContextVar(
    "mailhub_integrations", default=None
)


def integration(name: str) -> str:
    scoped = integration_settings.get()
    return os.getenv(name, "") if scoped is None else scoped.get(name, "")


_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
_PUBLIC_EXAMPLES = {
    "replace-with-secrets.token_urlsafe(32)",
    "replace-with-another-32+char-secret",
    "replace-with-a-third-32+char-secret",
}


class ModelDelegate(Protocol):
    """The hosted backend owns the credentials and the authenticated caller."""

    async def prepare(
        self, body: dict[str, Any]
    ) -> tuple[str, dict[str, str], dict[str, Any]]: ...

    def response(self, payload: dict[str, Any]) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class HostSettings:
    service_token: str
    encryption_secret: str
    database_path: Path
    mailhub_api_url: str
    gmail_enabled: bool
    gmail_client_id: str
    gmail_client_secret: str
    gmail_redirect_uri: str
    gmail_scopes: tuple[str, ...]
    ai_gateway_url: str | None
    ai_gateway_model: str
    ai_gateway_api_key: str
    # Production secret backend.  When configured, the host persists only a
    # Vault pointer and the application password itself lives in Vault, so a
    # database dump, backup or replica never carries a usable credential.
    # Mailbox access for OUTCOME_UNKNOWN reconciliation.  MailHub asks the
    # host whether a sent message is in the mailbox, and the host is the side
    # that owns IMAP credentials, so the server address lives here.  Leaving it
    # empty makes the observation indeterminate rather than "absent".
    imap_host: str = ""
    imap_port: int = 993
    outbound_folders: tuple[str, ...] = ()
    vault_addr: str = ""
    vault_token: str = ""
    vault_mount: str = "secret"
    vault_prefix: str = "mailhub"
    # Separation of duties.  Off by default because this reference host has one
    # principal, so demanding a second approver would make every local flow
    # unusable; a product that promises four-eyes turns it on and inherits the
    # enforcement in LocalStores.verify_approval.
    require_four_eyes: bool = False
    # Outbound SMTP used by the local compose and forward workspace.  An empty
    # host lets the outbox use the small provider map for common NetEase domains.
    smtp_host: str = ""
    smtp_port: int = 465
    model_delegate: ModelDelegate | None = field(default=None, repr=False)
    ops_token: str = field(default="", repr=False)
    ops_verify_key: str = field(default="", repr=False)

    @property
    def ai_gateway_enabled(self) -> bool:
        return bool(
            self.ai_gateway_url
            and self.ai_gateway_model
            and (self.model_delegate is not None or self.ai_gateway_api_key)
        )

    @property
    def vault_enabled(self) -> bool:
        return bool(self.vault_addr and self.vault_token)

    @classmethod
    def from_env(cls) -> HostSettings:
        settings = cls(
            service_token=os.getenv("MAILHUB_HOST_SERVICE_TOKEN", ""),
            ops_token=os.getenv("MAILHUB_OPS_TOKEN", ""),
            ops_verify_key=os.getenv("MAILHUB_OPS_VERIFY_KEY", ""),
            encryption_secret=os.getenv("HOST_ENCRYPTION_SECRET", ""),
            database_path=Path(os.getenv("HOST_DATABASE_PATH", "./data/local_host.db")),
            mailhub_api_url=os.getenv("HOST_MAILHUB_API_URL", "http://127.0.0.1:8000"),
            gmail_enabled=_env_bool("HOST_GMAIL_ENABLED", default=False),
            gmail_client_id=os.getenv("HOST_GMAIL_CLIENT_ID", ""),
            gmail_client_secret=os.getenv("HOST_GMAIL_CLIENT_SECRET", ""),
            gmail_redirect_uri=os.getenv(
                "HOST_GMAIL_REDIRECT_URI", "http://127.0.0.1:8090/oauth/gmail/callback"
            ),
            gmail_scopes=_env_tuple(
                "HOST_GMAIL_SCOPES", "https://www.googleapis.com/auth/gmail.readonly"
            ),
            ai_gateway_url=os.getenv("HOST_AI_GATEWAY_URL") or None,
            ai_gateway_model=os.getenv("HOST_AI_GATEWAY_MODEL", ""),
            ai_gateway_api_key=os.getenv("HOST_AI_GATEWAY_API_KEY", ""),
            imap_host=os.getenv("MAILHUB_IMAP_HOST", ""),
            imap_port=int(os.getenv("MAILHUB_IMAP_PORT", "993")),
            outbound_folders=folder_list(
                os.getenv("HOST_OUTBOUND_FOLDERS", ""), default=()
            ),
            vault_addr=os.getenv("HOST_VAULT_ADDR", "").rstrip("/"),
            vault_token=os.getenv("HOST_VAULT_TOKEN", ""),
            vault_mount=os.getenv("HOST_VAULT_MOUNT", "secret"),
            vault_prefix=os.getenv("HOST_VAULT_PREFIX", "mailhub"),
            require_four_eyes=_env_bool("HOST_REQUIRE_FOUR_EYES", default=False),
            smtp_host=os.getenv("MAILHUB_SMTP_HOST", "").strip(),
            smtp_port=int(os.getenv("MAILHUB_SMTP_PORT", "465")),
        )
        settings.validate()
        return settings

    def validate_ops(self) -> None:
        # This optional integration cannot disable the independent mail host.
        if (
            self.ops_token.strip().strip("\"'").strip() in _PUBLIC_EXAMPLES
            or len(self.ops_token) < 32
            or not self.ops_token.isascii()
            or any(not c.isprintable() or c.isspace() for c in self.ops_token)
            or self.ops_token in {self.service_token, self.encryption_secret}
        ):
            raise ValueError("MAILHUB_OPS_TOKEN requires a separate private token")
        if not re.fullmatch(
            "[0-9a-f]{64}", self.ops_verify_key
        ) or self.ops_verify_key in {
            self.ops_token,
            self.service_token,
            self.encryption_secret,
        }:
            raise ValueError(
                "MAILHUB_OPS_VERIFY_KEY requires a separate Ed25519 public key"
            )

    def validate(self) -> None:
        for name, value in (
            ("MAILHUB_HOST_SERVICE_TOKEN", self.service_token),
            ("HOST_ENCRYPTION_SECRET", self.encryption_secret),
        ):
            if value.strip().strip("\"'").strip() in _PUBLIC_EXAMPLES:
                raise ValueError(
                    f"{name} uses a public example. Restore the original private "
                    "configuration for existing data or generate private secrets for first use."
                )
        if not 1 <= self.smtp_port <= 65535:
            raise ValueError("MAILHUB_SMTP_PORT invalid")
        if len(self.smtp_host) > 253 or any(
            ord(char) < 33 or ord(char) == 127 for char in self.smtp_host
        ):
            raise ValueError("MAILHUB_SMTP_HOST invalid")
        if len(self.service_token) < 32 or any(
            ord(char) < 33 or ord(char) == 127 for char in self.service_token
        ):
            raise ValueError(
                "MAILHUB_HOST_SERVICE_TOKEN must be at least 32 printable characters"
            )
        if len(self.encryption_secret) < 32:
            raise ValueError("HOST_ENCRYPTION_SECRET must be at least 32 characters")
        parsed = urlsplit(self.mailhub_api_url)
        local_http = (
            parsed.scheme == "http"
            and (parsed.hostname or "").casefold() in _LOCAL_HOSTS
        )
        if not parsed.hostname or (parsed.scheme != "https" and not local_http):
            raise ValueError("HOST_MAILHUB_API_URL must be an https or loopback URL")
        if self.gmail_enabled and (
            not self.gmail_client_id or not self.gmail_client_secret
        ):
            raise ValueError(
                "HOST_GMAIL_ENABLED requires HOST_GMAIL_CLIENT_ID and HOST_GMAIL_CLIENT_SECRET"
            )
        if self.model_delegate is not None and (
            self.ai_gateway_api_key or not self.ai_gateway_url
        ):
            raise ValueError("delegated gateway requires a URL and no static key")
        if self.ai_gateway_url:
            parsed_ai = urlsplit(self.ai_gateway_url)
            ai_local_http = (
                parsed_ai.scheme == "http"
                and (parsed_ai.hostname or "").casefold() in _LOCAL_HOSTS
            )
            if not parsed_ai.hostname or (
                parsed_ai.scheme != "https" and not ai_local_http
            ):
                raise ValueError("HOST_AI_GATEWAY_URL must be an https or loopback URL")
            if (
                parsed_ai.username
                or parsed_ai.password
                or parsed_ai.query
                or parsed_ai.fragment
            ):
                raise ValueError(
                    "HOST_AI_GATEWAY_URL must not carry credentials, query or fragment"
                )
            if not self.ai_gateway_model or len(self.ai_gateway_model) > 200:
                raise ValueError("HOST_AI_GATEWAY_MODEL invalid")
            if self.model_delegate is None and not self.ai_gateway_api_key:
                raise ValueError("HOST_AI_GATEWAY_API_KEY required with gateway URL")
        if self.vault_addr:
            parsed_vault = urlsplit(self.vault_addr)
            vault_local_http = (
                parsed_vault.scheme == "http"
                and (parsed_vault.hostname or "").casefold() in _LOCAL_HOSTS
            )
            if not parsed_vault.hostname or (
                parsed_vault.scheme != "https" and not vault_local_http
            ):
                raise ValueError("HOST_VAULT_ADDR must be an https or loopback URL")
            if parsed_vault.query or parsed_vault.fragment:
                raise ValueError("HOST_VAULT_ADDR must not carry query or fragment")
            if not self.vault_token:
                raise ValueError("HOST_VAULT_TOKEN required with HOST_VAULT_ADDR")


def _env_bool(name: str, *, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    normalized = value.strip().casefold()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name}_invalid_boolean")


def _env_tuple(name: str, default: str) -> tuple[str, ...]:
    value = os.getenv(name, default)
    return tuple(
        dict.fromkeys(item for item in value.replace(",", " ").split() if item)
    )
