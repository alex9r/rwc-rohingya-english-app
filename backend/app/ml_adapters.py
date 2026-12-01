"""
Thin wrappers around the ML team's functions.

Each adapter imports the real function once at startup. If it isn't available
yet (not merged, or its dependencies aren't installed), it falls back to a stub
with the same response shape.
"""

import functools
import importlib
import importlib.util
import logging
import os
import threading
import time
from typing import Any, BinaryIO, Callable

from fastapi import BackgroundTasks

from app.observability import log_ml_request

log = logging.getLogger(__name__)


def _import(module: str, name: str):
    try:
        return getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError) as exc:
        log.info("ML function %s.%s not available: %s", module, name, exc)
        return None


# ml/speech/transcribe.py
_transcribe = (
    _import("ml.speech", "transcribe") if importlib.util.find_spec("faster_whisper") else None
)
_warmup = _import("ml.speech", "warmup") if _transcribe else None
# Youssef: ml/translation/translate.py
_translate = _import("ml.translation", "translate")
_generate_pending = _import("ml.translation.translate", "generate_pending")
_normalize_translation = _import("ml.translation.translate", "norm")
_review_lock = threading.Lock()
_pending_reviews: set[tuple[str, str]] = set()
_MAX_PENDING_REVIEWS = 4
# Luna: ml/pronunciation/scorer.py. It transcribes with Whisper internally, so like
# transcribe it is only "real" when faster-whisper is installed.
_score = (
    _import("ml.pronunciation", "score_pronunciation")
    if importlib.util.find_spec("faster_whisper")
    else None
)


def status() -> dict[str, str]:
    return {
        "transcribe": "real" if _transcribe else "stub", # stub = fallback values
        "translate": "real" if _translate else "stub",
        "pronunciation": "real" if _score else "stub",
    }


def _measured(service: str, status_of: Callable[[dict], str]):
    """Log one ml_request line (service, outcome, latency) per call, for CloudWatch."""

    def wrap(fn):
        @functools.wraps(fn)
        def inner(*args, **kwargs):
            started = time.perf_counter()
            status = "exception"
            try:
                result = fn(*args, **kwargs)
                status = "stub" if result.get("stub") else status_of(result)
                return result
            except (ValueError, TypeError):
                status = "invalid_argument"
                raise
            finally:
                log_ml_request(service, status, (time.perf_counter() - started) * 1000)

        return inner

    return wrap


WARMUP_MODES = ("sync", "background", "off")


def _load_model() -> None:
    try:
        _warmup()
    except Exception:
        log.exception("Whisper warmup failed; first request will load the model")


def warmup(mode: str | None = None) -> threading.Thread | None:
    """Load the Whisper model ahead of the first request.

    ``mode`` (default: the RWC_WARMUP env var, else "sync"):
      sync        block startup until the model is loaded (containers, local)
      background  load in a thread and start serving at once (Lambda: its init phase
                  is limited to about 10 s; a request arriving mid-load waits on
                  ml.speech's model lock rather than loading a second copy)
      off         load on the first request
    Returns the thread in background mode (for tests), otherwise None.
    """
    mode = (mode or os.getenv("RWC_WARMUP", "sync")).lower()
    if mode not in WARMUP_MODES:
        log.warning("Unknown RWC_WARMUP %r; using sync", mode)
        mode = "sync"
    if not _warmup or mode == "off":
        return None
    if mode == "background":
        thread = threading.Thread(target=_load_model, name="whisper-warmup", daemon=True)
        thread.start()
        return thread
    _load_model()
    return None


@_measured("transcribe", lambda r: r["status"])
def transcribe_audio(audio: BinaryIO, language: str | None) -> dict[str, Any]:
    """Returns TranscriptionResult.to_dict() (plus ``stub``)."""
    if _transcribe is None:
        return {
            "status": "ok",
            "text": "Sample transcription (stub)",
            "confidence": 0.0,
            "is_confident": False,
            "language": language,
            "language_probability": None,
            "duration_s": None,
            "processing_s": 0.0,
            "segments": [],
            "error": None,
            "stub": True,
        }
    if language == "rhg":
        language = os.getenv("RWC_WHISPER_RHG_LANGUAGE", "").strip().lower() or None
    configured_beam = os.getenv("RWC_WHISPER_BEAM_SIZE", "1" if language == "en" else "5")
    try:
        beam_size = int(configured_beam)
        if beam_size < 1:
            raise ValueError
    except ValueError:
        log.warning("Invalid RWC_WHISPER_BEAM_SIZE; using the language default")
        beam_size = 1 if language == "en" else 5
    return {**_transcribe(audio, language, beam_size=beam_size).to_dict(), "stub": False}


def defer_translation_review(tasks: BackgroundTasks, text: str, direction: str) -> None:
    if _generate_pending is None or _normalize_translation is None:
        return
    key = (direction, _normalize_translation(text))
    with _review_lock:
        if key in _pending_reviews or len(_pending_reviews) >= _MAX_PENDING_REVIEWS:
            return
        _pending_reviews.add(key)

    def generate() -> None:
        try:
            _generate_pending(text, direction)
        except Exception:
            log.exception("Translation review generation failed")
        finally:
            with _review_lock:
                _pending_reviews.discard(key)

    tasks.add_task(generate)


@_measured("translate", lambda r: r["status"])
def translate_text(
    text: str,
    direction: str,
    defer_review: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """direction is "en->roh" or "roh->en". Returns {translation, status, confidence}."""
    if _translate is None:
        return {"translation": None, "status": "uncertain", "confidence": 0.0, "stub": True}
    return {**_translate(text, direction, defer_review=defer_review), "stub": False}


@_measured(
    "pronunciation",
    lambda r: r.get("status") or ("scored" if r.get("score") is not None else "unscored"),
)
def score_audio(audio: BinaryIO, target_text: str) -> dict[str, Any]:
    """Returns PronunciationResult.to_dict() (plus ``stub``). Never raises for bad audio."""
    if _score is None:
        return {
            "score": None,
            "status": "scoring_unavailable",
            "feedback": "Pronunciation scoring is not available yet.",
            "feedback_code": "stub",
            "stub": True,
        }
    result = _score(audio, target_text)
    if hasattr(result, "to_dict"):
        result = result.to_dict()
    return {**result, "stub": False}
