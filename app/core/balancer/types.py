from __future__ import annotations

from typing import Literal, TypedDict


class UpstreamError(TypedDict, total=False):
    message: str
    resets_at: int | float
    resets_in_seconds: int | float
    ignore_message_retry_after: bool


FailureClass = Literal["rate_limit", "quota", "retryable_transient", "account_unavailable", "non_retryable"]
FailurePhase = Literal["connect", "first_event", "mid_stream"]


class ClassifiedFailure(TypedDict):
    failure_class: FailureClass
    phase: FailurePhase
    error_code: str
    error: UpstreamError
    http_status: int | None
    # The selection predicate, not an exhaustion one: may the request stop
    # using this account and reselect? True for every class a walk may move away
    # from -- ``rate_limit``, ``quota`` and ``retryable_transient`` alike, which
    # includes the code-less burst 429 the walk must not surface while a sibling
    # remains. False for ``non_retryable``, where the walk ends instead, and for
    # a model-capacity rejection, which describes the requested model rather
    # than the account and would otherwise rotate the whole pool over a
    # condition no account can serve.
    #
    # The capacity carve-out stops where the health write benches the account.
    # A rejection classified ``rate_limit`` or ``quota`` persists a benched
    # status and a reset deadline whatever its message says, so its health write
    # is the authority on the account's fate and this field agrees with it: it
    # stays true there even under a capacity message, because answering "keep
    # using this account" would hand selection an account health just took away.
    # Only retryable transients can take the capacity carve-out. A capacity-only
    # transient records failed outcomes without adding to the account-wide error
    # streak or engaging burst or overload backoff. Ordinary transients keep
    # their account health handling. An account usage-limit assertion takes
    # precedence over the capacity match.
    excludes_account: bool
