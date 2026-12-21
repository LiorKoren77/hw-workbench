"""A daily cap on agent chat requests, to protect the model budget of a public demo.

AGENT_DAILY_LIMIT is the number of agent requests allowed per UTC day; unset, empty or 0 means no
limit (the default for local development). The count lives in memory, so it also resets when the
server restarts (each deploy is a restart).
"""

import os
from collections.abc import Callable
from datetime import UTC, date, datetime

LIMIT_ENV = "AGENT_DAILY_LIMIT"


def daily_limit() -> int:
    """The configured limit, or 0 for no limit (an invalid or negative value counts as no limit)."""
    try:
        value = int(os.getenv(LIMIT_ENV, "") or 0)
    except ValueError:
        return 0
    return max(value, 0)


def _utc_today() -> date:
    return datetime.now(UTC).date()


class DailyCap:
    """Counts agent requests per UTC day and refuses them once the day's limit is reached."""

    def __init__(self, today: Callable[[], date] = _utc_today) -> None:
        self._today = today
        self._day = today()
        self._count = 0

    def _roll_over(self) -> None:
        day = self._today()
        if day != self._day:
            self._day = day
            self._count = 0

    def try_acquire(self) -> bool:
        """Count one request; False (and nothing counted) when today's limit is already used up."""
        limit = daily_limit()
        self._roll_over()
        if limit and self._count >= limit:
            return False
        self._count += 1
        return True

    def used_today(self) -> int:
        self._roll_over()
        return self._count


def limit_reached_message() -> str:
    return (
        f"This demo's daily limit of {daily_limit()} agent requests has been reached. "
        "It resets at 00:00 UTC. The Tools pane (lint, simulation) still works without the agent."
    )


daily_cap = DailyCap()
