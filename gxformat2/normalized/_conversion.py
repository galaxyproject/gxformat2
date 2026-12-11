"""Unified conversion module: native<->Format2, expansion, and ensure_ entry points.

This module deliberately consolidates three concerns that were previously
split across ``to_format2``, ``to_native``, and ``normalized/_expanded``:

1. **Conversion** — native Galaxy (.ga) <-> Format2 (YAML) transforms.
2. **Expansion** — resolving external ``@import``, URL, and TRS references
   in step ``run`` / ``subworkflow`` fields.
3. **ensure_ entry points** — polymorphic helpers that accept *any*
   workflow representation and return the desired typed model.

These three concerns are tightly coupled: expansion needs conversion for
cross-format subworkflows (e.g. a Format2 workflow that ``run:`` references
a native .ga URL must convert it before inlining).  Conversion needs
expansion for the ``expand=True`` path.  When they lived in separate
modules, this created circular imports between ``to_format2 -> _expanded
-> to_format2`` and ``to_native -> _expanded -> to_native``, which required
ugly lazy imports.  Merging into one module eliminates the cycle entirely
and makes the call graph explicit.
"""

from __future__ import annotations

import json
import logging
import os
import uuid as uuid_mod
from collections.abc import Callable, Collection
from enum import Enum
from pathlib import Path
from typing import Any, Literal, overload, TypedDict, TypeVar

from pydantic import Field

from .._comment_helpers import flatten_comment_data, unflatten_comment_data
from .._labels import Labels, unlabeled_node_id
from ..options import (
    ConversionOptions,
    default_url_resolver,
    MAX_EXPANSION_DEPTH,
)
from ..schema._input_parameter import (
    input_parameter_class,
    INPUT_TYPES,
    input_types_declaring,
)
from ..schema.gxformat2 import (
    BasedOnWork,
    BaseInputParameter,
    CreatorOrganization,
    CreatorPerson,
    FrameComment,
    FreehandComment,
    GalaxyWorkflow,
    LinkMergeMethod,
    LoopInput,
    LoopOutputMethod,
    MarkdownComment,
    PickValueMethod,
    Report,
)
from ..schema.gxformat2 import StepPosition as Format2StepPosition
from ..schema.gxformat2 import (
    TextComment,
)
from ..schema.gxformat2 import ToolShedRepository as Format2ToolShedRepository
from ..schema.gxformat2 import (
    WorkflowCollectionParameter,
    WorkflowDataParameter,
    WorkflowInputParameter,
    WorkflowOutputParameter,
    WorkflowStepInput,
    WorkflowStepOutput,
    WorkflowStepType,
)
from ..schema.gxformat2_strict import GalaxyWorkflow as StrictGalaxyWorkflow
from ..schema.native import BasedOnWork as NativeBasedOnWork
from ..schema.native import CreatorOrganization as NativeCreatorOrganization
from ..schema.native import CreatorPerson as NativeCreatorPerson
from ..schema.native import (
    NativeGalaxyWorkflow,
    NativeInputConnection,
    NativeLoop,
    NativeLoopInput,
    NativeLoopLinkMerge,
    NativeLoopOutputMethod,
    NativeLoopPickValue,
    NativePostJobAction,
    NativeReport,
    NativeStepInput,
    NativeStepType,
    NativeWorkflowOutput,
)
from ..schema.native import StepPosition as NativeStepPosition
from ..schema.native import (
    ToolShedRepository,
)
from ..schema.native_strict import NativeGalaxyWorkflow as StrictNativeGalaxyWorkflow
from ..yaml import ordered_load_path
from ._format2 import (
    GalaxyUserToolStub,
    ImportReference,
    NATIVE_LOOP_RULE_SPELLINGS,
    normalized_format2,
    NormalizedFormat2,
    NormalizedWorkflowStep,
    resolve_source_reference,
    unknown_loop_rule_key,
)
from ._native import (
    normalized_native,
    NormalizedNativeStep,
    NormalizedNativeWorkflow,
)

log = logging.getLogger(__name__)


def _validate_format2_output(result: NormalizedFormat2) -> None:
    """Validate conversion output against the strict Format2 schema."""
    StrictGalaxyWorkflow.model_validate(result.to_dict())


def _validate_native_output(result: NormalizedNativeWorkflow) -> None:
    """Validate conversion output against the strict native schema."""
    StrictNativeGalaxyWorkflow.model_validate(result.to_dict())


# --- Expanded model definitions ---


class ExpandedWorkflowStep(NormalizedWorkflowStep):
    """Format2 step with run fully resolved.

    Inline tool stubs (``GalaxyUserToolStub``) pass through expansion unchanged
    -- they're already self-contained and have no references to resolve.
    """

    run: ExpandedFormat2 | GalaxyUserToolStub | None = Field(
        default=None,
        description="Resolved subworkflow, inline tool stub, or absent.",
    )


class ExpandedFormat2(NormalizedFormat2):
    """Format2 workflow with all references expanded."""

    steps: list[ExpandedWorkflowStep] = Field(default_factory=list)  # type: ignore[assignment]


class ExpandedNativeStep(NormalizedNativeStep):
    """Native step with subworkflow references resolved."""

    subworkflow: ExpandedNativeWorkflow | None = Field(default=None)


class ExpandedNativeWorkflow(NormalizedNativeWorkflow):
    """Native workflow with all subworkflow references resolved."""

    steps: dict[str, ExpandedNativeStep] = Field(default_factory=dict)  # type: ignore[assignment]


ExpandedWorkflowStep.model_rebuild()
ExpandedFormat2.model_rebuild()
ExpandedNativeStep.model_rebuild()
ExpandedNativeWorkflow.model_rebuild()


# --- Expansion context and helpers ---


class _ExpansionContext:
    """Internal context for tracking cycle detection during expansion."""

    def __init__(self, options: ConversionOptions, resolving_urls: frozenset[str] = frozenset()):
        self.options = options
        self._resolving_urls = resolving_urls
        self._resolver = options.url_resolver or default_url_resolver

    def resolve_url(self, url: str) -> dict[str, Any]:
        if url in self._resolving_urls:
            raise ValueError(f"Circular subworkflow reference: {url}")
        if len(self._resolving_urls) >= MAX_EXPANSION_DEPTH:
            raise ValueError(f"Max expansion depth ({MAX_EXPANSION_DEPTH}) exceeded")
        return self._resolver(url)

    def resolve_import(self, path: str) -> dict[str, Any]:
        if self.options.workflow_directory is None:
            raise ValueError(f"Cannot resolve @import '{path}' without workflow_directory")
        full_path = os.path.join(self.options.workflow_directory, path)
        return ordered_load_path(full_path)

    def child(self, url: str) -> _ExpansionContext:
        return _ExpansionContext(self.options, self._resolving_urls | {url})


def _resolve_run_reference(ref: str, ctx: _ExpansionContext) -> dict[str, Any]:
    """Resolve a run reference (URL or file path) to a workflow dict."""
    if "://" in ref:
        return ctx.resolve_url(ref)
    return ctx.resolve_import(ref)


def _is_resolvable_url(content_id: str) -> bool:
    """Check if a content_id is a URL that can be fetched."""
    return content_id.startswith(("http://", "https://", "base64://"))


def _ensure_format2(resolved: dict[str, Any], options: ConversionOptions) -> NormalizedFormat2:
    """Convert a fetched workflow dict to NormalizedFormat2, handling cross-format."""
    if resolved.get("a_galaxy_workflow") == "true":
        return to_format2(resolved, options=options, expand=False)
    return normalized_format2(resolved, strict_structure=options.strict_structure)


def _ensure_native(resolved: dict[str, Any], options: ConversionOptions) -> NormalizedNativeWorkflow:
    """Convert a fetched workflow dict to NormalizedNativeWorkflow, handling cross-format."""
    if resolved.get("a_galaxy_workflow") == "true":
        return normalized_native(resolved, strict_structure=options.strict_structure)
    return to_native(resolved, options=options, expand=False)


# --- ensure_ entry points ---


@overload
def ensure_format2(
    workflow: dict[str, Any] | str | Path | os.PathLike[str] | NativeGalaxyWorkflow | NormalizedNativeWorkflow,
    options: ConversionOptions,
    expand: Literal[True],
) -> ExpandedFormat2: ...


@overload
def ensure_format2(
    workflow: dict[str, Any] | str | Path | os.PathLike[str] | NativeGalaxyWorkflow | NormalizedNativeWorkflow,
    options: ConversionOptions | None = None,
    expand: Literal[False] = False,
) -> NormalizedFormat2: ...


@overload
def ensure_format2(
    workflow: GalaxyWorkflow | NormalizedFormat2,
    options: ConversionOptions,
    expand: Literal[True],
) -> ExpandedFormat2: ...


@overload
def ensure_format2(
    workflow: GalaxyWorkflow | NormalizedFormat2,
    options: ConversionOptions | None = None,
    expand: Literal[False] = False,
) -> NormalizedFormat2: ...


