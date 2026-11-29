import asyncio
import importlib.util
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import boto3
import httpx
import pytest
from botocore.exceptions import ClientError
from pydantic import SecretStr

from worker import usage_providers
from worker.monitoring import WorkerMonitor
from worker.settings import UsageSettings
from worker.usage import Probe, ProxyAPIBalance, S3Occupancy, UsageLedger, collect_usage
from worker.usage_providers import (
    read_proxyapi_balance,
    scan_bucket,
    watch_usage_providers,
)


def test_scan_counts_every_page_without_reading_or_returning_keys():
    client = Mock()
    client.list_objects_v2.side_effect = [
        {
            "IsTruncated": True,
            "Contents": [{"Size": 111, "Key": "private_object"}],
            "NextContinuationToken": "next",
        },
        {"IsTruncated": False, "KeyCount": 2, "Contents": [{"Size": 0}, {"Size": 222}]},
    ]

    assert scan_bucket(client, "private_bucket").model_dump() == {
        "size_bytes": 333,
        "objects": 3,
    }
    assert client.mock_calls == [
        call.list_objects_v2(Bucket="private_bucket", MaxKeys=1000),
        call.list_objects_v2(
            Bucket="private_bucket", MaxKeys=1000, ContinuationToken="next"
        ),
    ]
    client.reset_mock(side_effect=True)
    client.list_objects_v2.return_value = {"IsTruncated": False, "KeyCount": 0}
    assert scan_bucket(client, "private_bucket") == S3Occupancy(size_bytes=0, objects=0)


@pytest.mark.parametrize(
    ("page", "reason"),
    [
        (
            {
                "IsTruncated": True,
                "Contents": [{"Size": 33}],
                "NextContinuationToken": "not-finished",
            },
            "scan_limit",
        ),
        ({"IsTruncated": True, "Contents": [{"Size": 33}]}, "invalid_response"),
        ({"IsTruncated": False, "Contents": [{"Size": True}]}, "invalid_response"),
        ({"IsTruncated": False, "KeyCount": 1}, "invalid_response"),
        ({"Contents": [{"Size": 32}]}, "invalid_response"),
    ],
)
def test_scan_never_reports_partial_or_invalid_results(page, reason, monkeypatch):
    monkeypatch.setattr(usage_providers, "_S3_MAX_PAGES", 1)
    client = Mock()
    client.list_objects_v2.return_value = page
    with pytest.raises(ValueError, match=reason):
        scan_bucket(client, "private_bucket")
    assert client.list_objects_v2.call_count == 1


def test_denied_scan_has_a_fixed_reason_and_no_raw_error():
    client = Mock()
    client.list_objects_v2.side_effect = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "private_error"}}, "ListObjectsV2"
    )
    with pytest.raises(ValueError, match="^access_denied$"):
        scan_bucket(client, "private_bucket")


def test_upload_counts_successful_overwrites_not_failed_writes(monkeypatch):
    fake_settings = SimpleNamespace(
        S3_ACCESS_KEY_ID="offline",
        S3_SECRET_ACCESS_KEY="offline", # pragma: allowlist secret
        S3_ENDPOINT_URL="https://s3.invalid",
        S3_REGION="us-east-1",
        S3_BUCKET="private_bucket",
    )
    monkeypatch.setitem(
        sys.modules, "worker.config", SimpleNamespace(settings=fake_settings)
    )
    client = Mock()
    client.put_object.side_effect = [None, None, RuntimeError("private_failure")]
    monkeypatch.setattr(boto3, "client", Mock(return_value=client))
    # Load an isolated copy; other tests must not inherit the fake worker settings/client.
    spec = importlib.util.find_spec("worker.s3")
    assert spec is not None and spec.loader is not None
    s3 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(s3)

    ledger = UsageLedger(None)
    with collect_usage(ledger):
        assert s3.s3_put_image(b"old", -1000000000042, 11, 12) == s3.s3_put_image(
            b"newer", -1000000000042, 11, 12
        )
        with pytest.raises(RuntimeError, match="private_failure"):
            s3.s3_put_image(b"failed", -1000000000042, 11, 12)
    period = ledger.snapshot().month
    assert (period.uploads, period.uploaded_bytes) == (2, 8)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            {"balance": 1234.567, "ignored": "private_value"},
            {"balance_kopecks": 123457, "budget": None},
        ),
        (
            {"balance": 37.66, "budget": {"limit": 50, "used": 12.34}},
            {
                "balance_kopecks": 3766,
                "budget": {"limit_kopecks": 5000, "used_kopecks": 1234},
            },
        ),
    ],
)
async def test_proxyapi_uses_documented_balance_endpoint_and_distinguishes_budget(
    body, expected
):
    def send(request):
        assert request.method == "GET"
        assert str(request.url) == "https://api.proxyapi.ru/proxyapi/balance"
        assert request.headers["Authorization"] == "Bearer offline_secret"
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
        result = await read_proxyapi_balance(client, SecretStr("offline_secret"))
    assert result.model_dump() == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        (httpx.Response(403, text="private_error"), "access_denied"),
        (
            httpx.Response(302, headers={"Location": "https://untrusted.invalid"}),
            "request_failed",
        ),
        (
            httpx.Response(200, json={"balance": 37.66, "budget": None}),
            "invalid_response",
        ),
        (httpx.Response(200, json={"balance": True}), "invalid_response"),
        (httpx.Response(200, text='{"balance":1e999}'), "invalid_response"),
        (httpx.Response(200, text="x" * (8 * 1024 + 1)), "invalid_response"),
    ],
)
async def test_proxyapi_rejects_unsuitable_responses_and_does_not_follow_redirects(
    reply, reason
):
    send = Mock(return_value=reply)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(send), follow_redirects=True
    ) as client:
        with pytest.raises(ValueError, match=f"^{reason}$"):
            await read_proxyapi_balance(client, SecretStr("offline_secret"))
    send.assert_called_once()


