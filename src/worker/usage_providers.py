"""Optional, bounded provider checks. Only the worker uses their credentials."""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, closing
from decimal import ROUND_HALF_UP, Decimal
from threading import Event
from time import monotonic, time
from typing import Protocol, cast

import httpx
from botocore.config import Config
from botocore.exceptions import ClientError
from pydantic import BaseModel, SecretStr, ValidationError
from pydantic_settings import SettingsError

from worker.monitoring import WorkerMonitor
from worker.observability import EventLogger
from worker.settings import UsageSettings
from worker.usage import (
    PROXYAPI_BALANCE_SECONDS,
    S3_SCAN_SECONDS,
    FailedCheck,
    KeyBudget,
    Probe,
    ProbeReason,
    ProxyAPIBalance,
    S3Occupancy,
)

log = EventLogger(__name__)
PROXYAPI_BALANCE_URL = "https://api.proxyapi.ru/proxyapi/balance"
_BALANCE_MAX_BYTES = 8 * 1024
_S3_MAX_PAGES = 20
_S3_PAGE_SIZE = 1000
_S3_SCAN_BUDGET_SECONDS = 20


class _Unavailable(ValueError):
    def __init__(self, reason: ProbeReason) -> None:
        super().__init__(reason)
        self.reason: ProbeReason = reason


class _S3Lister(Protocol):
    def list_objects_v2(self, **kwargs: str | int) -> dict: ...


def scan_bucket(
    client: _S3Lister, bucket: str, *, stop: Event | None = None
) -> S3Occupancy:
    """Sum current object sizes without reporting a partial scan as bucket occupancy."""
    args: dict[str, str | int] = {"Bucket": bucket, "MaxKeys": _S3_PAGE_SIZE}
    tokens: set[str] = set()
    size_bytes = objects = 0
    deadline = monotonic() + _S3_SCAN_BUDGET_SECONDS
    for _ in range(_S3_MAX_PAGES):
        if stop is not None and stop.is_set():
            raise _Unavailable("request_failed")
        if monotonic() >= deadline:
            break
        try:
            page = client.list_objects_v2(**args)
        except ClientError as error:
            status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            code = error.response.get("Error", {}).get("Code")
            if status in (401, 403) or code == "AccessDenied":
                raise _Unavailable("access_denied") from None
            raise _Unavailable("request_failed") from None

        more = page.get("IsTruncated")
        entries = page.get("Contents", [])
        if (
            type(more) is not bool
            or not isinstance(entries, list)
            or len(entries) > _S3_PAGE_SIZE
        ):
            raise _Unavailable("invalid_response")
        if "KeyCount" in page and page["KeyCount"] != len(entries):
            raise _Unavailable("invalid_response")
        for entry in entries:
            size = entry.get("Size") if isinstance(entry, dict) else None
            if type(size) is not int or size < 0:
                raise _Unavailable("invalid_response")
            size_bytes += size
        objects += len(entries)
        if not more:
            return S3Occupancy(size_bytes=size_bytes, objects=objects)
        token = page.get("NextContinuationToken")
        if not isinstance(token, str) or not token or token in tokens:
            raise _Unavailable("invalid_response")
        tokens.add(token)
        args["ContinuationToken"] = token
    raise _Unavailable("scan_limit")


def _read_bucket(stop: Event) -> S3Occupancy:
    from worker.config import settings
    from worker.s3 import make_s3_client

    # Do not change the uploader's timeouts or retry policy to do these checks.
    config = Config(
        connect_timeout=3, read_timeout=4, retries={"total_max_attempts": 1}
    )
    with closing(make_s3_client(config)) as client:
        return scan_bucket(cast(_S3Lister, client), settings.S3_BUCKET, stop=stop)


def _kopecks(value: object, *, nonnegative: bool = False) -> int:
    if not isinstance(value, Decimal) and type(value) is not int:
        raise _Unavailable("invalid_response")
    amount = Decimal(value)
    if not amount.is_finite() or not (-(10**12) <= amount <= 10**12):
        raise _Unavailable("invalid_response")
    if nonnegative and amount < 0:
        raise _Unavailable("invalid_response")
    return int((amount * 100).to_integral_value(rounding=ROUND_HALF_UP))


