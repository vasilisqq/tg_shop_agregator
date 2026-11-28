import pytest

from worker.llm import analyze_text
import json
import os

file_name = "data.json"
if os.path.exists(file_name):
    with open("data.json", "r", encoding="utf-8") as f:
        messages = json.load(f)


@pytest.mark.asyncio
async def test_clothes_description():
    for message in messages["cloth_description"]:
        result = await analyze_text(message, "cloth_description")
        print(result.model_dump_json(indent=2))
