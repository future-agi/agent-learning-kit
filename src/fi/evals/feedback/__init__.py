"""Feedback Loop system for improving evaluations over time.

Store developer feedback on metric results, retrieve similar past feedback
as few-shot examples for LLM judges, and calibrate thresholds statistically.
"""

from .calibrator import (
    ThresholdCalibrator,
    calibrate_run_graders,
    compute_cohens_kappa,
    compute_confusion_metrics,
    load_human_labels_file,
    normalize_human_verdict,
)
from .collector import FeedbackCollector
from .hooks import configure_feedback, get_default_store
from .retriever import FeedbackRetriever
from .store import FeedbackStore, InMemoryFeedbackStore
from .types import CalibrationProfile, FeedbackEntry, FeedbackStats

# ChromaFeedbackStore requires chromadb — import conditionally
try:
    from .store import ChromaFeedbackStore
except Exception:
    pass

__all__ = [
    "FeedbackEntry",
    "CalibrationProfile",
    "FeedbackStats",
    "FeedbackStore",
    "InMemoryFeedbackStore",
    "ChromaFeedbackStore",
    "FeedbackCollector",
    "FeedbackRetriever",
    "ThresholdCalibrator",
    "calibrate_run_graders",
    "compute_cohens_kappa",
    "compute_confusion_metrics",
    "load_human_labels_file",
    "normalize_human_verdict",
    "configure_feedback",
    "get_default_store",
]
