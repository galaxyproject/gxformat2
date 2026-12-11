"""Step inputs with ``scope: step`` <-> native ``in[name].scope``, and the expressions that read them.

These convert whole workflows through the dict API Galaxy uses; field-level
cases are in ``expectations/step_input_scope.yml``.
"""

import json
from typing import Any

import pytest

from gxformat2.converter import python_to_workflow
from gxformat2.examples import load
from gxformat2.export import from_galaxy_native


def _scopes_by_label(steps: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Map step label -> input name -> its scope, for native or exported Format2 steps in dict form."""
    return {
        step.get("label")
        or key: {
            name: entry["scope"]
            for name, entry in (step.get("in") or {}).items()
            if isinstance(entry, dict) and "scope" in entry
        }
        for key, step in steps.items()
        if step.get("type") not in ("data_input", "parameter_input")
    }


SCOPES = {
    "rename": {"sample_name": "step"},
    "value_from": {"factor": "step", "offset": "step"},
    "subworkflow": {"limit": "step"},
}


def test_format2_round_trip():
    native = python_to_workflow(load("synthetic-step-input-scope.gxwf.yml"))
    assert _scopes_by_label(native["steps"]) == SCOPES

    exported = from_galaxy_native(native)

    assert _scopes_by_label(exported["steps"]) == SCOPES
    # Sits next to the connection, and survives JSON, as Galaxy stores it.
    assert exported["steps"]["rename"]["in"]["sample_name"] == {"source": "name", "scope": "step"}
    assert json.loads(json.dumps(exported)) == exported


def test_native_round_trip():
    native = load("converted-step-input-scope.ga")

    round_tripped = python_to_workflow(from_galaxy_native(native))

    assert _scopes_by_label(round_tripped["steps"]) == SCOPES


def test_step_input_named_like_a_step_of_the_subworkflow_does_not_connect_to_it():
    native = python_to_workflow(load("synthetic-step-input-scope.gxwf.yml"))
    (connection,) = native["steps"]["6"]["input_connections"]["limit"]

    assert "input_subworkflow_step_id" not in connection


@pytest.mark.parametrize("step_type", ["pause", "pick_value"])
def test_scope_on_other_step_types_is_kept(step_type):
    workflow = load("synthetic-step-input-value-from.gxwf.yml")
    workflow["steps"]["on_connection"] = {
        "type": step_type,
        "in": {"input": "n", "x": {"source": "n", "scope": "step"}},
    }

    native = python_to_workflow(workflow)

    assert native["steps"]["1"]["in"] == {"x": {"scope": "step"}}


@pytest.mark.parametrize("fixture", ["synthetic-step-input-value-from.gxwf.yml", "synthetic-when-step.gxwf.yml"])
def test_workflow_without_scope_gains_none(fixture):
    native = python_to_workflow(load(fixture))

    for converted in (native, from_galaxy_native(native)):
        assert '"scope"' not in json.dumps(converted)