@overload
def ensure_format2(
    workflow: (
        dict[str, Any]
        | str
        | Path
        | os.PathLike[str]
        | NativeGalaxyWorkflow
        | NormalizedNativeWorkflow
        | GalaxyWorkflow
        | NormalizedFormat2
    ),
    options: ConversionOptions | None = ...,
    expand: bool = ...,
) -> NormalizedFormat2 | ExpandedFormat2: ...


def ensure_format2(
    workflow: (
        dict[str, Any]
        | str
        | Path
        | os.PathLike[str]
        | NativeGalaxyWorkflow
        | NormalizedNativeWorkflow
        | GalaxyWorkflow
        | NormalizedFormat2
    ),
    options: ConversionOptions | None = None,
    expand: bool = False,
) -> NormalizedFormat2 | ExpandedFormat2:
    """Ensure a workflow is returned as Format2 typed models.

    Accepts native or Format2 inputs (raw dict/path or typed models),
    normalizing/converting as needed, and optionally expanding refs.
    """
    options = options or ConversionOptions()

    # Resolve paths early so dict-level detection works uniformly
    if isinstance(workflow, (str, Path, os.PathLike)):
        workflow = ordered_load_path(str(workflow))

    if isinstance(workflow, NormalizedFormat2):
        result = workflow
    elif isinstance(workflow, GalaxyWorkflow):
        result = normalized_format2(workflow, strict_structure=options.strict_structure)
    elif isinstance(workflow, (NativeGalaxyWorkflow, NormalizedNativeWorkflow)) or (
        isinstance(workflow, dict) and workflow.get("a_galaxy_workflow") == "true"
    ):
        result = to_format2(workflow, options=options, expand=False)
    else:
        result = normalized_format2(workflow, strict_structure=options.strict_structure)

    if options.strict_structure:
        _validate_format2_output(result)

    if expand:
        return expanded_format2(result, options)
    return result


@overload
def ensure_native(
    workflow: dict[str, Any] | str | Path | os.PathLike[str] | NormalizedFormat2 | GalaxyWorkflow,
    options: ConversionOptions,
    expand: Literal[True],
) -> ExpandedNativeWorkflow: ...


@overload
def ensure_native(
    workflow: dict[str, Any] | str | Path | os.PathLike[str] | NormalizedFormat2 | GalaxyWorkflow,
    options: ConversionOptions | None = None,
    expand: Literal[False] = False,
) -> NormalizedNativeWorkflow: ...


@overload
def ensure_native(
    workflow: NativeGalaxyWorkflow | NormalizedNativeWorkflow,
    options: ConversionOptions,
    expand: Literal[True],
) -> ExpandedNativeWorkflow: ...


@overload
def ensure_native(
    workflow: NativeGalaxyWorkflow | NormalizedNativeWorkflow,
    options: ConversionOptions | None = None,
    expand: Literal[False] = False,
) -> NormalizedNativeWorkflow: ...


def ensure_native(
    workflow: (
        dict[str, Any]
        | str
        | Path
        | os.PathLike[str]
        | NormalizedFormat2
        | GalaxyWorkflow
        | NativeGalaxyWorkflow
        | NormalizedNativeWorkflow
    ),
    options: ConversionOptions | None = None,
    expand: bool = False,
) -> NormalizedNativeWorkflow | ExpandedNativeWorkflow:
    """Ensure a workflow is returned as native typed models.

    Accepts native or Format2 inputs (raw dict/path or typed models),
    normalizing/converting as needed, and optionally expanding refs.
    """
    options = options or ConversionOptions()

    if isinstance(workflow, NormalizedNativeWorkflow):
        result = workflow
    elif isinstance(workflow, NativeGalaxyWorkflow):
        result = normalized_native(workflow, strict_structure=options.strict_structure)
    elif isinstance(workflow, (NormalizedFormat2, GalaxyWorkflow)):
        result = to_native(workflow, options=options, expand=False)
    elif isinstance(workflow, dict) and workflow.get("a_galaxy_workflow") == "true":
        result = normalized_native(workflow, strict_structure=options.strict_structure)
    elif isinstance(workflow, dict) and workflow.get("class") == "GalaxyWorkflow":
        result = to_native(workflow, options=options, expand=False)
    else:
        # str or Path — could be either format, try native first
        loaded = ordered_load_path(str(workflow)) if isinstance(workflow, (str, Path)) else workflow
        if isinstance(loaded, dict) and loaded.get("a_galaxy_workflow") == "true":
            result = normalized_native(loaded, strict_structure=options.strict_structure)
        else:
            result = to_native(loaded, options=options, expand=False)

    if options.strict_structure:
        _validate_native_output(result)

    if expand:
        return expanded_native(result, options)
    return result


# --- Format2 conversion (native -> format2) ---


INPUT_STEP_TYPES = ("data_input", "data_collection_input", "parameter_input")


def native_input_to_format2_type(step: dict, tool_state: dict) -> str | list[str]:
    """Return a Format2 input type ('type') from a native input step dictionary."""
    module_type = step.get("type")
    if module_type == "data_collection_input":
        format2_type = "collection"
    elif module_type == "data_input":
        format2_type = "data"
    elif module_type == "parameter_input":
        native_type = tool_state.get("parameter_type", "")
        format2_type = native_type
        if native_type == "integer":
            format2_type = "int"
        elif native_type == "text":
            format2_type = "string"
        if tool_state.get("multiple", False):
            return [format2_type]
    return format2_type


def _convert_position(position: NativeStepPosition | None) -> Format2StepPosition | None:
    if position is None:
        return None
    return Format2StepPosition(left=position.left, top=position.top)


def _convert_tool_shed_repo_to_format2(repo) -> Format2ToolShedRepository | None:
    if repo is None:
        return None
    return Format2ToolShedRepository(
        name=repo.name,
        changeset_revision=repo.changeset_revision,
        owner=repo.owner,
        tool_shed=repo.tool_shed,
    )


@overload
def to_format2(
    workflow: dict[str, Any] | str | Path | os.PathLike[str] | NativeGalaxyWorkflow | NormalizedNativeWorkflow,
    options: ConversionOptions,
    expand: Literal[True],
) -> ExpandedFormat2: ...


@overload
def to_format2(
    workflow: dict[str, Any] | str | Path | os.PathLike[str] | NativeGalaxyWorkflow | NormalizedNativeWorkflow,
    options: ConversionOptions | None = None,
    expand: Literal[False] = False,
) -> NormalizedFormat2: ...


def to_format2(
    workflow: dict[str, Any] | str | Path | os.PathLike[str] | NativeGalaxyWorkflow | NormalizedNativeWorkflow,
    options: ConversionOptions | None = None,
    expand: bool = False,
) -> NormalizedFormat2 | ExpandedFormat2:
    """Convert a native Galaxy workflow to Format2.

    Returns :class:`NormalizedFormat2` by default, or
    :class:`ExpandedFormat2` when ``expand=True``.
    """
    options = options or ConversionOptions()
    if not isinstance(workflow, NormalizedNativeWorkflow):
        workflow = normalized_native(workflow, strict_structure=options.strict_structure)

    result = _build_format2_workflow(workflow, options)

    if options.strict_structure:
        _validate_format2_output(result)

    if expand:
        return expanded_format2(result, options)
    return result


def _build_format2_workflow(
    wf: NormalizedNativeWorkflow,
    options: ConversionOptions,
) -> NormalizedFormat2:
    compact = options.compact

    # Build label map for source references
    label_map: dict[str, str] = {}
    for key, step in wf.steps.items():
        label_map[key] = unlabeled_node_id(step.label, step.id, step.type_ in INPUT_STEP_TYPES)

    # Separate inputs from non-input steps
    input_params: list[BaseInputParameter] = []
    fmt2_steps: list[NormalizedWorkflowStep] = []
    labels = Labels()

    # Build workflow outputs from step workflow_outputs
    output_params: list[WorkflowOutputParameter] = []
    for step in wf.steps.values():
        for workflow_output in step.workflow_outputs:
            source = _to_source(workflow_output.output_name, label_map, step.id)
            output_id = labels.ensure_new_output_label(workflow_output.label)
            output_params.append(
                WorkflowOutputParameter(
                    id=output_id,
                    outputSource=source,
                )
            )

    for step in wf.steps.values():
        if step.type_ in INPUT_STEP_TYPES:
            if step.loop is not None:
                raise ValueError(
                    f"Step {step.label or step.id}: a workflow input has a loop, which Format2 cannot hold"
                )
            input_params.append(_build_input_param(step))
        else:
            fmt2_steps.append(_build_format2_step(step, label_map, options))

    # Replace anonymous subworkflow output references.  Native workflow_outputs
    # use "inner_step_id:output_name" for subworkflow outputs, but the Format2
    # subworkflow has its own output IDs.  Rewrite outputSource to use the
    # subworkflow's Format2 output ID instead of the raw native name.
    _replace_anonymous_output_references(output_params, fmt2_steps)

    # Convert comments
    comments = _build_format2_comments(wf, label_map, compact)

    return NormalizedFormat2(
        label=wf.name,
        doc=wf.annotation or None,
        inputs=input_params,
        outputs=output_params,
        steps=fmt2_steps,
        comments=comments,
        report=Report(markdown=wf.report.markdown) if wf.report else None,
        tags=wf.tags,
        creator=_convert_creators(wf.creator),
        is_based_on=_convert_based_on(wf.is_based_on),
        license=wf.license,
        release=wf.release,
        uuid=wf.uuid,
    )


