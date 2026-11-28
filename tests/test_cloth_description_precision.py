import pytest
from pydantic import ValidationError

from experiments.cloth_description.benchmark import (
    ROOT,
    fold,
    has_required_values,
    load_cases,
    load_prompts,
)
from experiments.cloth_description.precision_schema import PrecisionClothDescription
from worker.schemas.analysis import ClothDescription


def test_precision_requires_every_key_and_keeps_the_benchmark_size_format():
    schema = PrecisionClothDescription.model_json_schema()
    original = ClothDescription.model_json_schema()

    def types(model_schema):
        return {
            key: {
                name: value
                for name, value in property_schema.items()
                if name not in {"title", "description", "default"}
            }
            for key, property_schema in model_schema["properties"].items()
        }

    precision_types, original_types = types(schema), types(original)
    precision_size = precision_types.pop("size")
    assert precision_size["type"] == "array"
    assert precision_size in original_types.pop("size")["anyOf"]
    assert precision_types == original_types
    assert set(schema["required"]) == set(original["properties"])
    assert schema["additionalProperties"] is False


def test_precision_examples_are_valid_and_missing_keys_are_rejected():
    prompt = load_prompts(["precision"])["precision"]
    examples = [
        PrecisionClothDescription.model_validate_json(line)
        for line in prompt.splitlines()
        if line.startswith("{")
    ]
    assert len(examples) == 2
    assert all(has_required_values(example) for example in examples)
    for field in ("price", "sailer", "size"):
        with pytest.raises(ValidationError):
            PrecisionClothDescription.model_validate(
                examples[0].model_dump(exclude={field})
            )
    assert not has_required_values(examples[0].model_copy(update={"sailer": " "}))


def test_holdout_is_separate_and_descriptions_use_source_fragments():
    original = load_cases()
    holdout = load_cases(ROOT / "cases_precision_holdout.jsonl")
    assert {case.id for case in original}.isdisjoint(case.id for case in holdout)
    assert {case.source for case in original}.isdisjoint(
        case.source for case in holdout
    )
    assert len({case.source for case in holdout}) == len(holdout)
    for case in holdout:
        assert case.split == "test"
        if case.expected["description"] is not None:
            for fragment in case.expected["description"]["contains"]:
                assert fold(fragment) in fold(case.text), case.id
