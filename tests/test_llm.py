import asyncio
import json
import sys
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import httpx
import pytest
from pydantic import SecretStr

from worker import llm
from worker.observability import log_context
from worker.schemas.analysis import (
    AlbumPhotoAssignments,
    ImageAnalysis,
    TextTypeClassification,
)
from worker.schemas.image import ImageSnap, PhotoLotHint
from worker.usage import UsageLedger, collect_usage

pytestmark = pytest.mark.asyncio


def completion(answer, *, finish_reason="stop", refusal=None, usage=None):
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "finish_reason": finish_reason,
                    "message": {"content": json.dumps(answer), "refusal": refusal},
                }
            ],
            "usage": usage,
        },
    )


@pytest.fixture
def mock_api(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(llm, "asyncio", SimpleNamespace(sleep=sleep))

    def setup(*replies):
        requests = []
        pending = iter(replies)

        def send(request):
            requests.append(request)
            reply = next(pending, None)
            if reply is None:
                pytest.fail("Unexpected API request")
            if isinstance(reply, BaseException):
                raise reply
            return reply

        client = partial(httpx.AsyncClient, transport=httpx.MockTransport(send))
        monkeypatch.setattr(llm.httpx, "AsyncClient", client)
        return requests, sleep

    return setup


async def classify(**kwargs):
    return await llm.request_llm(
        "test-classifier",
        instructions="test instructions",
        user_content="test post",
        response_model=TextTypeClassification,
        base_url="https://classifier.invalid/v1",
        **kwargs,
    )


async def test_reasoning_effort_is_only_sent_when_configured(mock_api):
    replies = [completion({"text_type": "price"}) for _ in range(2)]
    requests, _ = mock_api(*replies)
    await classify()
    await classify(reasoning_effort="minimal")
    assert "reasoning_effort" not in json.loads(requests[0].content)
    assert json.loads(requests[1].content)["reasoning_effort"] == "minimal"


@pytest.mark.parametrize(
    ("failure", "delay"),
    [
        pytest.param(httpx.ReadTimeout("Timed out"), 2, id="timeout"),
        pytest.param(httpx.Response(429), 2, id="rate-limit"),
        pytest.param(httpx.Response(503, text="provider body"), 2, id="server-error"),
        pytest.param(
            httpx.Response(
                400,
                json={
                    "error": {
                        "code": "json_validate_failed",
                        "failed_generation": "provider body",
                    }
                },
            ),
            2,
            id="provider-could-not-generate-json",
        ),
        pytest.param(httpx.Response(200, text="provider body"), 1, id="not-json"),
        pytest.param(httpx.Response(200, json={"choices": []}), 1, id="no-choice"),
        pytest.param(
            completion({"text_type": "provider body"}), 1, id="invalid-schema"
        ),
    ],
)
async def test_retries_transient_failures_without_logging_response_text(
    mock_api, caplog, failure, delay
):
    requests, sleep = mock_api(failure, completion({"text_type": "price"}))

    with log_context(channel_id=-1000000000042, message_id=1500):
        assert (await classify()).text_type == "price"
    assert len(requests) == 2
    sleep.assert_awaited_once_with(delay)
    assert "message_id=1500 schema=TextTypeClassification outcome=retry" in caplog.text
    assert f"attempt=1 max_attempts=3 retry_in_s={delay}" in caplog.text
    assert "provider body" not in caplog.text


async def test_usage_counts_each_http_attempt_even_when_result_is_rejected(mock_api):
    requests, _ = mock_api(
        httpx.Response(
            503, json={"usage": {"prompt_tokens": 4, "completion_tokens": -1}}
        ),
        completion(
            {"text_type": "invalid"},
            usage={"prompt_tokens": 10, "completion_tokens": 2},
        ),
        completion(
            {"text_type": "price"},
            usage={"prompt_tokens": True, "completion_tokens": 0},
        ),
    )
    ledger = UsageLedger(None)
    with collect_usage(ledger):
        assert (await classify()).text_type == "price"

    period = ledger.snapshot().day
    assert len(requests) == period.text.attempts == 3
    assert (period.text.input_tokens, period.text.input_reports) == (14, 2)
    assert (period.text.output_tokens, period.text.output_reports) == (2, 2)
    assert period.vision.attempts == 0


async def test_timeout_and_cancellation_count_as_attempts_without_usage(mock_api):
    mock_api(httpx.ReadTimeout("private_raw_error"), asyncio.CancelledError())
    ledger = UsageLedger(None)
    with collect_usage(ledger), pytest.raises(asyncio.CancelledError):
        await classify()

    assert ledger.snapshot().day.text.model_dump() == {
        "attempts": 2,
        "input_tokens": 0,
        "output_tokens": 0,
        "input_reports": 0,
        "output_reports": 0,
    }


@pytest.mark.parametrize(
    "reply",
    [httpx.Response(401), httpx.Response(400, json={"error": "invalid request"})],
)
async def test_permanent_http_error_is_not_retried_or_masked(mock_api, reply, caplog):
    requests, sleep = mock_api(reply)
    with pytest.raises(httpx.HTTPStatusError) as error:
        await classify()
    assert error.value.response.status_code == reply.status_code
    assert len(requests) == 1
    sleep.assert_not_awaited()
    assert (
        f"outcome=failed error_type=HTTPStatusError status={reply.status_code}"
        in caplog.text
    )


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        (completion({"text_type": "price"}, finish_reason="length"), "лимиту токенов"),
        (completion(None, finish_reason="content_filter"), "отказалась"),
        (completion(None, refusal="provider refusal"), "отказалась"),
    ],
)
async def test_terminal_completion_is_not_retried(mock_api, reply, reason):
    requests, sleep = mock_api(reply)
    with pytest.raises(ValueError, match=reason):
        await classify()
    assert len(requests) == 1
    sleep.assert_not_awaited()


