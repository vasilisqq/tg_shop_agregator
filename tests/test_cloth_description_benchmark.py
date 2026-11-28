import pytest
from pydantic import ValidationError

from experiments.cloth_description.benchmark import (
    ROOT,
    differences,
    has_required_values,
    load_cases,
)
from worker.schemas.analysis import ClothDescription

CASES = load_cases()


def make_output(case, **overrides):
    values = case.expected.copy()
    for field in ("brand", "name", "measures"):
        if isinstance(values[field], list):
            values[field] = values[field][0]
    if values["description"]:
        values["description"] = ", ".join(values["description"]["contains"])
    return ClothDescription.model_validate(values | overrides)


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.id)
def test_case_has_a_valid_matching_answer(case):
    output = make_output(case)
    assert has_required_values(output)
    assert differences(case, output) == ()


def test_wrong_brand_or_advertisement_in_name_is_detected():
    case = next(case for case in CASES if case.id == "character_not_brand")
    output = make_output(
        case, brand="Леон Кенеди", name="Кайфовая дубленка леона кенеди"
    )
    assert differences(case, output) == ("brand", "name")


def test_invented_name_or_lost_defect_is_detected():
    case = next(case for case in CASES if case.id == "nickname_without_name")
    output = make_output(
        case, name="Джинсы", description="Буткат крой, винтажный деним"
    )
    assert differences(case, output) == ("name", "description")


def test_range_does_not_match_two_sizes():
    case = next(case for case in CASES if case.id == "shoe_range")
    assert differences(case, make_output(case, size=["42", "43"])) == ("size",)


def test_empty_price_and_implicit_size_are_not_treated_as_valid_replies():
    case = next(case for case in CASES if case.id == "nickname_without_name")
    assert not has_required_values(make_output(case, price=""))
    output = make_output(case, size=None)
    assert has_required_values(output)
    with pytest.raises(ValidationError, match="size"):
        ClothDescription.model_validate(output.model_dump(exclude={"size"}))


def test_candidate_prompt_examples_use_the_application_schema():
    prompt = (ROOT / "prompt.txt").read_text(encoding="utf-8")
    examples = [
        ClothDescription.model_validate_json(line)
        for line in prompt.splitlines()
        if line.startswith("{")
    ]
    assert len(examples) >= 2
    assert all(has_required_values(example) for example in examples)
