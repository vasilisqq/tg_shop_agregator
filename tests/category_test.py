import pytest

from worker.llm import analyze_images, analyze_text, analyze_type
import json
import os

file_name = "data.json"
if os.path.exists(file_name):
    with open("data.json", "r", encoding="utf-8") as f:
        messages = json.load(f)

@pytest.mark.asyncio
async def test_analyze_type_clothes_description():
    for message in messages["cloth_description"]:
        result = await analyze_type(message)
        assert result.text_type == "cloth_description", (
            result.text_type, message
        )

@pytest.mark.asyncio
async def test_analyze_type_other():
    for message in messages["other"]:
        result = await analyze_type(message)
        assert result.text_type == "other", (
            result.text_type, message
        )


@pytest.mark.asyncio
async def test_analyze_type_sale():
    for message in messages["sale"]:
        result = await analyze_type(message)
        assert result.text_type == "sale", (
            result.text_type, message
        )

@pytest.mark.asyncio
async def test_analyze_type_sold():
    for message in messages["sold"]:
        result = await analyze_type(message)
        assert result.text_type == "sold", (
            result.text_type, message
        )

@pytest.mark.asyncio
async def test_analyze_type_price():
    for message in messages["price"]:
        result = await analyze_type(message)
        assert result.text_type == "price", (
            result.text_type, message
        )

# @pytest.mark.asyncio
# async def some_items():
#     ...