async def test_no_photos_returns_none_without_external_calls(monkeypatch):
    unexpected = Mock(side_effect=AssertionError("Unexpected external call"))
    monkeypatch.setattr(llm, "load_leaf_categories", unexpected)
    monkeypatch.setattr(llm, "_get_settings", unexpected)
    monkeypatch.setattr(llm, "request_llm", unexpected)

    assert await llm.analyze_images([]) is None
    unexpected.assert_not_called()


async def test_category_vision_skips_an_empty_dictionary(monkeypatch):
    load = AsyncMock(return_value=[])
    monkeypatch.setattr(llm, "load_leaf_categories", load)
    monkeypatch.setattr(llm, "request_llm", Mock(side_effect=AssertionError))

    assert await llm.analyze_images([ImageSnap(b"test", "test", 101)]) is None
    load.assert_awaited_once_with()


@pytest.fixture
def vision(monkeypatch):
    categories = [SimpleNamespace(id=17, name="Худи")]
    prompt = Mock(return_value="local vision prompt")
    monkeypatch.setattr(llm, "load_leaf_categories", AsyncMock(return_value=categories))
    monkeypatch.setitem(
        sys.modules,
        "worker.utils.ai.imstructions",
        SimpleNamespace(
            image_instruction=prompt,
            album_photos_instruction=lambda: "local album prompt",
        ),
    )
    monkeypatch.setattr(
        llm,
        "_get_settings",
        lambda: SimpleNamespace(
            VISION_MODEL="test-vision",
            VISION_REASONING_EFFORT="minimal",
            VISION_BASE_URL="https://vision.invalid/v1",
            VISION_API_KEY=SecretStr("test-vision-key"),
        ),
    )
    photos = [
        ImageSnap(bytes=b"a", base64="data:image/jpeg;base64,YQ==", image_id=101),
        ImageSnap(bytes=b"b", base64="data:image/jpeg;base64,Yg==", image_id=102),
    ]
    return photos, categories, prompt


async def test_vision_retries_invalid_numbers_and_ids_and_preserves_photo_order(
    mock_api, vision
):
    photos, categories, prompt = vision
    requests, sleep = mock_api(
        completion({"clothes_type": 17, "image_numbers": [0, 3]}),
        completion({"clothes_type": 99, "image_numbers": [1]}),
        completion({"clothes_type": 17, "image_numbers": [2]}),
    )

    assert await llm.analyze_images(photos) == ImageAnalysis(
        clothes_type=17, image_numbers=[2]
    )
    assert len(requests) == 3
    assert sleep.await_args_list == [call(1), call(1)]
    prompt.assert_called_once_with(2, categories)
    request = requests[0]
    assert str(request.url) == "https://vision.invalid/v1/chat/completions"
    assert request.headers["Authorization"] == "Bearer test-vision-key"
    payload = json.loads(request.content)
    assert payload["model"] == "test-vision"
    assert payload["reasoning_effort"] == "minimal"
    schema = ImageAnalysis.model_json_schema()
    schema["properties"]["clothes_type"]["enum"] = [17]
    assert payload["response_format"]["json_schema"] == {
        "name": "ImageAnalysis",
        "strict": True,
        "schema": schema,
    }
    assert payload["messages"][0]["content"] == "local vision prompt"
    content = payload["messages"][1]["content"]
    for number, photo in enumerate(photos, 1):
        assert content[2 * number - 1] == {
            "type": "text",
            "text": f"Фотография #{number}:",
        }
        assert content[2 * number] == {
            "type": "image_url",
            "image_url": {"url": photo.base64},
        }