_REGEX_VALIDATOR_TYPES = input_types_declaring("validators")


def _native_text_validator_to_format2(validator: dict[str, Any]) -> dict[str, Any] | None:
    if validator.get("type") != "regex":
        return None
    format2_validator = {"type": "regex", "expression": validator["expression"]}
    if validator.get("message") is not None:
        format2_validator["message"] = validator["message"]
    if validator.get("negate"):
        format2_validator["negate"] = True
    return format2_validator


def _build_input_param(step: NormalizedNativeStep) -> BaseInputParameter:
    step_id = unlabeled_node_id(step.label, step.id, is_input=True)
    tool_state = step.tool_state
    input_type = native_input_to_format2_type({"type": step.type_}, tool_state)

    kwargs: dict[str, Any] = {"id": step_id, "type_": input_type}

    for key in (
        "collection_type",
        "optional",
        "format",
        "default",
        "restrictions",
        "suggestions",
        "restrictOnConnections",
        "fields",
        "column_definitions",
    ):
        if key in tool_state:
            if key == "format":
                fmt = tool_state[key]
                kwargs["format"] = [fmt] if isinstance(fmt, str) else fmt
            else:
                kwargs[key] = tool_state[key]

    if input_type in ("int", "float"):
        for validator in tool_state.get("validators") or []:
            if validator.get("type") == "in_range" and not validator.get("negate", False):
                for bound in ("min", "max"):
                    if validator.get(bound) is not None:
                        kwargs[bound] = validator[bound]
                break
    elif input_type == ["string"] or (isinstance(input_type, str) and input_type in _REGEX_VALIDATOR_TYPES):
        text_validators = [_native_text_validator_to_format2(v) for v in tool_state.get("validators") or []]
        text_validators = [v for v in text_validators if v is not None]
        if text_validators:
            kwargs["validators"] = text_validators

    if step.annotation:
        kwargs["doc"] = step.annotation
    if step.position:
        kwargs["position"] = _convert_position(step.position)

    # Use the specific discriminated type when possible; fall back to
    # WorkflowInputParameter for list types (multiple inputs) since the
    # specific classes only accept scalar Literal type_ values.
    if isinstance(input_type, list):
        return WorkflowInputParameter(**kwargs)
    return input_parameter_class(input_type)(**kwargs)


def _build_format2_step(
    step: NormalizedNativeStep,
    label_map: dict[str, str],
    options: ConversionOptions,
) -> NormalizedWorkflowStep:
    compact = options.compact
    module_type = step.type_

    if module_type == "tool":
        return _build_tool_format2_step(step, label_map, options)
    elif module_type == "subworkflow":
        return _build_subworkflow_format2_step(step, label_map, options)
    elif module_type == "pause":
        return _build_pause_format2_step(step, label_map, compact)
    elif module_type == "pick_value":
        return _build_pick_value_format2_step(step, label_map, compact, options)
    else:
        raise NotImplementedError(f"Unhandled module type {module_type}")


def _build_tool_format2_step(
    step: NormalizedNativeStep,
    label_map: dict[str, str],
    options: ConversionOptions,
) -> NormalizedWorkflowStep:
    # User-defined tool
    if step.tool_representation and step.tool_representation.get("class") == "GalaxyUserTool":
        return _build_user_tool_format2_step(step, label_map, options.compact)

    in_list = _build_format2_step_inputs(step, label_map)
    out_list, remaining_pjas = _build_format2_step_outputs(step)

    # Handle tool state
    state: dict[str, Any] | None = None
    tool_state: dict[str, Any] | None = None

    converted_state = None
    if options.state_encode_to_format2 is not None:
        try:
            step_dict = step.model_dump(by_alias=True, exclude_none=True)
            converted_state = options.state_encode_to_format2(step_dict)
        except Exception:
            log.warning("state_encode_to_format2 failed for %s, falling back", step.tool_id, exc_info=True)

    if converted_state is not None:
        state = converted_state
    else:
        tool_state = _passthrough_tool_state(step)

    raw_label = step.label or label_map.get(str(step.id))
    step_id = raw_label or str(step.id)
    display_label = None if (raw_label and Labels.is_unlabeled(raw_label)) else raw_label

    return NormalizedWorkflowStep(
        id=step_id,
        label=display_label,
        doc=step.annotation or None,
        tool_id=step.tool_id,
        tool_version=step.tool_version,
        tool_shed_repository=_convert_tool_shed_repo_to_format2(step.tool_shed_repository),
        state=state,
        tool_state=tool_state,
        in_=in_list,
        out=out_list,
        post_job_actions=remaining_pjas,
        position=_convert_position(step.position) if not options.compact else None,
        when=step.when,
        **_loop_to_format2(step.loop, step.label or str(step.id)),
        uuid=step.uuid,
        errors=step.errors,
    )


def _passthrough_tool_state(step: NormalizedNativeStep) -> dict[str, Any]:
    ts = dict(step.tool_state)
    ts.pop("__page__", None)
    ts.pop("__rerun_remap_job_id__", None)
    return ts


# state_encode_to_format2 resolves tools by tool_id, which a user-defined tool
# step doesn't have, so its tool_state always passes through verbatim.
def _build_user_tool_format2_step(
    step: NormalizedNativeStep,
    label_map: dict[str, str],
    compact: bool,
) -> NormalizedWorkflowStep:
    in_list = _build_format2_step_inputs(step, label_map)
    out_list, remaining_pjas = _build_format2_step_outputs(step)
    raw_label = step.label or label_map.get(str(step.id))
    step_id = raw_label or str(step.id)

    return NormalizedWorkflowStep(
        id=step_id,
        label=raw_label,
        doc=step.annotation or None,
        run=GalaxyUserToolStub.model_validate(step.tool_representation) if step.tool_representation else None,
        tool_state=_passthrough_tool_state(step) or None,
        in_=in_list,
        out=out_list,
        post_job_actions=remaining_pjas,
        position=_convert_position(step.position) if not compact else None,
        when=step.when,
        **_loop_to_format2(step.loop, step.label or str(step.id)),
        uuid=step.uuid,
        errors=step.errors,
    )


def _build_subworkflow_format2_step(
    step: NormalizedNativeStep,
    label_map: dict[str, str],
    options: ConversionOptions,
) -> NormalizedWorkflowStep:
    in_list = _build_format2_step_inputs(step, label_map)
    out_list, remaining_pjas = _build_format2_step_outputs(step)

    run: NormalizedFormat2 | str | None = None
    content_source = step.content_source
    if content_source in ("url", "trs_url") and step.content_id:
        run = step.content_id
    elif step.subworkflow is not None:
        run = _build_format2_workflow(step.subworkflow, options)
    elif step.content_id:
        run = step.content_id

    raw_label = step.label or label_map.get(str(step.id))
    step_id = raw_label or str(step.id)
    display_label = None if (raw_label and Labels.is_unlabeled(raw_label)) else raw_label

    return NormalizedWorkflowStep(
        id=step_id,
        label=display_label,
        doc=step.annotation or None,
        run=run,
        in_=in_list,
        out=out_list,
        post_job_actions=remaining_pjas,
        position=_convert_position(step.position) if not options.compact else None,
        when=step.when,
        **_loop_to_format2(step.loop, step.label or str(step.id)),
        uuid=step.uuid,
    )


_EnumT = TypeVar("_EnumT", bound=Enum)


def _convert_enum(target: type[_EnumT], value: Enum | None) -> _EnumT | None:
    """Convert between the Format2 and native enums of a loop field, which share their values."""
    return None if value is None else target(value.value)


def _loop_to_format2(loop: NativeLoop | None, step_name: str) -> dict[str, Any]:
    """Build the Format2 ``loop`` and ``outputMethod`` step fields of a native ``loop``.

    ``outputMethod`` is left out for ``last_iteration``, the default, which Galaxy
    stores explicitly; converting back then gives a loop without ``output_method``,
    which Galaxy reads as ``last_iteration``. An unknown key in a loop rule, kept by
    the lax native model, raises rather than vanish from the rule.
    """
    if loop is None:
        return {}
    for input_id, rule in loop.inputs.items():
        for key in rule.model_extra or {}:
            raise ValueError(
                unknown_loop_rule_key(
                    f"Step {step_name}: loop input '{input_id}'",
                    key,
                    NativeLoopInput.model_fields,
                    {format2: native for native, format2 in NATIVE_LOOP_RULE_SPELLINGS.items()},
                    "the native format",
                )
            )
    rules = [
        LoopInput(
            id=input_id,
            outputSource=rule.output_source,
            linkMerge=_convert_enum(LinkMergeMethod, rule.link_merge),
            pickValue=_convert_enum(PickValueMethod, rule.pick_value),
            default=rule.default,
            valueFrom=rule.value_from,
        )
        for input_id, rule in loop.inputs.items()
    ]
    output_method = _convert_enum(LoopOutputMethod, loop.output_method)
    if output_method == LoopOutputMethod.last_iteration:
        output_method = None
    return {"loop": rules, "outputMethod": output_method}


