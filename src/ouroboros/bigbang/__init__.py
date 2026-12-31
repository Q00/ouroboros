"""Big Bang phase - Interactive interview for requirement clarification.

This package implements Phase 0: Big Bang, which transforms vague user ideas
into clear, executable requirements through an interactive interview process.
"""

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ouroboros.bigbang.ambiguity import (
        AMBIGUITY_THRESHOLD,
        AmbiguityScore,
        AmbiguityScorer,
        ComponentScore,
        ScoreBreakdown,
        format_score_display,
        is_ready_for_seed,
    )
    from ouroboros.bigbang.ambiguity_evidence import (
        AmbiguityEvidenceEntry,
        AmbiguityEvidenceLedger,
        AmbiguityEvidenceSourceKind,
        AmbiguityEvidenceStatus,
        EvidenceConflict,
        EvidenceSource,
        parse_ambiguity_evidence_ledger,
    )
    from ouroboros.bigbang.brownfield import (
        BrownfieldEntry,
        generate_desc,
        get_default_brownfield_context,
        load_brownfield_repos_as_dicts,
        register_repo,
        scan_and_register,
        scan_home_for_repos,
        set_default_repo,
    )
    from ouroboros.bigbang.explore import (
        CodebaseExplorer,
        CodebaseExploreResult,
        format_explore_results,
    )
    from ouroboros.bigbang.interview import InterviewEngine, InterviewState
    from ouroboros.bigbang.pm_document import (
        PMDocumentGenerator,
        generate_pm_markdown,
        save_pm_document,
    )
    from ouroboros.bigbang.pm_interview import PMInterviewEngine
    from ouroboros.bigbang.pm_seed import PMSeed, UserStory
    from ouroboros.bigbang.question_classifier import (
        ClassificationResult,
        QuestionCategory,
        QuestionClassifier,
    )
    from ouroboros.bigbang.seed_generator import (
        SeedGenerator,
        load_seed,
        save_seed_sync,
    )

__all__ = [
    # Brownfield
    "BrownfieldEntry",
    "generate_desc",
    "get_default_brownfield_context",
    "load_brownfield_repos_as_dicts",
    "register_repo",
    "scan_and_register",
    "scan_home_for_repos",
    "set_default_repo",
    # Ambiguity
    "AMBIGUITY_THRESHOLD",
    "AmbiguityScore",
    "AmbiguityScorer",
    "ComponentScore",
    "ScoreBreakdown",
    "format_score_display",
    "is_ready_for_seed",
    # Ambiguity evidence
    "AmbiguityEvidenceEntry",
    "AmbiguityEvidenceLedger",
    "AmbiguityEvidenceSourceKind",
    "AmbiguityEvidenceStatus",
    "EvidenceConflict",
    "EvidenceSource",
    "parse_ambiguity_evidence_ledger",
    # Explore
    "CodebaseExploreResult",
    "CodebaseExplorer",
    "format_explore_results",
    # Interview
    "InterviewEngine",
    "InterviewState",
    # PM Interview
    "PMInterviewEngine",
    "PMSeed",
    "UserStory",
    "QuestionClassifier",
    "QuestionCategory",
    "ClassificationResult",
    "PMDocumentGenerator",
    "generate_pm_markdown",
    "save_pm_document",
    # Seed Generation
    "SeedGenerator",
    "load_seed",
    "save_seed_sync",
]

_EXPORTS: dict[str, str] = {
    "AMBIGUITY_THRESHOLD": "ouroboros.bigbang.ambiguity",
    "AmbiguityScore": "ouroboros.bigbang.ambiguity",
    "AmbiguityScorer": "ouroboros.bigbang.ambiguity",
    "ComponentScore": "ouroboros.bigbang.ambiguity",
    "ScoreBreakdown": "ouroboros.bigbang.ambiguity",
    "format_score_display": "ouroboros.bigbang.ambiguity",
    "is_ready_for_seed": "ouroboros.bigbang.ambiguity",
    "AmbiguityEvidenceEntry": "ouroboros.bigbang.ambiguity_evidence",
    "AmbiguityEvidenceLedger": "ouroboros.bigbang.ambiguity_evidence",
    "AmbiguityEvidenceSourceKind": "ouroboros.bigbang.ambiguity_evidence",
    "AmbiguityEvidenceStatus": "ouroboros.bigbang.ambiguity_evidence",
    "EvidenceConflict": "ouroboros.bigbang.ambiguity_evidence",
    "EvidenceSource": "ouroboros.bigbang.ambiguity_evidence",
    "parse_ambiguity_evidence_ledger": "ouroboros.bigbang.ambiguity_evidence",
    "BrownfieldEntry": "ouroboros.bigbang.brownfield",
    "generate_desc": "ouroboros.bigbang.brownfield",
    "get_default_brownfield_context": "ouroboros.bigbang.brownfield",
    "load_brownfield_repos_as_dicts": "ouroboros.bigbang.brownfield",
    "register_repo": "ouroboros.bigbang.brownfield",
    "scan_and_register": "ouroboros.bigbang.brownfield",
    "scan_home_for_repos": "ouroboros.bigbang.brownfield",
    "set_default_repo": "ouroboros.bigbang.brownfield",
    "CodebaseExplorer": "ouroboros.bigbang.explore",
    "CodebaseExploreResult": "ouroboros.bigbang.explore",
    "format_explore_results": "ouroboros.bigbang.explore",
    "InterviewEngine": "ouroboros.bigbang.interview",
    "InterviewState": "ouroboros.bigbang.interview",
    "PMDocumentGenerator": "ouroboros.bigbang.pm_document",
    "generate_pm_markdown": "ouroboros.bigbang.pm_document",
    "save_pm_document": "ouroboros.bigbang.pm_document",
    "PMInterviewEngine": "ouroboros.bigbang.pm_interview",
    "PMSeed": "ouroboros.bigbang.pm_seed",
    "UserStory": "ouroboros.bigbang.pm_seed",
    "ClassificationResult": "ouroboros.bigbang.question_classifier",
    "QuestionCategory": "ouroboros.bigbang.question_classifier",
    "QuestionClassifier": "ouroboros.bigbang.question_classifier",
    "SeedGenerator": "ouroboros.bigbang.seed_generator",
    "load_seed": "ouroboros.bigbang.seed_generator",
    "save_seed_sync": "ouroboros.bigbang.seed_generator",
}


def __getattr__(name: str) -> Any:
    """Import a public symbol on first access, so a submodule import stays cheap."""
    try:
        module_name = _EXPORTS[name]
    except KeyError as exc:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc

    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted((*globals(), *__all__))
