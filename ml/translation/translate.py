"""Dictionary-first Rohingya-English translation with LLM fallback.

Looks up phrases in data/*.json and data/collections/*.json
(including alternative translations). Falls back to an LLM for
unsupported inputs and stores those for human review.
"""

import glob
import json
import os
import re
import threading
import unicodedata
from difflib import SequenceMatcher

from .model_fallback import PROVIDERS, generate, ModelUnavailable
from .review_translations import get_pending, save_pending

THRESHOLD = 0.85
DATA = os.path.join(os.path.dirname(__file__), "data")


def norm(s):
    s = unicodedata.normalize("NFKD", str(s).lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.replace("(not verified)", "").replace("'", "")
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", s).split())


def _entry_source(entry, filename):
    """Source attribution for a stored dictionary/approved entry."""
    ref = entry.get("source_reference") or {}
    if entry.get("source"):
        return entry["source"]
    if filename == "approved_translations.json" and ref.get("provider"):
        return ref["provider"]
    return "dictionary"


def _entry_verification(entry):
    status = entry.get("verification_status") or entry.get("validation_status", "")

    if status in ("approved", "native_verified", "community_verified"):
        return "approved"

    return "pending_review"


def _load():
    # Each pair: (english, rohingya, source, verification_status)
    pairs = []

    # data/*.json plus domain collections in data/collections/
    for path in sorted(glob.glob(os.path.join(DATA, "**", "*.json"), recursive=True)):
        # Pending translations are not approved dictionary entries.
        filename = os.path.basename(path)
        if filename == "pending_translations.json":
            continue

        with open(path, encoding="utf-8") as f:
            entries = json.load(f)["entries"]

        for e in entries:
            ex = e.get("example_sentence") or {}
            source = _entry_source(e, filename)
            verification = _entry_verification(e)
            alts = [
                (a.get("english"), a.get("rohingya"))
                for a in e.get("alternative_translations") or []
            ]

            for en, roh in (
                (e["english_meaning"]["word"], e.get("rohingya_text")),
                (ex.get("english"), ex.get("rohingya")),
                *alts,
            ):
                if en and roh:
                    pairs.append((
                        en,
                        roh.replace("(not verified)", "").strip(),
                        source,
                        verification,
                    ))

    return pairs


PAIRS = _load()
_NORMALIZED_PAIRS = [
    ((norm(pair[0]), norm(pair[1])), pair) for pair in PAIRS
]
_EXACT_PAIRS = ({}, {})
for normalized, pair in _NORMALIZED_PAIRS:
    for src, key in enumerate(normalized):
        _EXACT_PAIRS[src].setdefault(key, []).append(pair)

_pending_write_lock = threading.Lock()


def _configured_provider():
    return os.getenv("TRANSLATION_PROVIDER", "").strip().lower()


def _call_model(text, direction):
    provider = _configured_provider()

    if provider not in PROVIDERS:
        return None

    try:
        translation = generate(text, direction, provider)
        return translation, provider
    except ModelUnavailable:
        return None


def generate_pending(text, direction):
    """Generate and store an unverified candidate for human review."""
    model_result = _call_model(text, direction)
    if model_result is not None:
        translation, provider = model_result
        try:
            with _pending_write_lock:
                save_pending(text, translation, direction, provider)
        except (OSError, ValueError, json.JSONDecodeError) as e:
            print(f"Could not save pending translation: {e}")
    return model_result


def translate(text, direction, *, defer_review=None):
    def out(
        t,
        s,
        c=0.0,
        source="dictionary",
        verification_status="pending_review",
        needs_review=False,
        alternatives=None,
    ):
        result = {
            "translation": t,
            "status": s,
            "confidence": None if c is None else round(c, 2),
            "source": source,
            "verification_status": verification_status,
            "needs_review": needs_review,
        }
        if alternatives is not None:
            result["alternatives"] = alternatives
        return result

    try:
        if direction not in ("en->roh", "roh->en"):
            return out(None, "failed")

        if not isinstance(text, str) or not norm(text):
            return out(None, "failed")

        src, dst = (0, 1) if direction == "en->roh" else (1, 0)
        q = norm(text)

        top_matches = _EXACT_PAIRS[src].get(q)
        best_score = 1.0
        if top_matches is None:
            top_matches, best_score = [], 0.0
            for normalized, pair in _NORMALIZED_PAIRS:
                matcher = SequenceMatcher(None, q, normalized[src])
                if matcher.real_quick_ratio() < best_score or matcher.quick_ratio() < best_score:
                    continue
                score = matcher.ratio()
                if score > best_score:
                    top_matches, best_score = [pair], score
                elif score == best_score and score > 0:
                    top_matches.append(pair)

        if top_matches and best_score >= THRESHOLD:
            best = top_matches[0]
            # Distinct translations among tied best matches.
            alternatives = []
            seen = set()
            for pair in top_matches:
                key = norm(pair[dst])
                if key and key not in seen:
                    seen.add(key)
                    alternatives.append(pair[dst])

            if len(alternatives) > 1:
                # Ambiguous: do not pick one, and do not call the LLM.
                return out(
                    None,
                    "uncertain",
                    best_score,
                    source=best[2],
                    verification_status=best[3],
                    needs_review=best[3] == "pending_review",
                    alternatives=alternatives,
                )

            return out(
                alternatives[0],
                "ok",
                best_score,
                source=best[2],
                verification_status=best[3],
                needs_review=best[3] == "pending_review",
            )

        # 2. Reuse an existing pending translation.
        pending = get_pending(text, direction)

        if pending:
            provider = pending.get("source") or "llm"
            return out(
                pending["translation"],
                "uncertain",
                None,
                source=provider,
                verification_status="pending_review",
                needs_review=True,
            )

        # 3. The API can send the response before generating a review candidate.
        if defer_review is not None:
            if _configured_provider() in PROVIDERS:
                defer_review(text, direction)
            return out(None, "uncertain", best_score)

        model_result = generate_pending(text, direction)
        if model_result is not None:
            translation, provider = model_result
            return out(
                translation,
                "uncertain",
                None,
                source=provider,
                verification_status="pending_review",
                needs_review=True,
            )

        return out(None, "uncertain", best_score)

    except Exception as e:
        print(f"Translation error: {type(e).__name__}: {e}")
        return out(None, "failed")
