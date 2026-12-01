"""Tests for ml.speech.review_db on a real Postgres: the backend's recordings table.

They write rows and deletion-log entries, so they only run when asked:

    cd backend && docker compose up -d db
    RWC_DB_TESTS=1 .venv/bin/python -m pytest ml/speech/tests/test_review_db.py -q

Each test uses its own speaker id and removes its rows and log entries afterwards.
"""

import io
import math
import os
import uuid
import wave
from types import SimpleNamespace

import numpy as np
import pytest

pytest.importorskip("psycopg")  # the ml CI job doesn't install the backend's packages

from ml.speech import HIGH_CONFIDENCE, LOW_CONFIDENCE, transcribe  # noqa: E402
from ml.speech.review import ReviewError  # noqa: E402
from ml.speech.review_db import DbReviewQueue, main  # noqa: E402
from ml.speech.transcribe import SAMPLE_RATE  # noqa: E402

CONSENT = dict(consent_version="v1", consent_uses=["scorer_evaluation"])


def _wav() -> bytes:
    t = np.arange(int(1.5 * SAMPLE_RATE)) / SAMPLE_RATE
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes((0.3 * np.sin(2 * np.pi * 220 * t) * 32767).astype(np.int16).tobytes())
    return buf.getvalue()


class FakeModel:
    def __init__(self, confidence):
        self.confidence = confidence

    def transcribe(self, audio, **kwargs):
        s = SimpleNamespace(start=0.0, end=1.0, text="ami dactor sai", avg_logprob=math.log(self.confidence),
                            no_speech_prob=0.0, compression_ratio=1.2)  # fmt: skip
        return iter([s]), SimpleNamespace(language="bn", language_probability=0.6)


AUDIO = _wav()
LOW = LOW_CONFIDENCE - 0.1
HIGH = min(HIGH_CONFIDENCE + 0.05, 1.0)


def result_at(confidence, attempt=1):
    return transcribe(AUDIO, "bn", model=FakeModel(confidence), attempt=attempt)


@pytest.fixture
def speaker():
    return f"T{uuid.uuid4().hex[:12]}"


@pytest.fixture
def q(tmp_path, speaker):
    if not os.getenv("RWC_DB_TESTS"):
        pytest.skip("writes to Postgres; set RWC_DB_TESTS=1 with backend's db running")
    queue = DbReviewQueue(tmp_path / "bucket")
    yield queue
    with queue._conn() as conn:
        conn.execute("DELETE FROM recordings WHERE speaker_id=%s", (speaker,))
        conn.execute("DELETE FROM recording_deletions WHERE speaker_id=%s", (speaker,))


def save(q, speaker, confidence=LOW, **kw):
    return q.save(AUDIO, result_at(confidence, kw.pop("attempt", 1)), speaker_id=speaker, ext="wav",
                  **{**CONSENT, **kw})  # fmt: skip


def db_row(q, clip_id):
    key = q.bucket.get(clip_id)["storage_key"]
    with q._conn() as conn:
        return conn.execute(
            "SELECT status, purpose, consent_uses, consent_version, take, word_id FROM recordings "
            "WHERE storage_key=%s",
            (key,),
        ).fetchone()


def mine(q, speaker, status=None):
    return [r for r in q.items(status) if r["speaker_id"] == speaker]


# --------------------------------------------------------------------------- saving


def test_low_confidence_clip_becomes_a_research_row_with_its_consent(q, speaker):
    clip_id = save(q, speaker, attempt=2, word_id="w_doctor")
    assert db_row(q, clip_id) == ("unvalidated", "research", ["scorer_evaluation"], "v1", 2, "w_doctor")
    [item] = mine(q, speaker)
    assert item["clip_id"] == clip_id and item["in_bucket"]
    assert q.bucket.audio_path(clip_id).read_bytes() == AUDIO