def _build_pause_format2_step(
    step: NormalizedNativeStep,
    label_map: dict[str, str],
    compact: bool,
) -> NormalizedWorkflowStep:
    in_list = _build_format2_step_inputs(step, label_map)
    raw_label = step.label or label_map.get(str(step.id))
    step_id = raw_label or str(step.id)
    display_label = None if (raw_label and Labels.is_unlabeled(raw_label)) else raw_label

    return NormalizedWorkflowStep(
        id=step_id,
        label=display_label,
        doc=step.annotation or None,
        type_=WorkflowStepType.pause,
        in_=in_list,
        position=_convert_position(step.position) if not compact else None,
        **_loop_to_format2(step.loop, step.label or str(step.id)),
    )


def _build_pick_value_format2_step(
    step: NormalizedNativeStep,
    label_map: dict[str, str],
    compact: bool,
    options: ConversionOptions,
) -> NormalizedWorkflowStep:
    in_list = _build_format2_step_inputs(step, label_map)
    out_list, remaining_pjas = _build_format2_step_outputs(step)

    state: dict[str, Any] | None = None
    tool_state = step.tool_state
    if "mode" in tool_state:
        state = {"mode": tool_state["mode"]}

    raw_label = step.label or label_map.get(str(step.id))
    step_id = raw_label or str(step.id)
    display_label = None if (raw_label and Labels.is_unlabeled(raw_label)) else raw_label

    return NormalizedWorkflowStep(
        id=step_id,
        label=display_label,
        doc=step.annotation or None,
        type_=WorkflowStepType.pick_value,
        state=state,
        in_=in_list,
        out=out_list,
        post_job_actions=remaining_pjas,
        position=_convert_position(step.position) if not compact else None,
        **_loop_to_format2(step.loop, step.label or str(step.id)),
    )


def _build_format2_step_inputs(
    step: NormalizedNativeStep,
    label_map: dict[str, str],
) -> list[WorkflowStepInput]:
    """Convert native input_connections and ``in`` entries to Format2 step inputs."""
    in_list: list[WorkflowStepInput] = []
    # Preserve existing 'in' defaults, value_from expressions and scopes
    defaults: dict[str, Any] = {}
    value_froms: dict[str, Any] = {}
    scopes: dict[str, Any] = {}
    if step.in_:
        for key, value in step.in_.items():
            if isinstance(value, dict) and "default" in value:
                defaults[key] = value["default"]
            if isinstance(value, dict) and value.get("value_from") is not None:
                value_froms[key] = value["value_from"]
            if isinstance(value, dict) and value.get("scope") is not None:
                scopes[key] = value["scope"]

    for input_name, input_defs in step.input_connections.items():
        if not isinstance(input_defs, list):
            input_defs = [input_defs]
        sources: list[str] = []
        for input_def in input_defs:
            source = _to_source(input_def.output_name, label_map, input_def.id)
            sources.append(source)

        actual_name = "$step" if input_name == "__NO_INPUT_OUTPUT_NAME__" else input_name
        if actual_name == "$step" and sources:
            # Strip /__NO_INPUT_OUTPUT_NAME__ suffix
            sources = [
                s.rsplit("/__NO_INPUT_OUTPUT_NAME__", 1)[0] if "/__NO_INPUT_OUTPUT_NAME__" in s else s for s in sources
            ]

        source_val: str | list[str] = sources[0] if len(sources) == 1 else sources
        default = defaults.pop(actual_name, None)
        in_list.append(
            WorkflowStepInput(
                id=actual_name,
                source=source_val,
                default=default,
                valueFrom=value_froms.pop(actual_name, None),
                scope=scopes.pop(actual_name, None),
            )
        )

    # Add remaining entries without connections, in ``in`` order
    for key in step.in_ or {}:
        if key in defaults or key in value_froms or key in scopes:
            in_list.append(
                WorkflowStepInput(
                    id=key, default=defaults.get(key), valueFrom=value_froms.get(key), scope=scopes.get(key)
                )
            )

    return in_list


def _build_format2_step_outputs(
    step: NormalizedNativeStep,
) -> tuple[list[WorkflowStepOutput], dict[str, NativePostJobAction] | None]:
    """Convert native post_job_actions to Format2 step outputs.

    Returns ``(out_list, remaining_pjas)``: PJAs with a known ``out:``
    shorthand are folded into output entries; everything else (including
    actions like ``ValidateOutputsAction`` that have no output_name) is
    returned as-is for the caller to surface on the Format2 step's
    ``post_job_actions:`` field.
    """
    if not step.post_job_actions:
        return [], None

    outputs_by_name: dict[str, dict[str, Any]] = {}
    remaining_pjas: dict[str, NativePostJobAction] = {}

    for pja_key, pja in step.post_job_actions.items():
        action_type = pja.action_type
        output_name = pja.output_name
        action_args = pja.action_arguments or {}

        handled = True
        if output_name is not None:
            output_dict = outputs_by_name.setdefault(output_name, {})
            if action_type == "RenameDatasetAction":
                output_dict["rename"] = action_args["newname"]
            elif action_type == "HideDatasetAction":
                output_dict["hide"] = True
            elif action_type == "DeleteIntermediatesAction":
                output_dict["delete_intermediate_datasets"] = True
            elif action_type == "ChangeDatatypeAction":
                output_dict["change_datatype"] = action_args["newtype"]
            elif action_type == "TagDatasetAction":
                output_dict["add_tags"] = action_args["tags"].split(",")
            elif action_type == "RemoveTagDatasetAction":
                output_dict["remove_tags"] = action_args["tags"].split(",")
            elif action_type == "ColumnSetAction":
                if action_args:
                    output_dict["set_columns"] = action_args
            else:
                handled = False
                if not output_dict:
                    del outputs_by_name[output_name]
        else:
            handled = False

        if not handled:
            remaining_pjas[pja_key] = pja

    result: list[WorkflowStepOutput] = []
    for name, props in outputs_by_name.items():
        result.append(WorkflowStepOutput(id=name, **props))

    return result, (remaining_pjas or None)


def _to_source(output_name: str, label_map: dict[str, str], step_id: int) -> str:
    output_label = label_map.get(str(step_id)) or str(step_id)
    if output_name == "output":
        return output_label
    return f"{output_label}/{output_name}"


def _replace_anonymous_output_references(
    output_params: list[WorkflowOutputParameter],
    fmt2_steps: list[NormalizedWorkflowStep],
) -> None:
    """Rewrite outputSource refs that use native ``inner_step_id:output_name`` syntax.

    Native Galaxy encodes subworkflow outputs as ``"2:text_param"`` meaning
    "output ``text_param`` from inner step 2".  The Format2 subworkflow has its
    own output IDs (e.g. ``_anonymous_output_2``) with ``outputSource`` pointing
    to that inner step.  This function finds those matches and rewrites the
    parent's ``outputSource`` to use the subworkflow's Format2 output ID.
    """
    runs_by_label: dict[str, NormalizedFormat2] = {}
    for step in fmt2_steps:
        label = step.label or step.id
        if isinstance(step.run, NormalizedFormat2):
            runs_by_label[label] = step.run

    for out in output_params:
        source = out.outputSource
        if not source or "/" not in source:
            continue
        step_label, output_name = source.split("/", 1)
        if ":" not in output_name:
            continue
        # output_name is "inner_step_id:inner_output_name" (native convention)
        inner_step_id, inner_output_name = output_name.split(":", 1)
        subworkflow = runs_by_label.get(step_label)
        if subworkflow is None:
            continue
        # The subworkflow's Format2 inner step label for native step ID N
        # is either the original label or "_unlabeled_step_N".  Build the
        # expected outputSource suffix to match against.
        target_suffix = f"/{inner_output_name}"
        for sub_out in subworkflow.outputs:
            sub_src = sub_out.outputSource
            if sub_src and sub_src.endswith(target_suffix):
                # Verify the step part refers to the right inner step
                sub_step_ref = sub_src[: -len(target_suffix)]
                if sub_step_ref == inner_step_id or sub_step_ref.endswith(inner_step_id):
                    out.outputSource = f"{step_label}/{sub_out.id}"
                    break


_CREATOR_CLASS_MAP: dict[str, type[CreatorPerson | CreatorOrganization]] = {
    "Person": CreatorPerson,
    "Organization": CreatorOrganization,
}


def _convert_creators(
    native_creators: list | None,
) -> list[CreatorPerson | CreatorOrganization] | None:
    if not native_creators:
        return None
    result: list[CreatorPerson | CreatorOrganization] = []
    for c in native_creators:
        d = c.model_dump(by_alias=True, exclude_none=True) if hasattr(c, "model_dump") else c
        cls = _CREATOR_CLASS_MAP.get(d.get("class", ""), CreatorPerson)
        result.append(cls.model_validate(d))
    return result


def _convert_based_on(native_works: list[NativeBasedOnWork] | None) -> list[BasedOnWork] | None:
    # Nested creators re-validate into the Format2 creator classes via their ``class``.
    if not native_works:
        return None
    return [BasedOnWork.model_validate(w.model_dump(by_alias=True, exclude_none=True)) for w in native_works]


