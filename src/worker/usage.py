"""Bounded usage counters and the numeric-only projection shared with the panel."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from threading import Lock
from time import time
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

S3_SCAN_SECONDS = 30 * 60
PROXYAPI_BALANCE_SECONDS = 5 * 60

type _Timestamp = Annotated[int, Field(ge=0, le=253402300799)]
type _Count = Annotated[int, Field(ge=0, le=2**63 - 1)]
type UsageKind = Literal["text", "vision"]
type ProbeReason = Literal[
    "access_denied",
    "invalid_response",
    "request_failed",
    "scan_limit",
    "invalid_settings",
]


class _UsageModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore", hide_input_in_errors=True)


class Tokens(_UsageModel):
    attempts: _Count
    input_tokens: _Count
    output_tokens: _Count
    input_reports: _Count
    output_reports: _Count

    @model_validator(mode="after")
    def validate_reports(self) -> Self:
        if self.input_reports > self.attempts or self.output_reports > self.attempts:
            raise ValueError("More token reports than attempts")
        return self


class UsagePeriod(_UsageModel):
    starts_at: _Timestamp
    text: Tokens
    vision: Tokens
    uploads: _Count
    uploaded_bytes: _Count

    @classmethod
    def empty(cls, starts_at: int) -> Self:
        tokens = Tokens(
            attempts=0,
            input_tokens=0,
            output_tokens=0,
            input_reports=0,
            output_reports=0,
        )
        return cls(
            starts_at=starts_at,
            text=tokens,
            vision=tokens.model_copy(),
            uploads=0,
            uploaded_bytes=0,
        )


class LocalUsage(_UsageModel):
    started_at: _Timestamp
    day: UsagePeriod
    month: UsagePeriod


class S3Occupancy(_UsageModel):
    size_bytes: _Count
    objects: _Count


class KeyBudget(_UsageModel):
    limit_kopecks: _Count
    used_kopecks: _Count


class ProxyAPIBalance(_UsageModel):
    balance_kopecks: Annotated[int, Field(ge=-(2**63), le=2**63 - 1)]
    budget: KeyBudget | None


class FailedCheck(_UsageModel):
    at: _Timestamp
    reason: ProbeReason


class Probe[T: BaseModel](_UsageModel):
    enabled: bool = False
    value: T | None = None
    updated_at: _Timestamp | None = None
    failure: FailedCheck | None = None

    @model_validator(mode="after")
    def validate_measurement(self) -> Self:
        if (self.value is None) != (self.updated_at is None):
            raise ValueError("Measurements need a timestamp")
        if not self.enabled and (self.value is not None or self.failure is not None):
            raise ValueError("Disabled probe cannot have results")
        return self


class UsageSnapshot(_UsageModel):
    local: LocalUsage
    s3: Probe[S3Occupancy]
    s3_limit_bytes: _Count | None
    proxyapi: Probe[ProxyAPIBalance]


def utc_periods(at: int) -> tuple[int, int]:
    day = at // 86400 * 86400
    month = datetime.fromtimestamp(day, UTC).replace(day=1)
    return day, int(month.timestamp())


class UsageLedger:
    def __init__(self, saved: LocalUsage | None) -> None:
        self._lock = Lock()
        now = int(time())
        day, month = utc_periods(now)
        self._data = (
            saved
            if saved is not None and saved.started_at <= now
            else LocalUsage(
                started_at=now,
                day=UsagePeriod.empty(day),
                month=UsagePeriod.empty(month),
            )
        )

    def _current(self) -> LocalUsage:
        day, month = utc_periods(int(time()))
        if self._data.day.starts_at != day:
            self._data.day = UsagePeriod.empty(day)
        if self._data.month.starts_at != month:
            self._data.month = UsagePeriod.empty(month)
        return self._data

    def snapshot(self) -> LocalUsage:
        with self._lock:
            return self._current().model_copy(deep=True)

    def record_llm(
        self, kind: UsageKind, input_tokens: int | None, output_tokens: int | None
    ) -> None:
        with self._lock:
            data = self._current()
            for period in (data.day, data.month):
                tokens = period.text if kind == "text" else period.vision
                tokens.attempts += 1
                if input_tokens is not None:
                    tokens.input_tokens += input_tokens
                    tokens.input_reports += 1
                if output_tokens is not None:
                    tokens.output_tokens += output_tokens
                    tokens.output_reports += 1

    def record_upload(self, size_bytes: int) -> None:
        # Uploads can finish in several asyncio.to_thread workers at once.
        with self._lock:
            data = self._current()
            for period in (data.day, data.month):
                period.uploads += 1
                period.uploaded_bytes += size_bytes


_ledger: ContextVar[UsageLedger | None] = ContextVar("usage_ledger", default=None)


@contextmanager
def collect_usage(ledger: UsageLedger) -> Iterator[None]:
    token = _ledger.set(ledger)
    try:
        yield
    finally:
        _ledger.reset(token)


def record_llm_usage(
    kind: UsageKind, input_tokens: int | None, output_tokens: int | None
) -> None:
    if (ledger := _ledger.get()) is not None:
        ledger.record_llm(kind, input_tokens, output_tokens)


def record_s3_upload(size_bytes: int) -> None:
    if (ledger := _ledger.get()) is not None:
        ledger.record_upload(size_bytes)
