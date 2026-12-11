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
from gxformat2.lint import lint_format2, lint_ga
from gxformat2.linting import LintContext
from gxformat2.normalized import ensure_format2, ensure_native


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


def _lint_errors_of_tool_step(step: dict[str, Any]) -> list[str]:
    workflow = load("synthetic-step-input-value-from.gxwf.yml")
    workflow["steps"]["on_connection"] = {"tool_id": "gx_int", **step}
    format2_context, native_context = LintContext(), LintContext()
    lint_format2(format2_context, workflow)
    lint_ga(native_context, ensure_native(python_to_workflow(workflow)))
    assert len(native_context.error_messages) == len(format2_context.error_messages)
    return [str(error) for error in format2_context.error_messages]


@pytest.mark.parametrize(
    "when",
    [
        "$(step_inputs.missing)",
        "$(step_inputs['missing'])",
        '$(step_inputs[ "missing" ])',
        "$(step_inputs?.missing)",
        "$(step_inputs?.['missing'])",
        "$(step_inputs ['missing'])",
        "${ return step_inputs\n  .missing; }",
        "$(inputs.parameter > ')'.length && step_inputs.missing)",
        "${ return step_inputs.missing > 1; }",
        "$(!step_inputs.missing)",
    ],
)
def test_step_inputs_reference_spellings_are_checked(when):
    (error,) = _lint_errors_of_tool_step({"in": {"parameter": "n"}, "when": when})
    assert "reads step_inputs.missing" in error


@pytest.mark.parametrize(
    "when",
    [
        "$(my_step_inputs.missing)",
        "$(self.step_inputs.missing)",
        # What a computed name reads is not known before the workflow runs.
        "$(step_inputs[inputs.parameter])",
        "$(Object.keys(step_inputs).length > 0)",
        "$(step_inputs['miss' + 'ing'])",
        "$(step_inputs.hasOwnProperty('parameter'))",
        "${ /* step_inputs.missing */ return true; // step_inputs.missing\n }",
        "$(inputs.parameter == 'step_inputs.missing')",
        # Not in an expression.
        "step_inputs.missing",
        "step_inputs.missing $(true) step_inputs.missing",
    ],
)
def test_what_is_no_step_inputs_reference_is_not_reported(when):
    assert _lint_errors_of_tool_step({"in": {"parameter": "n"}, "when": when}) == []


def test_unknown_name_on_a_tool_step_is_not_reported():
    # Only a tool's definition tells which inputs it has.
    step = {"in": {"paramter": {"source": "n", "valueFrom": "$(inputs.anything)"}}}
    assert _lint_errors_of_tool_step(step) == []


def test_unknown_name_on_a_subworkflow_with_an_unlabelled_input_is_not_reported():
    # Galaxy names an unlabelled input "0:Input parameter", which gxformat2 does not know.
    native = python_to_workflow(load("synthetic-lint-step-input-scope.gxwf.yml"))
    step = next(step for step in native["steps"].values() if step["label"] == "name_unknown")
    step["subworkflow"]["steps"]["0"]["label"] = None
    native_context, format2_context = LintContext(), LintContext()

    lint_ga(native_context, ensure_native(native))
    lint_format2(format2_context, ensure_format2(native))

    for lint_context in (native_context, format2_context):
        assert not [error for error in lint_context.error_messages if "Step name_unknown:" in error]
        assert [error for error in lint_context.error_messages if "Step name_unknown_value_from:" in error]


def _lint_errors_of_subworkflow_step(step: dict[str, Any]) -> list[str]:
    workflow = load("synthetic-step-input-value-from.gxwf.yml")
    workflow["steps"]["subworkflow"] = {**step, "run": workflow["steps"]["subworkflow"]["run"]}
    native = python_to_workflow(workflow)
    native_context, format2_context, exported_context = LintContext(), LintContext(), LintContext()
    lint_format2(format2_context, workflow)
    lint_ga(native_context, ensure_native(native))
    lint_format2(exported_context, ensure_format2(native))
    assert len(format2_context.error_messages) == len(native_context.error_messages)
    assert len(format2_context.error_messages) == len(exported_context.error_messages)
    return [str(error) for error in format2_context.error_messages]


@pytest.mark.parametrize(
    "when",
    [
        "${var i = inputs; return i.run_it;}",
        "${const {run_it} = inputs; return run_it;}",
        "${var k = 'run_it'; return inputs[k];}",
        '$(inputs.hasOwnProperty("run_it"))',
        "${return inputs\n  .run_it;}",
    ],
)
def test_a_name_anywhere_in_when_needs_no_scope(when):
    # Galaxy connects such an input if its name is anywhere in the text of the when.
    assert _lint_errors_of_subworkflow_step({"in": {"inner_int": "n", "run_it": "n"}, "when": when}) == []


@pytest.mark.parametrize(
    "step_in",
    [
        # Galaxy takes the number for the index of the subworkflow's input.
        {"0:Input parameter": "n"},
        # Only a connection or a valueFrom to an unknown name has an effect to lose.
        {"inner_int": "n", "stale": {"default": 1}},
        {"inner_int": {"source": "n", "valueFrom": "$(inputs.hasOwnProperty('inner_int') ? 1 : 2)"}},
    ],
)
def test_names_galaxy_accepts_on_a_subworkflow_step_are_not_reported(step_in):
    assert _lint_errors_of_subworkflow_step({"in": step_in}) == []


def test_native_connection_by_subworkflow_step_id_is_not_reported():
    # Galaxy connects by the id, whatever the name.
    native = python_to_workflow(load("synthetic-step-input-value-from.gxwf.yml"))
    step = native["steps"]["4"]
    step["input_connections"]["old_name"] = step["input_connections"].pop("inner_int")
    step["input_connections"]["no_longer_connected"] = []
    del step["in"]
    lint_context = LintContext()

    lint_ga(lint_context, ensure_native(native))

    assert lint_context.error_messages == []


def test_subworkflow_without_steps_is_reported_once():
    workflow = load("synthetic-step-input-value-from.gxwf.yml")
    workflow["outputs"] = {}
    workflow["steps"]["subworkflow"]["run"] = {"class": "GalaxyWorkflow", "inputs": {}, "outputs": {}, "steps": {}}
    lint_context = LintContext()

    lint_format2(lint_context, workflow)

    assert lint_context.error_messages == ["subworkflow is missing steps or steps are empty"]
