"""The shared default research pack."""

from __future__ import annotations

from openscidesk.domain_packs.registry import DomainPack

GENERAL_SCIENCE = DomainPack(
    id="general_science",
    name_zh="通用科研",
    name_en="General Science",
    description="Evidence, methods, reproducibility, and transparent reporting.",
    system_rules=(
        "Distinguish observations, interpretations, and hypotheses.",
        "Describe the method, data, and limitations that affect each conclusion.",
        "Use reproducible analysis steps and verify references and reported results.",
    ),
    review_checklist=(
        "Are the main claims supported by the cited evidence?",
        "Can the analysis be reproduced from the described methods and inputs?",
        "Are important uncertainties and limitations reported?",
    ),
    recommended_skill_ids=("audit-dataset",),
)

BUILTIN_PACKS: tuple[DomainPack, ...] = (GENERAL_SCIENCE,)


def get_builtin_pack(pack_id: str) -> DomainPack | None:
    return GENERAL_SCIENCE if pack_id == GENERAL_SCIENCE.id else None


def iter_builtin_packs() -> tuple[DomainPack, ...]:
    return BUILTIN_PACKS