def _parse_balance(data: bytearray) -> ProxyAPIBalance:
    try:
        body = json.loads(data, parse_float=Decimal)
    except (ValueError, ArithmeticError, RecursionError):
        raise _Unavailable("invalid_response") from None
    if not isinstance(body, dict):
        raise _Unavailable("invalid_response")
    balance = _kopecks(body.get("balance"))
    budget = None
    if "budget" in body:
        raw_budget = body["budget"]
        if not isinstance(raw_budget, dict):
            raise _Unavailable("invalid_response")
        budget = KeyBudget(
            limit_kopecks=_kopecks(raw_budget.get("limit"), nonnegative=True),
            used_kopecks=_kopecks(raw_budget.get("used"), nonnegative=True),
        )
    return ProxyAPIBalance(balance_kopecks=balance, budget=budget)


async def read_proxyapi_balance(
    client: httpx.AsyncClient, key: SecretStr
) -> ProxyAPIBalance:
    # Fixed HTTPS origin; never forward the balance key to a configured model endpoint.
    async with (
        asyncio.timeout(8),
        client.stream(
            "GET",
            PROXYAPI_BALANCE_URL,
            headers={"Authorization": f"Bearer {key.get_secret_value()}"},
            follow_redirects=False,
        ) as response,
    ):
        if response.status_code in (401, 403):
            raise _Unavailable("access_denied")
        if not response.is_success:
            raise _Unavailable("request_failed")
        data = bytearray()
        async for chunk in response.aiter_bytes():
            if len(data) + len(chunk) > _BALANCE_MAX_BYTES:
                raise _Unavailable("invalid_response")
            data.extend(chunk)
    return _parse_balance(data)


async def _read_balance(key: SecretStr) -> ProxyAPIBalance:
    async with httpx.AsyncClient(timeout=5) as client:
        return await read_proxyapi_balance(client, key)


async def _poll[T: BaseModel](
    name: str,
    interval: int,
    probe: Probe[T],
    read: Callable[[], Awaitable[T]],
) -> None:
    while True:
        reason: ProbeReason | None = None
        try:
            value = await read()
        except _Unavailable as error:
            reason = error.reason
        except Exception:  # noqa: BLE001 - the health panel must survive provider failures
            reason = "request_failed"
        else:
            probe.value = value
            probe.updated_at = int(time())
            probe.failure = None
        if reason is not None:
            # Keep the previous successful measurement with its original timestamp.
            probe.failure = FailedCheck(at=int(time()), reason=reason)
            log.warning(
                "usage.provider", provider=name, outcome="unavailable", reason=reason
            )
        await asyncio.sleep(interval)


@asynccontextmanager
async def watch_usage_providers(monitor: WorkerMonitor | None) -> AsyncIterator[None]:
    if monitor is None:
        yield
        return
    try:
        config = UsageSettings.from_env()
    except (ValidationError, SettingsError, OSError):
        for probe in (monitor.s3, monitor.proxyapi):
            probe.enabled = True
            probe.failure = FailedCheck(at=int(time()), reason="invalid_settings")
        log.warning("usage.config", outcome="unavailable", reason="invalid_settings")
        yield
        return

    monitor.s3_limit_bytes = config.MONITOR_S3_LIMIT_BYTES
    stop = Event()
    tasks: list[asyncio.Task[None]] = []
    if config.MONITOR_S3_SCAN_ENABLED:
        monitor.s3.enabled = True
        tasks.append(
            asyncio.create_task(
                _poll(
                    "s3",
                    S3_SCAN_SECONDS,
                    monitor.s3,
                    lambda: asyncio.to_thread(_read_bucket, stop),
                ),
                name="usage-s3",
            )
        )
    if (key := config.MONITOR_PROXYAPI_BALANCE_KEY) is not None:
        monitor.proxyapi.enabled = True
        tasks.append(
            asyncio.create_task(
                _poll(
                    "proxyapi",
                    PROXYAPI_BALANCE_SECONDS,
                    monitor.proxyapi,
                    lambda: _read_balance(key),
                ),
                name="usage-proxyapi",
            )
        )
    try:
        yield
    finally:
        stop.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