_COMMENT_TYPE_MAP: dict[str, type[TextComment | MarkdownComment | FrameComment | FreehandComment]] = {
    "text": TextComment,
    "markdown": MarkdownComment,
    "frame": FrameComment,
    "freehand": FreehandComment,
}


def _build_format2_comments(
    wf: NormalizedNativeWorkflow,
    label_map: dict[str, str],
    compact: bool,
) -> list[TextComment | MarkdownComment | FrameComment | FreehandComment]:
    if not wf.comments:
        return []

    native_comments = [c.model_dump(by_alias=True, exclude_none=True) for c in wf.comments]

    comment_label_map: dict[int, str] = {}
    for i, native_comment in enumerate(native_comments):
        label = native_comment.get("label")
        if label:
            comment_label_map[i] = label

    result: list[TextComment | MarkdownComment | FrameComment | FreehandComment] = []
    for native_comment in native_comments:
        fmt2_dict = flatten_comment_data(native_comment)

        if compact:
            fmt2_dict.pop("position", None)
            fmt2_dict.pop("size", None)

        if fmt2_dict.get("type") == "frame":
            if "contains_steps" in fmt2_dict:
                fmt2_dict["contains_steps"] = [label_map.get(str(idx)) or idx for idx in fmt2_dict["contains_steps"]]
            if "contains_comments" in fmt2_dict:
                fmt2_dict["contains_comments"] = [
                    comment_label_map.get(idx, idx) for idx in fmt2_dict["contains_comments"]
                ]

        comment_type = fmt2_dict.get("type", "text")
        model_class = _COMMENT_TYPE_MAP.get(comment_type, TextComment)
        result.append(model_class.model_validate(fmt2_dict))

    return result


# --- Native conversion (format2 -> native) ---


class _PJADef(TypedDict):
    action_class: str
    default: Any
    arguments: Callable[..., dict[str, Any]]


POST_JOB_ACTIONS: dict[str, _PJADef] = {
    "hide": {
        "action_class": "HideDatasetAction",
        "default": False,
        "arguments": lambda x: {},
    },
    "rename": {
        "action_class": "RenameDatasetAction",
        "default": {},
        "arguments": lambda x: {"newname": x},
    },
    "delete_intermediate_datasets": {
        "action_class": "DeleteIntermediatesAction",
        "default": False,
        "arguments": lambda x: {},
    },
    "change_datatype": {
        "action_class": "ChangeDatatypeAction",
        "default": {},
        "arguments": lambda x: {"newtype": x},
    },
    "set_columns": {
        "action_class": "ColumnSetAction",
        "default": {},
        "arguments": lambda x: x,
    },
    "add_tags": {
        "action_class": "TagDatasetAction",
        "default": [],
        "arguments": lambda x: {"tags": ",".join(x)},
    },
    "remove_tags": {
        "action_class": "RemoveTagDatasetAction",
        "default": [],
        "arguments": lambda x: {"tags": ",".join(x)},
    },
}


@overload
def to_native(
    workflow: dict[str, Any] | str | Path | os.PathLike[str] | NormalizedFormat2 | GalaxyWorkflow,
    options: ConversionOptions,
    expand: Literal[True],
) -> ExpandedNativeWorkflow: ...


@overload
def to_native(
    workflow: dict[str, Any] | str | Path | os.PathLike[str] | NormalizedFormat2 | GalaxyWorkflow,
    options: ConversionOptions | None = None,
    expand: Literal[False] = False,
) -> NormalizedNativeWorkflow: ...


def to_native(
    workflow: dict[str, Any] | str | Path | os.PathLike[str] | NormalizedFormat2 | GalaxyWorkflow,
    options: ConversionOptions | None = None,
    expand: bool = False,
) -> NormalizedNativeWorkflow | ExpandedNativeWorkflow:
    """Convert a Format2 workflow to native Galaxy format.

    Returns :class:`NormalizedNativeWorkflow` by default, or
    :class:`ExpandedNativeWorkflow` when ``expand=True`` (resolving
    all URL/TRS/@import subworkflow references).
    """
    options = options or ConversionOptions()

    # Handle $graph + deduplicate_subworkflows before normalization
    deduplicated_subworkflows: dict[str, NormalizedNativeWorkflow] | None = None
    if (
        isinstance(workflow, dict)
        and "$graph" in workflow
        and "class" not in workflow
        and options.deduplicate_subworkflows
    ):
        deduplicated_subworkflows = {}
        graph = workflow["$graph"]
        main_dict = None
        for entry in graph:
            graph_id = entry.get("id")
            if graph_id == "main":
                main_dict = entry
            elif graph_id:
                sub_wf = normalized_format2(entry, strict_structure=options.strict_structure)
                sub_ctx = _ConversionContext(options)
                _register_labels(sub_wf, sub_ctx)
                deduplicated_subworkflows[graph_id] = _build_native_workflow(sub_wf, sub_ctx)
        if main_dict is None:
            raise Exception("$graph has no 'main' workflow")
        workflow = main_dict

    if not isinstance(workflow, NormalizedFormat2):
        workflow = normalized_format2(workflow, strict_structure=options.strict_structure)

    ctx = _ConversionContext(options)
    _register_labels(workflow, ctx)

    result = _build_native_workflow(workflow, ctx)
    if deduplicated_subworkflows is not None:
        result = result.model_copy(update={"subworkflows": deduplicated_subworkflows})

    if options.strict_structure:
        _validate_native_output(result)

    if expand:
        return expanded_native(result, options)
    return result


def _register_labels(wf: NormalizedFormat2, ctx: _ConversionContext) -> None:
    """Register input and step labels in the conversion context."""
    for i, inp in enumerate(wf.inputs):
        if inp.id:
            ctx.labels[inp.id] = i
    for j, step in enumerate(wf.steps):
        idx = len(wf.inputs) + j
        label = step.label or step.id
        if label:
            ctx.labels[label] = idx


class _ConversionContext:
    """Internal conversion state -- not part of public API."""

    def __init__(self, options: ConversionOptions):
        self.options = options
        self.labels: dict[str, int] = {}
        self.subworkflow_contexts: dict[str, _ConversionContext] = {}

    def step_id(self, label_or_id: str | int) -> int:
        if label_or_id in self.labels:
            return self.labels[label_or_id]  # type: ignore[index]
        return int(label_or_id)

    def step_output(self, value: str) -> tuple[int, str]:
        label_or_id, output_name = resolve_source_reference(value, self.labels)
        return self.step_id(label_or_id), output_name

    def child_context(self) -> _ConversionContext:
        return _ConversionContext(self.options)


def _build_native_workflow(
    wf: NormalizedFormat2,
    ctx: _ConversionContext,
) -> NormalizedNativeWorkflow:
    # Build input steps
    native_steps: dict[str, NormalizedNativeStep] = {}
    for i, inp in enumerate(wf.inputs):
        native_steps[str(i)] = _build_input_step(inp, i, ctx)

    # Build non-input steps
    inputs_offset = len(wf.inputs)
    for j, step in enumerate(wf.steps):
        order_index = inputs_offset + j
        native_steps[str(order_index)] = _build_step(step, order_index, ctx)

    # Wire workflow outputs to steps
    _wire_workflow_outputs(wf.outputs, native_steps, ctx)

    # Convert comments
    comments = _build_native_comments(wf, ctx)

    return NormalizedNativeWorkflow(
        a_galaxy_workflow="true",
        format_version="0.1",
        name=wf.label or "Workflow",
        uuid=wf.uuid or str(uuid_mod.uuid4()),
        annotation=wf.doc or "",
        tags=wf.tags,
        license=wf.license,
        release=wf.release,
        creator=_convert_creators_to_native(wf.creator) if wf.creator else None,
        is_based_on=_convert_based_on_to_native(wf.is_based_on),
        report=NativeReport(markdown=wf.report.markdown) if wf.report else None,
        steps=native_steps,
        comments=comments,
    )


_CLASS_STEP_TYPES: dict[type[BaseInputParameter], NativeStepType] = {
    WorkflowDataParameter: NativeStepType.data_input,
    WorkflowCollectionParameter: NativeStepType.data_collection_input,
}
_INPUT_TYPE_STEP_TYPES: dict[str, NativeStepType] = {
    t: _CLASS_STEP_TYPES.get(input_parameter_class(t), NativeStepType.parameter_input) for t in INPUT_TYPES
}


def _input_type_str(input_type: Any) -> str:
    if input_type is not None and hasattr(input_type, "value"):
        return input_type.value
    return str(input_type) if input_type else "data"


def format2_input_step_type(inp: BaseInputParameter) -> NativeStepType | None:
    """Native step type a Format2 input converts to, or None if unsupported."""
    # type_ lives on concrete subclasses, not BaseInputParameter
    input_type = getattr(inp, "type_", None)
    if isinstance(input_type, list):
        if len(input_type) != 1:
            return None
        input_type = input_type[0]
    return _INPUT_TYPE_STEP_TYPES.get(_input_type_str(input_type))


