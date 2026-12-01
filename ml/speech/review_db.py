"""The review queue on the backend's database: rows in Postgres, audio in a bucket.

``ReviewQueue`` (review.py) keeps everything in a folder. This keeps the same clips as rows
in the backend's ``recordings`` table, so review and deletion run on the database the API
uses, through the backend's own code:

- save: the audio and its review record go to the bucket (locally, a folder standing in
  for ``rwc-research-audio``), and the row is added with the backend's
  ``register_recording()``, which checks consent again.
- verify / reject: the row moves from ``unvalidated`` once. The UPDATE only matches an
  unvalidated row, so two reviewers can't both decide. What the reviewer heard stays in
  the bucket record, because the table has no column for it.
- delete-speaker: the backend's ``delete_speaker_recordings()``, the code the data holder
  runs in production. It deletes the audio first, then the rows, in one transaction, and
  logs the deletion in ``recording_deletions``.

Postgres settings come from the environment (POSTGRES_HOST, POSTGRES_USER, ...), or else
from backend/.env. So on a laptop running ``docker compose up -d db`` in backend/, there's
nothing to set. Command line::

    python -m ml.speech.review_db speech_demo/research_audio list
    python -m ml.speech.review_db speech_demo/research_audio verify <clip_id> "what was said" --reviewer R01
    python -m ml.speech.review_db speech_demo/research_audio reject <clip_id> --reviewer R01 --note "not usable"
    python -m ml.speech.review_db speech_demo/research_audio export manifest.jsonl
    python -m ml.speech.review_db speech_demo/research_audio delete-speaker S007 [--yes]
    python -m ml.speech.review_db speech_demo/research_audio deletions
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence

from .review import _CLIP_ID, KEY_PREFIX, STATUSES, ReviewError, ReviewQueue, _check_speaker_id
from .transcribe import AudioInput, TranscriptionResult

BACKEND = Path(__file__).resolve().parents[2] / "backend"
START_DB = "cd backend && docker compose up -d db"


def _load_backend_env() -> None:
    """Fill in POSTGRES_* from backend/.env if they aren't set (the host side of compose)."""
    env = BACKEND / ".env"
    if not env.is_file():
        return
    values = {}
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = re.split(r"\s+#", value, maxsplit=1)[0].strip().strip("\"'")
    for key in ("POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB"):
        if values.get(key):
            os.environ.setdefault(key, values[key])
    if values.get("POSTGRES_HOST_PORT"):
        os.environ.setdefault("POSTGRES_PORT", values["POSTGRES_HOST_PORT"])


def _backend() -> tuple[Any, Any]:
    """Import the backend's ``app.db`` and ``app.recordings``, which aren't on the path."""
    if (BACKEND / "app" / "__init__.py").is_file() and str(BACKEND) not in sys.path:
        sys.path.insert(0, str(BACKEND))
        stale = sys.modules.get("app")
        if stale is not None and getattr(stale, "__file__", None) is None:
            del sys.modules["app"]  # the Expo app/ folder, picked up as a namespace package
    from app import db, recordings

    return db, recordings


