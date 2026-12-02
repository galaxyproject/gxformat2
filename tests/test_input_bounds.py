"""Numeric workflow input bounds conversion and semantic validation tests.

Normalized conversion is covered by declarative cases on
``synthetic-numeric-input-bounds.gxwf.yml`` and ``synthetic-numeric-range-validators.ga``.
"""

import json

import pytest
from pydantic import ValidationError

from gxformat2.converter import python_to_workflow
from gxformat2.examples import load
from gxformat2.normalized import to_native
from gxformat2.validators import validate_format2, validate_format2_strict


def _workflow_with_dict_input(input_def):
    return {
        "class": "GalaxyWorkflow",
        "inputs": {"param": input_def},
        "outputs": {},
        "steps": {},
    }


def _workflow_with_list_input(input_def):
    return {
        "class": "GalaxyWorkflow",
        "inputs": [{"id": "param", **input_def}],
        "outputs": {},
        "steps": {},
    }


def test_legacy_converter_input_bounds_match_normalized():
    workflow = load("synthetic-numeric-input-bounds.gxwf.yml")
    native_steps = to_native(workflow).to_dict()["steps"]
    legacy_steps = python_to_workflow(workflow)["steps"]
    for step_id, native_step in native_steps.items():
        legacy_state = json.loads(legacy_steps[step_id]["tool_state"])
        assert legacy_state["validators"] == native_step["tool_state"]["validators"]


@pytest.mark.parametrize("validator", [validate_format2, validate_format2_strict])
@pytest.mark.parametrize(
    "input_def",
    [
        {"type": "int", "min": 0},
        {"type": "int", "max": 0},
        {"type": "int", "min": 5, "max": 5},
        {"type": "int", "min": -5, "max": 0},
        {"type": "int", "min": 1, "max": 5},
        {"type": "integer", "min": 0, "max": 10},
        {"type": "float", "min": 0},
        {"type": "float", "max": 0},
        {"type": "float", "min": 0, "max": 0.5},
        {"type": "float", "min": -1.5, "max": -1.5},
        {"type": "float", "min": -2.5, "max": 0},
        {"type": ["int", "null"], "min": 0, "max": 5},
        {"type": ["integer", "null"], "min": -5, "max": 0},
        {"type": ["float", "null"], "min": 0, "max": 0.5},
        {"type": "string", "min": None, "max": None},
    ],
)
def test_numeric_input_bounds_valid(validator, input_def):
    validator(_workflow_with_dict_input(input_def))


@pytest.mark.parametrize("validator", [validate_format2, validate_format2_strict])
@pytest.mark.parametrize(
    "input_def",
    [
        # Non-numeric types (including zero bounds)
        {"type": "string", "min": 1},
        {"type": "string", "min": 0},
        {"type": "string", "max": 0},
        {"type": "text", "max": 10},
        {"type": "data", "min": 1},
        {"type": "data", "min": 0},
        {"type": "data", "max": 0},
        {"type": "File", "min": 1},
        {"type": "boolean", "min": 0},
        {"type": "collection", "min": 1},
        {"min": 1},
        {"min": 0},
        {"max": 0},
        # Invalid list types in dict form
        {"type": ["string", "null"], "min": 1},
        {"type": ["int", "string"], "min": 1},
        {"type": ["null"], "min": 1},
        {"type": [], "min": 1},
        # Inverted ranges (including zero and negative)
        {"type": "int", "min": 5, "max": 1},
        {"type": "integer", "min": 5, "max": 1},
        {"type": "int", "min": 0, "max": -1},
        {"type": "int", "min": 5, "max": 0},
        {"type": "float", "min": 1.5, "max": 0.5},
        {"type": "float", "min": 0.0, "max": -0.1},
        {"type": ["int", "null"], "min": 5, "max": 1},
        # Float bounds (fractional and whole-number) on int/integer
        {"type": "int", "min": 0.5},
        {"type": "int", "max": 0.5},
        {"type": "int", "min": 1.0},
        {"type": "int", "max": 2.0},
        {"type": "integer", "min": 0.5},
        {"type": "integer", "min": 1.0},
        {"type": ["int", "null"], "min": 0.5},
        {"type": ["int", "null"], "min": 1.0},
        # Boolean bounds on int/integer/float
        {"type": "int", "min": True},
        {"type": "int", "max": False},
        {"type": "integer", "min": True},
        {"type": "float", "min": True},
        {"type": "float", "max": False},
        # Non-numeric string bounds
        {"type": "int", "min": "1"},
        {"type": "float", "max": "2.5"},
    ],
)
def test_numeric_input_bounds_rejected_dict_form(validator, input_def):
    with pytest.raises((ValueError, ValidationError)):
        validator(_workflow_with_dict_input(input_def))


@pytest.mark.parametrize("validator", [validate_format2, validate_format2_strict])
@pytest.mark.parametrize(
    "input_def",
    [
        {"type": "int", "min": True},
        {"type": "int", "max": False},
        {"type": "float", "min": True},
        {"type": "int", "min": 0.5},
        {"type": "int", "min": 1.0},
        {"type": "int", "min": 5, "max": 1},
        {"type": "string", "min": 0},
        {"type": "data", "max": 0},
        {"min": 0},
    ],
)
def test_numeric_input_bounds_rejected_list_form(validator, input_def):
    with pytest.raises((ValueError, ValidationError)):
        validator(_workflow_with_list_input(input_def))
