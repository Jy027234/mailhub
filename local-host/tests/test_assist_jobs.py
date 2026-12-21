"""Exercise a host-owned screening job without launching the mailbox worker."""

from unittest.mock import AsyncMock

import pytest

from local_host.resume_screening import ScreeningError
from local_host.screening_chat import ScreeningChat
from test_screening_chat import _install_model, _output
from test_workspace_assist import delegate, desk as desk, screening, settings  # noqa: F401

pytestmark = pytest.mark.asyncio


async def test_screening_checkpoint_survives_restart_and_cancel_without_duplicate(
    desk, monkeypatch
):
    chat, commands, _ = desk
    service = chat.service
    launched = []
    monkeypatch.setattr(service, "_launch", launched.append)
    monkeypatch.setattr(
        service, "check_gateway", AsyncMock(return_value={"status": "ready"})
    )
    commands.append(delegate("screening"))
    _install_model(
        monkeypatch,
        [
            _output(
                "start",
                {
                    "residence": "上海浦东新区",
                    "salary_min": 7000,
                    "salary_max": 9000,
                    "skill": "成本核算",
                    "folders": ["INBOX"],
                },
            )
        ],
    )
    key = "a" * 32
    message = "筛选浦东的成本核算会计，月薪7000到9000"
    reply = await chat.send(message, run_id=key)
    job = reply["job"]
    assert job and launched == [job["id"]]
    assert not reply["assist_job"]["terminal"]
    job.update(status="running")
    job["progress"].update(candidates=4, processed=1, stage="正在取消")
    service.store.save_job(job)
    resumed = ScreeningChat(service, personal=chat.personal)
    request = await resumed.send(message, run_id=key)
    assert request["assist_job"]["progress"] == 25
    assert (
        request["assist_job"]["cancel_requested"]
        and not request["assist_job"]["terminal"]
    )
    assert request["assist_job"]["status"] == "running"
    service.store.recover()
    restored = await resumed.send(message, run_id=key)
    assert restored["job"]["status"] == "interrupted"
    assert restored["assist_job"]["status"] == "unknown"
    service.cancel(job["id"])
    final = await resumed.send(message, run_id=key)
    assert final["assist_job"]["status"] == "cancelled"
    assert final["assist_job"]["terminal"]
    assert len(launched) == len(service.store.jobs()) == 1
    with pytest.raises(ScreeningError, match="screening_request_changed"):
        await resumed.send("筛选另一个岗位", run_id=key)
    assert not commands