class _FolderStore:
    """Stands in for the research bucket: delete(key) removes the audio and its record."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def delete(self, key: str) -> None:
        name = Path(key).name  # never leaves the folder, whatever the key says
        (self.root / name).unlink(missing_ok=True)
        stem = Path(name).stem
        if _CLIP_ID.match(stem):
            (self.root / f"{stem}.json").unlink(missing_ok=True)


class DbReviewQueue:
    """Same methods as ReviewQueue, with the backend's ``recordings`` table as the record."""

    def __init__(self, bucket_dir: str | os.PathLike) -> None:
        _load_backend_env()
        self.bucket = ReviewQueue(bucket_dir)
        self.db, self.recordings = _backend()
        self._schema_ready = False
        if not self.db.ping():
            host = f"{os.getenv('POSTGRES_HOST', 'localhost')}:{os.getenv('POSTGRES_PORT', '5432')}"
            raise ReviewError(f"can't reach Postgres at {host}. Start it with: {START_DB}")

    @contextmanager
    def _conn(self) -> Iterator[Any]:
        with self.db._connect() as conn:  # commits on success, rolls back on an exception
            if not self._schema_ready:
                self.db.ensure_vocabulary_schema(conn)
                self._schema_ready = True
            yield conn

    # ------------------------------------------------------------------ saving

    def save(self, audio: AudioInput, result: TranscriptionResult, **kwargs: Any) -> Optional[str]:
        """Same arguments and rules as ReviewQueue.save. Returns the clip_id, or None."""
        clip_id = self.bucket.save(audio, result, **kwargs)
        if clip_id is None:
            return None
        r = self.bucket.get(clip_id)
        try:
            self.recordings.register_recording(
                r["speaker_id"], r["storage_key"], r["consent_version"], r["consent_uses"],
                word_id=r["word_id"], take=r["take"], purpose="research",
            )  # fmt: skip
        except BaseException:
            _FolderStore(self.bucket.root).delete(r["storage_key"])  # no row, no audio left over
            raise
        return clip_id

    def word_id(self, source_id: str) -> Optional[str]:
        """The dictionary entry's id in the database, from its source id (e.g. 'greeting_020')."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT id FROM vocabulary_words WHERE source_id=%s ORDER BY id LIMIT 1", (source_id,)
            ).fetchone()
        return row[0] if row else None

    # ------------------------------------------------------------------ reading

    def items(self, status: Optional[str] = None) -> list[dict[str, Any]]:
        """This queue's rows, oldest first, merged with what the bucket record says.

        The status comes from the database. ``in_bucket`` is False when the audio is gone.
        """
        if status is not None and status not in STATUSES:
            raise ReviewError(f"status must be one of {STATUSES}")
        sql = (
            "SELECT speaker_id, word_id, take, storage_key, status FROM recordings "
            "WHERE purpose='research' AND storage_key LIKE %s"
        )
        params: list[Any] = [f"{KEY_PREFIX}/%"]
        if status:
            sql += " AND status=%s"
            params.append(status)
        with self._conn() as conn:
            rows = conn.execute(sql + " ORDER BY id", params).fetchall()
        out = []
        for speaker_id, word_id, take, key, row_status in rows:
            clip_id = Path(key).stem
            try:
                record = self.bucket.get(clip_id)
            except ReviewError:
                record = {}
            out.append({**record, "clip_id": clip_id, "speaker_id": speaker_id, "word_id": word_id,
                        "take": take, "storage_key": key, "status": row_status,
                        "in_bucket": bool(record)})  # fmt: skip
        return out

    def count_speaker(self, speaker_id: str) -> int:
        """Every recording the database holds for this speaker, in any queue or bucket."""
        return self.recordings.count_recordings(_check_speaker_id(speaker_id))

    def deletions(self, limit: int = 10) -> list[tuple]:
        with self._conn() as conn:
            return conn.execute(
                "SELECT speaker_id, recordings_deleted, requested_via, completed_at "
                "FROM recording_deletions ORDER BY id DESC LIMIT %s",
                (limit,),
            ).fetchall()

    # ------------------------------------------------------------------ reviewing

    def _decide(self, clip_id: str, status: str, apply: Any) -> dict[str, Any]:
        key = self.bucket.get(clip_id)["storage_key"]
        with self._conn() as conn:
            row = conn.execute(
                "UPDATE recordings SET status=%s WHERE storage_key=%s AND status='unvalidated' RETURNING id",
                (status, key),
            ).fetchone()
            if row is None:
                now = conn.execute("SELECT status FROM recordings WHERE storage_key=%s", (key,)).fetchone()
                raise ReviewError(f"clip {clip_id} is already {now[0]}" if now else f"clip {clip_id} isn't in the database")
            return apply()  # the bucket record; if this raises, the UPDATE rolls back

    def verify(self, clip_id: str, reference: str, reviewer_id: str, note: Optional[str] = None) -> dict[str, Any]:
        return self._decide(clip_id, "reviewed", lambda: self.bucket.verify(clip_id, reference, reviewer_id, note))

    def reject(self, clip_id: str, reviewer_id: str, note: Optional[str] = None) -> dict[str, Any]:
        return self._decide(clip_id, "rejected", lambda: self.bucket.reject(clip_id, reviewer_id, note))

    # ------------------------------------------------------------------ out

    def export_manifest(self, path: str | os.PathLike) -> int:
        """Reviewed clips (by the database's status) as an ml.eval manifest."""
        reviewed = [r["clip_id"] for r in self.items("reviewed") if r["in_bucket"]]
        return self.bucket.export_manifest(path, only=reviewed)

    def delete_speaker(self, speaker_id: str, via: str = "cli") -> int:
        """Delete a speaker's clips with the backend's deletion code. Returns the count.

        Refuses if the speaker has recordings that aren't in this queue: their audio is in
        a real bucket, which only ``python -m app.recordings`` can reach.
        """
        _check_speaker_id(speaker_id)
        with self._conn() as conn:
            elsewhere = conn.execute(
                "SELECT count(*) FROM recordings WHERE speaker_id=%s "
                "AND NOT (purpose='research' AND storage_key LIKE %s)",
                (speaker_id, f"{KEY_PREFIX}/%"),
            ).fetchone()[0]
        if elsewhere:
            raise ReviewError(
                f"{speaker_id} has {elsewhere} recording(s) outside this queue; "
                "delete them with python -m app.recordings and the real buckets"
            )
        store = _FolderStore(self.bucket.root)
        return self.recordings.delete_speaker_recordings(speaker_id, {"research": store}, requested_via=via)


# --------------------------------------------------------------------------- CLI


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml.speech.review_db",
                                 description="Review queue on the backend's Postgres recordings table.")  # fmt: skip
    ap.add_argument("bucket", help="folder standing in for the research-audio bucket")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("list", help="show this queue's rows in the database")
    ls.add_argument("--status", choices=STATUSES, help="only this status (default: all)")
    v = sub.add_parser("verify", help="record what was actually said")
    v.add_argument("clip_id")
    v.add_argument("reference")
    v.add_argument("--reviewer", required=True, help="pseudonymous reviewer ID")
    v.add_argument("--note")
    rj = sub.add_parser("reject", help="mark a clip unusable")
    rj.add_argument("clip_id")
    rj.add_argument("--reviewer", required=True)
    rj.add_argument("--note")
    ex = sub.add_parser("export", help="write reviewed clips as an ml.eval manifest")
    ex.add_argument("manifest")
    d = sub.add_parser("delete-speaker", help="delete every recording for one speaker")
    d.add_argument("speaker_id")
    d.add_argument("--yes", action="store_true", help="actually delete (default: preview)")
    sub.add_parser("deletions", help="show the deletion log (recording_deletions)")
    args = ap.parse_args(argv)

    try:
        q = DbReviewQueue(args.bucket)
        if args.cmd == "list":
            items = q.items(args.status)
            for r in items:
                asr = r.get("asr") or {}
                conf = f"{asr['confidence']:.2f}" if asr.get("confidence") is not None else "-"
                print(f"{r['clip_id']}  {r['speaker_id']:<8} take {r['take']}  {r['status']:<11} conf {conf}  "
                      f"expected {r.get('expected_text')!r}  heard {asr.get('text')!r}  "
                      f"word_id {r['word_id'] or '-'}{'' if r['in_bucket'] else '  (audio missing)'}")  # fmt: skip
            print(f"{len(items)} {args.status or 'clip(s)'} in the database")
        elif args.cmd == "verify":
            q.verify(args.clip_id, args.reference, args.reviewer, args.note)
            print(f"{args.clip_id} reviewed")
        elif args.cmd == "reject":
            q.reject(args.clip_id, args.reviewer, args.note)
            print(f"{args.clip_id} rejected")
        elif args.cmd == "export":
            print(f"wrote {q.export_manifest(args.manifest)} reviewed clips to {args.manifest}")
        elif args.cmd == "delete-speaker":
            if not args.yes:
                n = q.count_speaker(args.speaker_id)
                print(f"{n} recording(s) for {args.speaker_id}. Re-run with --yes to delete them.")
            else:
                print(f"deleted {q.delete_speaker(args.speaker_id)} recording(s) for {args.speaker_id}")
        elif args.cmd == "deletions":
            for speaker_id, n, via, at in q.deletions():
                print(f"{at:%Y-%m-%d %H:%M:%S %Z}  {speaker_id:<8} {n} deleted  via {via}")
    except ValueError as e:  # ReviewError and the backend's consent/ID checks
        print(e, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