async def test_vision_validation_and_http_errors_share_one_attempt_limit(
    mock_api, vision
):
    photos, _, _ = vision
    requests, sleep = mock_api(
        completion({"clothes_type": 17, "image_numbers": [3]}),
        httpx.Response(503),
        httpx.Response(503),
    )

    with pytest.raises(httpx.HTTPStatusError) as error:
        await llm.analyze_images(photos)
    assert error.value.response.status_code == 503
    assert len(requests) == 3
    assert sleep.await_args_list == [call(1), call(4)]


@pytest.mark.parametrize("category_id", [0, 99])
async def test_ingestion_category_fallback_has_one_attempt_and_uses_provided_leaves(
    mock_api, vision, category_id
):
    photos, categories, _ = vision
    requests, sleep = mock_api(
        completion({"clothes_type": category_id, "image_numbers": [1]})
    )

    with pytest.raises(ValueError, match="неизвестный ID"):
        await llm.analyze_images(photos, categories=categories, max_attempts=1)
    assert len(requests) == 1
    llm.load_leaf_categories.assert_not_awaited()
    sleep.assert_not_awaited()


async def test_valid_id_without_a_suitable_frame_is_not_a_category(mock_api, vision):
    photos, categories, _ = vision
    requests, sleep = mock_api(completion({"clothes_type": 17, "image_numbers": []}))

    assert (
        await llm.analyze_images(photos, categories=categories, max_attempts=1) is None
    )
    assert len(requests) == 1
    sleep.assert_not_awaited()


async def test_album_vision_uses_fixed_anchor_and_only_visual_hints(mock_api, vision):
    photos, _, category_prompt = vision
    photos += [
        ImageSnap(bytes=b"c", base64="data:image/jpeg;base64,Yw==", image_id=103)
    ]
    lots = [PhotoLotHint(i, name, None, None) for i, name in enumerate("ABCD", 1)]
    requests, sleep = mock_api(
        completion(
            {"matches": [{"photo_number": 2, "lot_position": 4}]},
            usage={"prompt_tokens": 340, "completion_tokens": 3},
        )
    )

    ledger = UsageLedger(None)
    with collect_usage(ledger):
        assert await llm.match_album_photos(photos, lots, {1: 1}, [2, 3]) == {2: 4}
    period = ledger.snapshot().day
    assert period.text.attempts == 0
    assert (
        period.vision.attempts,
        period.vision.input_tokens,
        period.vision.output_tokens,
    ) == (1, 340, 3)
    sleep.assert_not_awaited()
    category_prompt.assert_not_called()
    (request,) = requests
    payload = json.loads(request.content)
    assert payload["model"] == "test-vision"
    assert payload["reasoning_effort"] == "minimal"
    assert payload["response_format"]["json_schema"] == {
        "name": "AlbumPhotoAssignments",
        "strict": True,
        "schema": AlbumPhotoAssignments.model_json_schema(),
    }
    content = payload["messages"][1]["content"]
    assert json.loads(content[0]["text"]) == {
        "lots": [
            {"position": i, "name": name, "brand": None, "description": None}
            for i, name in enumerate("ABCD", 1)
        ],
        "fixed_photo_to_lot": {"1": 1},
        "unassigned_photo_numbers": [2, 3],
    }
    assert [
        part["image_url"]["url"] for part in content if part["type"] == "image_url"
    ] == [p.base64 for p in photos]


@pytest.mark.parametrize(
    "invalid_links",
    [
        [{"photo_number": 1, "lot_position": 2}],
        [{"photo_number": 3, "lot_position": 2}],
        [{"photo_number": 2, "lot_position": 5}],
        [
            {"photo_number": 2, "lot_position": 1},
            {"photo_number": 2, "lot_position": 2},
        ],
    ],
    ids=["fixed-cover", "unknown-photo", "unknown-lot", "duplicate"],
)
async def test_album_vision_rejects_invalid_assignments_without_retry(
    mock_api, vision, invalid_links
):
    photos, _, _ = vision
    lots = [PhotoLotHint(1, "A", None, None), PhotoLotHint(2, "B", None, None)]
    requests, sleep = mock_api(completion({"matches": invalid_links}))

    with pytest.raises(ValueError, match="Недопустимая привязка"):
        await llm.match_album_photos(photos, lots, {1: 1}, [2])
    assert len(requests) == 1
    sleep.assert_not_awaited()