def _build_input_step(
    inp: BaseInputParameter,
    order_index: int,
    ctx: _ConversionContext,
) -> NormalizedNativeStep:
    raw_label = inp.id or f"Input {order_index}"
    label = native_input_label(inp, order_index)
    # type_ lives on concrete subclasses, not BaseInputParameter
    input_type = getattr(inp, "type_", None)
    if isinstance(input_type, list):
        if len(input_type) != 1:
            raise Exception("Only simple arrays of workflow inputs are currently supported")
        input_type = input_type[0]
        multiple = True
    else:
        multiple = False

    type_str = _input_type_str(input_type)
    step_type = format2_input_step_type(inp)
    if step_type is None:
        raise Exception(f"Unknown input type [{type_str}] encountered.")

    tool_state: dict[str, Any] = {"name": raw_label}
    if step_type == NativeStepType.parameter_input:
        native_type = type_str
        if native_type == "int":
            native_type = "integer"
        elif native_type == "string":
            native_type = "text"
        tool_state["parameter_type"] = native_type
    if multiple:
        tool_state["multiple"] = True
    if inp.optional is not None:
        tool_state["optional"] = inp.optional
    # getattr because inp is typed as BaseInputParameter but may be any subclass:
    # format lives on BaseDataParameter, collection_type on WorkflowCollectionParameter
    # and WorkflowInputParameter (catch-all). Non-data types (integer, text, etc.) lack these.
    fmt = getattr(inp, "format", None)
    if fmt:
        tool_state["format"] = fmt
    collection_type = getattr(inp, "collection_type", None)
    if collection_type:
        tool_state["collection_type"] = collection_type
    if inp.default is not None:
        tool_state["default"] = inp.default

    if step_type == NativeStepType.parameter_input and type_str in ("integer", "int", "float"):
        minimum = getattr(inp, "min", None)
        maximum = getattr(inp, "max", None)
        if minimum is not None or maximum is not None:
            tool_state["validators"] = [{"type": "in_range", "min": minimum, "max": maximum, "negate": False}]
    elif step_type == NativeStepType.parameter_input and type_str in _REGEX_VALIDATOR_TYPES:
        text_validators = getattr(inp, "validators", None)
        if text_validators:
            tool_state["validators"] = [
                {"negate": False, **v.model_dump(by_alias=True, exclude_none=True)} for v in text_validators
            ]

    # Copy text-parameter / sample-sheet / record fields from the typed model.
    for key in ("restrictions", "suggestions", "restrictOnConnections", "column_definitions", "fields"):
        value = getattr(inp, key, None)
        if value is None:
            continue
        if isinstance(value, list):
            tool_state[key] = [
                v.model_dump(by_alias=True, exclude_none=True) if hasattr(v, "model_dump") else v for v in value
            ]
        elif hasattr(value, "model_dump"):
            tool_state[key] = value.model_dump(by_alias=True, exclude_none=True)
        else:
            tool_state[key] = value

    position = _default_position(inp.position, order_index, ctx)

    in_ = None
    default = inp.default
    if isinstance(default, dict) and default.get("class") == "File":
        in_ = {"default": {"default": default}}
        tool_state.pop("default", None)

    return NormalizedNativeStep(
        id=order_index,
        type_=step_type,
        label=label,
        name=raw_label,
        annotation=_join_doc(inp.doc) or "",
        tool_state=tool_state,
        position=position,
        inputs=[NativeStepInput(name=raw_label, description="")],
        in_=in_,
    )


def _build_step(
    step: NormalizedWorkflowStep,
    order_index: int,
    ctx: _ConversionContext,
) -> NormalizedNativeStep:
    step_type = _resolve_step_type(step)

    if step_type == NativeStepType.tool:
        return _build_tool_step(step, order_index, ctx)
    elif step_type == NativeStepType.subworkflow:
        return _build_subworkflow_step(step, order_index, ctx)
    elif step_type == NativeStepType.pause:
        return _build_pause_step(step, order_index, ctx)
    elif step_type == NativeStepType.pick_value:
        return _build_pick_value_step(step, order_index, ctx)
    else:
        raise NotImplementedError(f"Unhandled step type: {step_type}")


def _resolve_step_type(step: NormalizedWorkflowStep) -> NativeStepType:
    if step.run is not None:
        if isinstance(step.run, (NormalizedFormat2, GalaxyWorkflow, dict)):
            run_dict = step.run if isinstance(step.run, dict) else None
            if run_dict and run_dict.get("class") == "GalaxyUserTool":
                return NativeStepType.tool
            return NativeStepType.subworkflow
        elif isinstance(step.run, str):
            # URL reference -- treat as subworkflow
            return NativeStepType.subworkflow
    step_type_str = step.type_.value if step.type_ else "tool"
    # Handle aliases
    alias_map = {
        "input": "data_input",
        "input_collection": "data_collection_input",
        "parameter": "parameter_input",
    }
    step_type_str = alias_map.get(step_type_str, step_type_str)
    return NativeStepType(step_type_str)


def _build_tool_step(
    step: NormalizedWorkflowStep,
    order_index: int,
    ctx: _ConversionContext,
) -> NormalizedNativeStep:
    # Handle user-defined tools
    tool_representation: dict[str, Any] | None = None
    if isinstance(step.run, GalaxyUserToolStub):
        tool_representation = step.run.model_dump(by_alias=True, exclude_none=True)
    elif isinstance(step.run, dict) and step.run.get("class") == "GalaxyUserTool":
        tool_representation = step.run
    elif isinstance(step.run, NormalizedFormat2):
        # Shouldn't reach here for tools, but defensive
        pass

    tool_id = step.tool_id
    if tool_id is None and tool_representation is None:
        raise Exception("Tool steps must define a tool_id.")

    # Build tool state -- step.state already has $link resolved to ConnectedValue
    # and step.in_ has all connections (from in, connect, and $link sources)
    tool_state: dict[str, Any] = {"__page__": 0}
    connect = _extract_connections(step)

    runtime_inputs = step.runtime_inputs or []
    if step.state is not None or runtime_inputs:
        step_state = dict(step.state) if step.state else {}

        encoder = ctx.options.state_encode_to_native
        encoded = None
        if encoder is not None:
            try:
                step_as_dict = {"tool_id": tool_id, "tool_version": step.tool_version}
                encoded = encoder(step_as_dict, step_state)
            except Exception:
                log.warning("state_encode_to_native failed for %s, falling back to default", tool_id, exc_info=True)

        if encoded is not None:
            tool_state.update(encoded)
        else:
            tool_state.update(step_state)
        for runtime_input in runtime_inputs:
            tool_state[runtime_input] = {"__class__": "RuntimeValue"}
    elif step.tool_state is not None:
        if isinstance(step.tool_state, str):
            tool_state.update(json.loads(step.tool_state))
        elif isinstance(step.tool_state, dict):
            tool_state.update(step.tool_state)

    # Build input connections
    input_connections = _build_input_connections(connect, ctx, is_subworkflow=False)

    # Build post job actions
    post_job_actions = _build_post_job_actions(step.out, step.post_job_actions)

    position = _default_position(step.position, order_index, ctx)

    return NormalizedNativeStep(
        id=order_index,
        type_=NativeStepType.tool,
        label=native_step_label(step),
        name=tool_id or (tool_representation or {}).get("name", "User Defined Tool"),
        annotation=step.doc or "",
        tool_id=tool_id,
        tool_version=step.tool_version,
        tool_shed_repository=_convert_tool_shed_repo_to_native(step.tool_shed_repository),
        tool_state=tool_state,
        tool_representation=tool_representation,
        input_connections=input_connections,
        post_job_actions=post_job_actions,
        position=position,
        when=step.when,
        loop=_loop_to_native(step),
        uuid=step.uuid,
        errors=step.errors,
        in_=_extract_step_in_defaults(step.in_),
    )


def _build_subworkflow_step(
    step: NormalizedWorkflowStep,
    order_index: int,
    ctx: _ConversionContext,
) -> NormalizedNativeStep:
    # Resolve subworkflow
    subworkflow: NormalizedNativeWorkflow | None = None
    content_id: str | None = None

    subworkflow_child_ctx: _ConversionContext | None = None
    if isinstance(step.run, NormalizedFormat2):
        subworkflow_child_ctx = ctx.child_context()
        _register_subworkflow_labels(step.run, subworkflow_child_ctx)
        subworkflow = _build_native_workflow(step.run, subworkflow_child_ctx)
    elif isinstance(step.run, str):
        # URL reference -- pass through as content_id
        content_id = step.run
    elif isinstance(step.run, dict):
        # Dict subworkflow -- normalize and convert
        subworkflow_child_ctx = ctx.child_context()
        sub_fmt2 = normalized_format2(step.run, strict_structure=ctx.options.strict_structure)
        _register_subworkflow_labels(sub_fmt2, subworkflow_child_ctx)
        subworkflow = _build_native_workflow(sub_fmt2, subworkflow_child_ctx)

    connect = _extract_connections(step)
    is_subworkflow = subworkflow is not None
    input_connections = _build_input_connections(
        connect,
        ctx,
        is_subworkflow=is_subworkflow,
        subworkflow_ctx=subworkflow_child_ctx,
        step_scoped={step_input.id for step_input in step.in_ if step_input.id and step_input.scope == "step"},
    )
    post_job_actions = _build_post_job_actions(step.out, step.post_job_actions)
    position = _default_position(step.position, order_index, ctx)

    return NormalizedNativeStep(
        id=order_index,
        type_=NativeStepType.subworkflow,
        label=native_step_label(step),
        annotation=step.doc or "",
        tool_state={},
        subworkflow=subworkflow,
        content_id=content_id,
        input_connections=input_connections,
        post_job_actions=post_job_actions,
        position=position,
        when=step.when,
        loop=_loop_to_native(step),
        uuid=step.uuid,
        in_=_extract_step_in_defaults(step.in_),
    )


