from typing import Any
from uuid import uuid4

import pytest

from sdk.python.mailhub_client import MailHubClient


@pytest.mark.asyncio
async def test_python_sdk_search_account_and_typed_candidate_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str]] = []

    async def fake_request(
        self: MailHubClient, method: str, path: str, **kwargs: object
    ) -> dict[str, Any]:
        del self, kwargs
        calls.append((method, path))
        return {"data": []}

    monkeypatch.setattr(MailHubClient, "request", fake_request)
    client = MailHubClient("https://mail.example.test", "tenant", "owner")
    connection_id = uuid4()
    await client.search_messages(" RFQ ", limit=1, connection_id=connection_id)
    await client.list_typed_candidates("project", status="proposed", limit=2)

    assert calls == [
        (
            "GET",
            f"/v1/mail/search?q=RFQ&limit=1&mode=metadata&connection_id={connection_id}",
        ),
        ("GET", "/v1/mail/candidates/project?limit=2&status=proposed"),
    ]