def test_confident_or_unconsented_clips_never_reach_the_database(q, speaker):
    assert save(q, speaker, confidence=HIGH) is None
    assert save(q, speaker, consent_uses=["reference_audio"]) is None
    assert q.count_speaker(speaker) == 0
    assert not q.bucket.root.exists() or not any(q.bucket.root.iterdir())


# --------------------------------------------------------------------------- reviewing


def test_a_decision_is_final_and_is_kept_in_the_database(q, speaker):
    clip_id = save(q, speaker)
    q.verify(clip_id, "ami daktor sai", "R01")
    assert db_row(q, clip_id)[0] == "reviewed"
    assert q.bucket.get(clip_id)["reference"] == "ami daktor sai"
    with pytest.raises(ReviewError, match="already reviewed"):
        q.verify(clip_id, "something else", "R02")
    with pytest.raises(ReviewError, match="already reviewed"):
        q.reject(clip_id, "R02")


def test_a_failed_review_leaves_the_row_unvalidated(q, speaker):
    clip_id = save(q, speaker)
    with pytest.raises(ReviewError):
        q.verify(clip_id, "  ", "R01")  # empty transcript: the UPDATE must roll back
    assert db_row(q, clip_id)[0] == "unvalidated"
    q.reject(clip_id, "R01", note="not speech")
    assert db_row(q, clip_id)[0] == "rejected"


def test_export_writes_only_what_the_database_marks_reviewed(q, speaker, tmp_path):
    kept, other = save(q, speaker), save(q, speaker)
    q.verify(kept, "ami daktor sai", "R01")
    q.reject(other, "R01")
    manifest = tmp_path / "manifest.jsonl"
    assert q.export_manifest(manifest) == 1
    assert kept in manifest.read_text() and other not in manifest.read_text()


# --------------------------------------------------------------------------- deleting


def test_delete_removes_audio_and_rows_and_logs_it(q, speaker):
    ids = [save(q, speaker), save(q, speaker)]
    assert q.delete_speaker(speaker, via="pytest") == 2
    assert q.count_speaker(speaker) == 0
    assert not any(p.name != ".demo_queue" for p in q.bucket.root.iterdir())
    assert all(not (q.bucket.root / f"{i}.json").exists() for i in ids)
    logged = [row for row in q.deletions(50) if row[0] == speaker]
    assert logged and logged[0][1:3] == (2, "pytest")


def test_delete_refuses_when_audio_is_in_a_real_bucket(q, speaker):
    save(q, speaker)
    q.recordings.register_recording(speaker, f"rec/{speaker}/a.m4a", "v1", ["scorer_evaluation"], purpose="app")
    with pytest.raises(ReviewError, match="outside this queue"):
        q.delete_speaker(speaker)
    assert q.count_speaker(speaker) == 2  # nothing deleted


# --------------------------------------------------------------------------- CLI and setup


def test_cli_list_verify_delete(q, speaker, capsys):
    clip_id = save(q, speaker)
    root = str(q.bucket.root)
    assert main([root, "list", "--status", "unvalidated"]) == 0
    assert clip_id in capsys.readouterr().out
    assert main([root, "verify", clip_id, "ami daktor sai", "--reviewer", "R01"]) == 0
    assert main([root, "verify", clip_id, "again", "--reviewer", "R01"]) == 2
    assert main([root, "delete-speaker", speaker]) == 0
    assert "Re-run with --yes" in capsys.readouterr().out
    assert q.count_speaker(speaker) == 1
    assert main([root, "delete-speaker", speaker, "--yes"]) == 0
    assert q.count_speaker(speaker) == 0


def test_unreachable_database_says_how_to_start_it(monkeypatch, tmp_path):
    monkeypatch.setenv("POSTGRES_HOST", "127.0.0.1")
    monkeypatch.setenv("POSTGRES_PORT", "1")  # nothing listens there
    with pytest.raises(ReviewError, match="docker compose up -d db"):
        DbReviewQueue(tmp_path / "bucket")