def _loop_to_native(step: NormalizedWorkflowStep) -> NativeLoop | None:
    """Build the native ``loop`` of a Format2 step's ``loop`` and ``outputMethod``.

    The loop is carried on any step type, so that Galaxy refuses a misplaced one.
    Native workflows keep ``output_method`` inside ``loop``, so an ``outputMethod``
    on a step without a ``loop`` cannot be converted.
    """
    step_name = step.label or step.id
    if step.loop is None:
        if step.outputMethod is not None:
            raise ValueError(
                f"Step {step_name}: outputMethod is only valid with a loop, and a native step has no field for it"
            )
        return None
    inputs: dict[str, NativeLoopInput] = {}
    for rule in step.loop:
        if not rule.id or rule.id in inputs:
            # Normalization refuses these; guard models built by hand.
            raise ValueError(f"Step {step_name}: loop input ids must be set and unique, found {rule.id!r}")
        inputs[rule.id] = NativeLoopInput(
            output_source=rule.outputSource,
            link_merge=_convert_enum(NativeLoopLinkMerge, rule.linkMerge),
            pick_value=_convert_enum(NativeLoopPickValue, rule.pickValue),
            default=rule.default,
            value_from=rule.valueFrom,
        )
    return NativeLoop(inputs=inputs, output_method=_convert_enum(NativeLoopOutputMethod, step.outputMethod))


def _build_pause_step(
    step: NormalizedWorkflowStep,
    order_index: int,
    ctx: _ConversionContext,
) -> NormalizedNativeStep:
    name = step.label or "Pause for dataset review"
    connect = _extract_connections(step)
    input_connections = _build_input_connections(connect, ctx)
    position = _default_position(step.position, order_index, ctx)

    return NormalizedNativeStep(
        id=order_index,
        type_=NativeStepType.pause,
        label=native_step_label(step),
        name=name,
        annotation=step.doc or "",
        tool_state={"name": name},
        input_connections=input_connections,
        inputs=[NativeStepInput(name=name, description="")],
        position=position,
        loop=_loop_to_native(step),
        uuid=step.uuid,
        in_=_extract_step_in_defaults(step.in_, skip_default_only=True),
    )


def _build_pick_value_step(
    step: NormalizedWorkflowStep,
    order_index: int,
    ctx: _ConversionContext,
) -> NormalizedNativeStep:
    name = step.label or "Pick Value"
    tool_state: dict[str, Any] = dict(step.state) if step.state else {}
    tool_state["name"] = name

    connect = _extract_connections(step)
    input_connections = _build_input_connections(connect, ctx)

    num_inputs = len(input_connections)
    if num_inputs > 0:
        tool_state["num_inputs"] = max(2, num_inputs)

    post_job_actions = _build_post_job_actions(step.out, step.post_job_actions)
    position = _default_position(step.position, order_index, ctx)

    return NormalizedNativeStep(
        id=order_index,
        type_=NativeStepType.pick_value,
        label=native_step_label(step),
        name=name,
        annotation=step.doc or "",
        tool_state=tool_state,
        input_connections=input_connections,
        post_job_actions=post_job_actions,
        inputs=[NativeStepInput(name=name, description="")],
        position=position,
        loop=_loop_to_native(step),
        uuid=step.uuid,
        in_=_extract_step_in_defaults(step.in_, skip_default_only=True),
    )


def _extract_connections(step: NormalizedWorkflowStep) -> dict[str, list]:
    """Extract connection info from step inputs.

    Converts NormalizedWorkflowStep.in_ (list of WorkflowStepInput with
    source fields) into a connect dict compatible with connection building.
    """
    connect: dict[str, list] = {}
    for step_input in step.in_:
        input_id = step_input.id
        if input_id is None:
            continue
        source = step_input.source
        if source is not None:
            if isinstance(source, list):
                connect[input_id] = source
            else:
                connect[input_id] = [source]
    return connect


def _extract_step_in_defaults(
    step_in_: list[WorkflowStepInput], skip_default_only: bool = False
) -> dict[str, Any] | None:
    """Collect ``in: {param: {default: ..., value_from: ..., scope: ...}}`` entries for native ``step["in"]``.

    Galaxy reads ``step_dict["in"][name]["default"]`` to seed
    ``WorkflowStepInput.default_value`` and ``["value_from"]`` for
    ``WorkflowStepInput.value_from`` (see ``galaxy.managers.workflows``
    ``__module_from_dict``). Format2 surfaces these as
    ``WorkflowStepInput.default`` and ``valueFrom`` on the normalized step;
    keep them, and ``scope``, on the native side so tool-state defaults,
    File-class defaults and expressions are not lost. ``skip_default_only``
    leaves out the entries with nothing but a default, for step types whose
    defaults conversion has never carried but whose ``valueFrom`` and
    ``scope`` Galaxy must see to refuse.
    """
    in_entries: dict[str, Any] = {}
    for step_input in step_in_:
        input_id = step_input.id
        if input_id is None:
            continue
        entry: dict[str, Any] = {}
        if step_input.default is not None:
            entry["default"] = step_input.default
        if step_input.valueFrom is not None:
            entry["value_from"] = step_input.valueFrom
        if step_input.scope is not None:
            entry["scope"] = step_input.scope
        if entry and not (skip_default_only and entry.keys() == {"default"}):
            in_entries[input_id] = entry
    return in_entries or None


def _build_input_connections(
    connect: dict[str, list],
    ctx: _ConversionContext,
    is_subworkflow: bool = False,
    subworkflow_ctx: _ConversionContext | None = None,
    step_scoped: Collection[str] = (),
) -> dict[str, list[NativeInputConnection]]:
    """Build native connections; those of ``step_scoped`` inputs don't connect to a step of the subworkflow."""
    input_connections: dict[str, list[NativeInputConnection]] = {}

    for key, values in connect.items():
        connection_list: list[NativeInputConnection] = []
        for value in values:
            if isinstance(value, str):
                if key == "$step":
                    value += "/__NO_INPUT_OUTPUT_NAME__"
                step_id, output_name = ctx.step_output(value)
                conn = NativeInputConnection(id=step_id, output_name=output_name)
                if is_subworkflow and subworkflow_ctx and key in subworkflow_ctx.labels and key not in step_scoped:
                    conn = NativeInputConnection(
                        id=step_id,
                        output_name=output_name,
                        input_subworkflow_step_id=subworkflow_ctx.step_id(key),
                    )
                connection_list.append(conn)

        actual_key = "__NO_INPUT_OUTPUT_NAME__" if key == "$step" else key
        if connection_list:
            input_connections[actual_key] = connection_list

    return input_connections


def _build_post_job_actions(
    outputs: list[WorkflowStepOutput],
    explicit: dict[str, NativePostJobAction] | None = None,
) -> dict[str, NativePostJobAction]:
    post_job_actions: dict[str, NativePostJobAction] = {}
    for output in outputs:
        output_name = output.id
        if output_name is None:
            continue
        for action_key, action_dict in POST_JOB_ACTIONS.items():
            action_value = getattr(output, action_key, None)
            if action_value is None:
                action_value = action_dict["default"]
            if action_value:
                action_class = action_dict["action_class"]
                action_name = action_class + output_name
                post_job_actions[action_name] = NativePostJobAction(
                    action_type=action_class,
                    output_name=output_name,
                    action_arguments=action_dict["arguments"](action_value),
                )
    if explicit:
        # Explicit step.post_job_actions wins over out:-shorthand-derived entries
        # for keys that collide; otherwise merged.
        post_job_actions.update(explicit)
    return post_job_actions


def _wire_workflow_outputs(
    outputs: list[WorkflowOutputParameter],
    native_steps: dict[str, NormalizedNativeStep],
    ctx: _ConversionContext,
) -> None:
    """Attach workflow outputs to the appropriate native steps."""
    for output in outputs:
        output_source = output.outputSource
        if output_source is None:
            continue

        source = output_source
        if source is None:
            continue

        step_id_int, output_name = ctx.step_output(source)
        step_key = str(step_id_int)
        if step_key not in native_steps:
            continue

        raw_label = output.label or output.id
        label = raw_label
        if label and Labels.is_anonymous_output_label(label):
            label = None

        workflow_output = NativeWorkflowOutput(
            output_name=output_name,
            label=label,
            uuid=output.uuid if hasattr(output, "uuid") else None,
        )
        step = native_steps[step_key]
        step.workflow_outputs.append(workflow_output)


