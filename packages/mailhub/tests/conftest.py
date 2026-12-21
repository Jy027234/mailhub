from datetime import UTC, datetime, timedelta
from itertools import count

import pytest


@pytest.fixture
def advancing_queue_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep enqueue, poll and retry in distinct ticks even on low-resolution clocks."""
    start = datetime.now(UTC)
    ticks = count()

    def now() -> datetime:
        return start + timedelta(microseconds=next(ticks))

    # These modules import utc_now directly. Each poll still takes one fixed
    # cutoff, so a failed publication remains ineligible until the next poll.
    for module in ("storage", "service", "autonomy"):
        monkeypatch.setattr(f"mailhub.{module}.utc_now", now)
