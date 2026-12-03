"""Request-local evidence of scheduled or joined on-demand quota refreshes."""

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass(slots=True)
class RefreshActivity:
    requested: bool = False


_activity: ContextVar[RefreshActivity | None] = ContextVar("usage_refresh_activity", default=None)


@contextmanager
def track_refresh_requests() -> Generator[RefreshActivity]:
    # Account selection can run in a child task inheriting the caller's context.
    activity = RefreshActivity()
    token = _activity.set(activity)
    try:
        yield activity
    finally:
        _activity.reset(token)


def note_refresh_request() -> None:
    activity = _activity.get()
    if activity is not None:
        activity.requested = True
