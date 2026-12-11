"""The time a BEAM turn is stored at, and the time a question is asked at."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone


def stored_time(moment: datetime) -> datetime:
    """When a turn is written to the memory, and when a question is asked.

    past.dev's dataset.py puts a conversation's n-th turn n microseconds after its day, so the
    order is exact and a question can be asked between two turns. Lobu keeps occurred_at to the
    millisecond, which puts a whole day's turns on one instant: a bound at one turn then admits
    every later turn of that day. n milliseconds keeps the same order and the same day at a
    precision both memories store; beam_lobu.main checks both on every load.
    """
    return moment.replace(microsecond=0) + timedelta(milliseconds=moment.microsecond)


def stored_iso(moment: datetime | str) -> str:
    """stored_time as an ISO string with millisecond precision, ending in Z."""
    if isinstance(moment, str):
        moment = datetime.fromisoformat(moment.replace("Z", "+00:00"))
    return stored_time(moment).astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