@pytest.mark.asyncio
async def test_provider_poll_keeps_previous_complete_sample_on_error(
    monkeypatch, caplog
):
    times = iter((10, 20))
    monkeypatch.setattr(usage_providers, "time", lambda: next(times))
    probe = Probe[S3Occupancy](enabled=True)
    sample = S3Occupancy(size_bytes=7, objects=2)
    reads = 0

    async def read():
        nonlocal reads
        reads += 1
        if reads == 1:
            return sample
        if reads == 2:
            raise ValueError("private_provider_error")
        await asyncio.Future()
        raise AssertionError("Not reachable")

    task = asyncio.create_task(usage_providers._poll("s3", 0, probe, read))
    try:
        async with asyncio.timeout(2):
            while probe.failure is None:
                await asyncio.sleep(0)
        assert probe.updated_at == 10 and probe.value == sample
        assert probe.failure.at == 20 and probe.failure.reason == "request_failed"
        assert "private_provider_error" not in caplog.text
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["disabled", "invalid"])
async def test_optional_polls_make_no_requests_when_disabled_or_misconfigured(
    tmp_path, monkeypatch, caplog, mode
):
    for env in (
        "MONITOR_S3_SCAN_ENABLED",
        "MONITOR_S3_LIMIT_BYTES",
        "MONITOR_PROXYAPI_BALANCE_KEY",
    ):
        monkeypatch.delenv(env, raising=False)
    if mode == "invalid":
        monkeypatch.setenv("MONITOR_S3_LIMIT_BYTES", "private_config_error")
    monkeypatch.setattr(
        UsageSettings, "from_env", lambda: UsageSettings(_env_file=None)
    )
    request = Mock(side_effect=AssertionError("No remote checks expected"))
    monkeypatch.setattr(usage_providers, "_read_balance", request)
    monkeypatch.setattr(usage_providers, "_read_bucket", request)
    monitor = WorkerMonitor(tmp_path / "worker.json")

    async with watch_usage_providers(monitor):
        await asyncio.sleep(0)
        request.assert_not_called()
        for probe in (monitor.s3, monitor.proxyapi):
            assert probe.value is None
            if mode == "disabled":
                assert not probe.enabled and probe.failure is None
            else:
                assert (
                    probe.failure is not None
                    and probe.failure.reason == "invalid_settings"
                )
    assert "private_config_error" not in caplog.text


@pytest.mark.asyncio
async def test_configured_probes_publish_independently_of_the_heartbeat(
    tmp_path, monkeypatch
):
    key = SecretStr("synthetic_probe_key")
    config = UsageSettings.model_construct(
        MONITOR_S3_SCAN_ENABLED=True,
        MONITOR_S3_LIMIT_BYTES=400,
        MONITOR_PROXYAPI_BALANCE_KEY=key,
    )
    monkeypatch.setattr(UsageSettings, "from_env", lambda: config)
    storage = S3Occupancy(size_bytes=50, objects=1)
    balance = ProxyAPIBalance(balance_kopecks=1234, budget=None)
    bucket_request = Mock(return_value=storage)
    balance_request = AsyncMock(return_value=balance)
    monkeypatch.setattr(usage_providers, "_read_bucket", bucket_request)
    monkeypatch.setattr(usage_providers, "_read_balance", balance_request)
    monitor = WorkerMonitor(tmp_path / "worker.json")

    async with watch_usage_providers(monitor):
        async with asyncio.timeout(2):
            while monitor.s3.updated_at is None or monitor.proxyapi.updated_at is None:
                await asyncio.sleep(0.01)
        assert monitor.s3.enabled and monitor.s3.value == storage
        assert monitor.proxyapi.enabled and monitor.proxyapi.value == balance
        assert monitor.s3_limit_bytes == 400
    bucket_request.assert_called_once()
    assert bucket_request.call_args.args[0].is_set()
    balance_request.assert_awaited_once_with(key)
