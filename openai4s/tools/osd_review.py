"""Session-scoped plan freezing and deterministic style checks."""

from __future__ import annotations

from openai4s.tools.base import Tool
from openai4s.tools.contexts import ControlToolContext
from openscidesk.review.plan_freeze import freeze_analysis_plan
from openscidesk.review.style_lint import lint_scientific_style


class FreezeAnalysisPlanTool(Tool):
    name = "freeze_analysis_plan"
    host_method = "osd_freeze_analysis_plan"
    description = "Append the analysis plan to this session's verified plan chain."
    parameters = {
        "type": "object",
        "properties": {"plan": {"type": "object", "additionalProperties": True}},
        "required": ["plan"],
        "additionalProperties": False,
    }
    read_only = False
    writes_files = False
    needs_network = False
    screen_untrusted_output = True
    requires_approval = False
    side_effect_class = "runtime_mutation"
    resource_key_prefix = "osd_review"
    output_limit = 8_000

    def execute(self, runtime: ControlToolContext, arguments: dict) -> dict:
        return runtime.invoke(self.host_method, dict(arguments))


class StyleLintTool(Tool):
    name = "style_lint"
    host_method = "osd_style_lint"
    description = "Locate formulaic scientific phrasing and suggest specific wording."
    parameters = {
        "type": "object",
        "properties": {
            "text": {"type": "string"},
            "custom_banned": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "maxItems": 100,
            },
        },
        "required": ["text"],
        "additionalProperties": False,
    }
    read_only = True
    writes_files = False
    needs_network = False
    screen_untrusted_output = True
    requires_approval = False
    side_effect_class = "read_only"
    resource_key_prefix = "osd_review"
    output_limit = 8_000

    def execute(self, runtime: ControlToolContext, arguments: dict) -> dict:
        return runtime.invoke(self.host_method, dict(arguments))


def execute_review_host(
    host_method,
    arguments,
    *,
    store=None,
    project_id=None,
    frame_id=None,
    domain_pack="general_science",
    pack_banned=(),
) -> dict:
    if host_method == FreezeAnalysisPlanTool.host_method:
        if store is None or not project_id or not frame_id:
            raise ValueError("freezing a plan requires an active project and session")
        record = freeze_analysis_plan(
            store, project_id, frame_id, arguments.get("plan")
        )
        return {"ok": True, "record": record}
    if host_method == StyleLintTool.host_method:
        text = arguments.get("text")
        phrases = arguments.get("custom_banned", [])
        if (
            not isinstance(text, str)
            or not isinstance(phrases, list)
            or not all(isinstance(item, str) for item in phrases)
        ):
            raise ValueError("style lint requires text and optional string phrases")
        merged_phrases = [*pack_banned, *phrases]
        if store is not None:
            from openscidesk.review.writing_profile import load_writing_profile

            for word in load_writing_profile(store).get("dont_use_words") or ():
                if word not in merged_phrases:
                    merged_phrases.append(word)
        violations = lint_scientific_style(text, domain_pack, merged_phrases)
        return {"ok": True, "passed": not violations, "violations": violations}
    raise ValueError(f"unknown review host method: {host_method}")


__all__ = ["FreezeAnalysisPlanTool", "StyleLintTool", "execute_review_host"]
