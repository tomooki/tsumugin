"""最終選択エンジン (M2)。

エスカレーション検出 (detect_escalations) と Review Queue (ReviewQueue/ReviewItem)、
2 仮説の差分 (diff_hypotheses, FR-422) を提供する。
🔵 REQ-015 / FR-403
"""

from __future__ import annotations

from .diff import HypothesisDiff, PhasePair, ResidualRegion, diff_hypotheses
from .engine import Decision, FinalSelectionEngine, detect_escalations
from .review_queue import EscalationReason, ReviewItem, ReviewQueue

__all__ = [
    "Decision",
    "EscalationReason",
    "FinalSelectionEngine",
    "HypothesisDiff",
    "PhasePair",
    "ResidualRegion",
    "ReviewItem",
    "ReviewQueue",
    "detect_escalations",
    "diff_hypotheses",
]
