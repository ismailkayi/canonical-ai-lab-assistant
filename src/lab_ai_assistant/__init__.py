"""Canonical AI Lab Assistant - MicroCloud-first AI-powered infrastructure automation."""

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from pathlib import Path

from lab_ai_assistant.ai_engine import AIEngine
from lab_ai_assistant.doc_fetcher import DocFetcher
from lab_ai_assistant.orchestrator import LabOrchestrator
from lab_ai_assistant.planning import (
    ApprovalManager,
    EnvironmentSnapshot,
    ExecutionPlan,
    PlanValidator,
)
from lab_ai_assistant.scenarios import SCENARIOS, MCScenario, get_scenario
from lab_ai_assistant.sizing import SizingAdvisor, SizingRecommendation


def _resolve_version() -> str:
    pkg_dir = Path(__file__).resolve()
    candidates = [
        pkg_dir.parents[2] / "VERSION",  # source checkout: <repo>/src/lab_ai_assistant -> <repo>/VERSION
        pkg_dir.parents[4] / "VERSION",  # snap layout: <snap>/lib/python3.12/site-packages/lab_ai_assistant -> <snap>/VERSION
    ]
    for version_file in candidates:
        if version_file.is_file():
            raw = version_file.read_text(encoding="utf-8").strip()
            if raw:
                return raw
    try:
        return _pkg_version("canonical-ai-lab-assistant")
    except PackageNotFoundError:
        return "1.0.0"


__version__ = _resolve_version()
__author__ = "Ismail Kayi"

__all__ = [
    "LabOrchestrator",
    "AIEngine",
    "MCScenario",
    "SCENARIOS",
    "get_scenario",
    "SizingAdvisor",
    "SizingRecommendation",
    "DocFetcher",
    "ApprovalManager",
    "EnvironmentSnapshot",
    "ExecutionPlan",
    "PlanValidator",
    "__version__",
]