def _build_native_comments(wf: NormalizedFormat2, ctx: _ConversionContext) -> list:
    """Convert Format2 comments to native format."""
    if not wf.comments:
        return []
    if wf.unresolved_frame_references:
        raise ValueError(wf.unresolved_frame_references[0].message)

    comment_dicts = [c.model_dump(by_alias=True, exclude_none=True) for c in wf.comments]

    comment_label_map: dict[str, int] = {}
    for i, comment in enumerate(comment_dicts):
        label = comment.get("label")
        if label:
            comment_label_map[label] = i

    native_comments = []
    for i, comment in enumerate(comment_dicts):
        native_comment = unflatten_comment_data(comment)
        native_comment["id"] = i

        if "child_steps" in native_comment:
            native_comment["child_steps"] = [
                ctx.step_id(ref) if isinstance(ref, str) else ref for ref in native_comment["child_steps"]
            ]

        if "child_comments" in native_comment:
            for ref in native_comment["child_comments"]:
                if isinstance(ref, str) and ref not in comment_label_map:
                    raise Exception(f"contains_comments references unknown comment label '{ref}'")
            native_comment["child_comments"] = [
                comment_label_map[ref] if isinstance(ref, str) else ref for ref in native_comment["child_comments"]
            ]

        native_comments.append(native_comment)

    return native_comments


def _register_subworkflow_labels(sub_wf: NormalizedFormat2, child_ctx: _ConversionContext) -> None:
    """Register input and step labels from a subworkflow into a child context."""
    for i, inp in enumerate(sub_wf.inputs):
        if inp.id:
            child_ctx.labels[inp.id] = i
    for j, sub_step in enumerate(sub_wf.steps):
        sub_label = sub_step.label or sub_step.id
        if sub_label:
            child_ctx.labels[sub_label] = len(sub_wf.inputs) + j


def native_input_label(inp: BaseInputParameter, order_index: int) -> str | None:
    """Native step label for a Format2 input at ``order_index``.

    Inputs are labeled by ``id``, falling back to ``Input <order_index>``.
    Sentinel labels (``_unlabeled_*``) are cleared to None.
    """
    raw_label = inp.id or f"Input {order_index}"
    return None if Labels.is_unlabeled(raw_label) else raw_label


def native_step_label(step: NormalizedWorkflowStep) -> str | None:
    """Native step label for a Format2 step.

    An explicit ``label`` wins (normalization also stores dict keys there);
    otherwise a non-numeric ``id`` is a user label and numeric ids are
    auto-assigned indices. Sentinel labels (``_unlabeled_*``) are cleared to None.
    """
    if step.label is not None:
        if Labels.is_unlabeled(step.label):
            return None
        return step.label
    if step.id and not step.id.isdigit():
        if Labels.is_unlabeled(step.id):
            return None
        return step.id
    return None


def _convert_tool_shed_repo_to_native(repo) -> ToolShedRepository | None:
    if repo is None:
        return None
    if isinstance(repo, ToolShedRepository):
        return repo
    return ToolShedRepository(
        name=repo.name,
        changeset_revision=repo.changeset_revision,
        owner=repo.owner,
        tool_shed=repo.tool_shed,
    )


def _default_position(position: Any, order_index: int, ctx: _ConversionContext) -> NativeStepPosition | None:
    if position is not None:
        if isinstance(position, NativeStepPosition):
            return position
        return NativeStepPosition(left=position.left, top=position.top)
    if not ctx.options.default_positions:
        return None
    return NativeStepPosition(left=10 * order_index, top=10 * order_index)


_NATIVE_CREATOR_MAP: dict[str, type[NativeCreatorPerson | NativeCreatorOrganization]] = {
    "Person": NativeCreatorPerson,
    "Organization": NativeCreatorOrganization,
}


def _convert_creators_to_native(
    creators: list,
) -> list[NativeCreatorPerson | NativeCreatorOrganization]:
    result: list[NativeCreatorPerson | NativeCreatorOrganization] = []
    for c in creators:
        d = c.model_dump(by_alias=True, exclude_none=True) if hasattr(c, "model_dump") else c
        cls = _NATIVE_CREATOR_MAP.get(d.get("class", ""), NativeCreatorPerson)
        result.append(cls.model_validate(d))
    return result


def _convert_based_on_to_native(works: list[BasedOnWork] | None) -> list[NativeBasedOnWork] | None:
    if not works:
        return None
    return [NativeBasedOnWork.model_validate(w.model_dump(by_alias=True, exclude_none=True)) for w in works]


def _join_doc(doc: str | list[str] | None) -> str | None:
    if doc is None:
        return None
    if isinstance(doc, list):
        return "\n".join(doc) if doc else None
    return doc


# --- Expansion ---


def expanded_format2(
    workflow: dict[str, Any] | str | Path | os.PathLike[str] | NormalizedFormat2,
    options: ConversionOptions | None = None,
) -> ExpandedFormat2:
    """Normalize and expand a Format2 workflow, resolving all references.

    Resolves ``@import``, URL, and TRS URL references in step ``run``
    fields.  Uses ``options.url_resolver`` (or the built-in default) for
    HTTP fetches.
    """
    options = options or ConversionOptions()
    if not isinstance(workflow, NormalizedFormat2):
        workflow = ensure_format2(workflow, options)
    ctx = _ExpansionContext(options)
    return _expand_format2(workflow, ctx)


def expanded_native(
    workflow: dict[str, Any] | str | Path | os.PathLike[str] | NormalizedNativeWorkflow,
    options: ConversionOptions | None = None,
) -> ExpandedNativeWorkflow:
    """Normalize and expand a native workflow, resolving all subworkflow references.

    Resolves ``content_id`` URL references by fetching and converting
    them.  Uses ``options.url_resolver`` (or the built-in default) for
    HTTP fetches.
    """
    options = options or ConversionOptions()
    if not isinstance(workflow, NormalizedNativeWorkflow):
        workflow = normalized_native(workflow, strict_structure=options.strict_structure)
    ctx = _ExpansionContext(options)
    return _expand_native(workflow, ctx)


def _expand_format2(wf: NormalizedFormat2, ctx: _ExpansionContext) -> ExpandedFormat2:
    expanded_steps: list[ExpandedWorkflowStep] = []
    for step in wf.steps:
        expanded_run: ExpandedFormat2 | GalaxyUserToolStub | None = None
        if isinstance(step.run, GalaxyUserToolStub):
            expanded_run = step.run
        elif isinstance(step.run, NormalizedFormat2):
            expanded_run = _expand_format2(step.run, ctx)
        elif isinstance(step.run, str):
            resolved = _resolve_run_reference(step.run, ctx)
            child_ctx = ctx.child(step.run)
            normalized = _ensure_format2(resolved, ctx.options)
            expanded_run = _expand_format2(normalized, child_ctx)
        elif isinstance(step.run, ImportReference):
            resolved = ctx.resolve_import(step.run.import_path)
            child_ctx = ctx.child(step.run.import_path)
            normalized = _ensure_format2(resolved, ctx.options)
            expanded_run = _expand_format2(normalized, child_ctx)
        elif isinstance(step.run, dict):
            if "@import" in step.run:
                resolved = ctx.resolve_import(step.run["@import"])
            else:
                resolved = step.run
            child_ctx = ctx.child(str(step.run.get("@import", id(step.run))))
            normalized = _ensure_format2(resolved, ctx.options)
            expanded_run = _expand_format2(normalized, child_ctx)

        step_data = step.model_dump(by_alias=True, exclude={"run"})
        expanded_steps.append(ExpandedWorkflowStep(**step_data, run=expanded_run))

    wf_data = wf.model_dump(by_alias=True, exclude={"steps", "inputs"})
    return ExpandedFormat2(**wf_data, inputs=wf.inputs, steps=expanded_steps)


def _expand_native(wf: NormalizedNativeWorkflow, ctx: _ExpansionContext) -> ExpandedNativeWorkflow:
    expanded_steps: dict[str, ExpandedNativeStep] = {}
    for key, step in wf.steps.items():
        expanded_sub: ExpandedNativeWorkflow | None = None
        if step.subworkflow is not None:
            expanded_sub = _expand_native(step.subworkflow, ctx)
        elif step.content_id and _is_resolvable_url(step.content_id):
            resolved = ctx.resolve_url(step.content_id)
            child_ctx = ctx.child(step.content_id)
            normalized = _ensure_native(resolved, ctx.options)
            expanded_sub = _expand_native(normalized, child_ctx)

        step_data = step.model_dump(by_alias=True, exclude={"subworkflow"})
        if expanded_sub is not None:
            step_data.pop("content_id", None)
        expanded_steps[key] = ExpandedNativeStep(**step_data, subworkflow=expanded_sub)

    # Expand subworkflows dict too
    expanded_subworkflows: dict[str, ExpandedNativeWorkflow] | None = None
    if wf.subworkflows:
        expanded_subworkflows = {k: _expand_native(v, ctx) for k, v in wf.subworkflows.items()}

    wf_data = wf.model_dump(by_alias=True, exclude={"steps", "subworkflows"})
    return ExpandedNativeWorkflow(**wf_data, steps=expanded_steps, subworkflows=expanded_subworkflows)  # type: ignore[arg-type]
