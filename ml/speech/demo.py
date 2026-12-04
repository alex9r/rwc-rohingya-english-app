"""Retry demo: six clips, one for each thing the app can do after a recording.

    python -m ml.speech.demo                 # writes speech_demo/
    python -m ml.speech.demo --db            # review queue in the backend's Postgres
    python -m ml.speech.demo --out my_demo --model small

It makes the clips (``<out>/clips/``, MP3 and WAV, which Google Slides can play), runs each
through ``transcribe()``, prints what the app does next, walks one clip through three tries,
and puts the clips a reviewer should check into a demo review queue
(``<out>/review_queue/``), so review and deletion can be shown live with
``python -m ml.speech.review``. With ``--db`` the queue is the backend's ``recordings``
table instead (start Postgres with ``docker compose up -d db`` in backend/, and seed it
so the clips link to dictionary entries); the audio goes to ``<out>/research_audio/``, and
``python -m ml.speech.review_db`` reviews and deletes. ``<out>/results.md`` is the table
for the slides.

The clips are synthetic: Luna's English TTS greeting placeholders from ``data/audio``, one
sentence from the macOS ``say`` voice, and two made-up failures. None is a real person's
voice. They show the retry logic, not accuracy on Rohingya.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import numpy as np

from .review import ReviewError, ReviewQueue
from .transcribe import DEFAULT_MODEL, HIGH_CONFIDENCE, LOW_CONFIDENCE, MAX_ATTEMPTS, SAMPLE_RATE, load_audio, transcribe

REPO = Path(__file__).resolve().parents[2]
GREETINGS = REPO / "data" / "audio"
ACCEPT_SENTENCE = "Can you tell me where the bus stop is?"
SPEAKER = "DEMO01"  # pseudonymous, like the app's speaker ids
_QUEUE_MARKER = ".demo_queue"  # only a folder carrying this is ever cleared

# What the app shows for each action and reason (docs/transcription-api-contract.md).
APP_SAYS = {
    "accept": "uses the text, moves on",
    "confirm": '"Did you say …?" (Yes / No)',
    "fallback": "stops asking: pick from a list, or skip",
    "retry_later": "speech recognition is busy, try again soon",
}
HINTS = {
    "low_confidence": "say it a little slower, closer to the phone",
    "no_speech": "we didn't hear anything, check the microphone",
    "too_short": "keep holding the button while you speak",
}


def _write_wav(path: Path, samples: np.ndarray) -> None:
    pcm = (np.clip(samples, -1, 1) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm.tobytes())


def _say(path: Path) -> None:
    if not shutil.which("say"):
        raise SystemExit("clip 1 needs the macOS 'say' voice; pass --accept-clip with a clear recording instead")
    cmd = ["say", "--file-format=WAVE", f"--data-format=LEI16@{SAMPLE_RATE}", "-o", str(path), ACCEPT_SENTENCE]
    if subprocess.run(["say", "-v", "Samantha", *cmd[1:]], capture_output=True).returncode:
        subprocess.run(cmd, check=True)  # Samantha not installed: default voice


def _greeting(n: str) -> Callable[[Path], None]:
    return lambda dest: shutil.copyfile(GREETINGS / f"greeting_{n}_en_tts_placeholder.mp3", dest)


def _silence(dest: Path) -> None:
    _write_wav(dest, np.zeros(2 * SAMPLE_RATE))


def _cut_short(dest: Path) -> None:
    """The first 0.2 s of 'Hello': a user letting go of the button too early."""
    samples = load_audio(GREETINGS / "greeting_001_en_tts_placeholder.mp3")
    start = int(np.argmax(np.abs(samples) > 0.02))
    _write_wav(dest, samples[start : start + SAMPLE_RATE // 5])


@dataclass
class Clip:
    file: str
    expected: Optional[str]
    story: str
    make: Callable[[Path], None]
    word: Optional[str] = None  # vocabulary_words.source_id, linked in --db mode


CLIPS = [
    Clip("1_accept_bus_stop.wav", ACCEPT_SENTENCE,
         "Clear sentence: accepted first time, no retry.", _say),
    Clip("2_confirm_greet.mp3", "Greet",
         "Unsure and wrong ('Agreed'): the app checks with the user instead of guessing.",
         _greeting("020"), "greeting_020"),
    Clip("3_ask_repeat_speak.mp3", "Speak",
         "Low confidence and wrong ('and speak'): asked to repeat; try 3 stops asking. Kept for review.",
         _greeting("024"), "greeting_024"),
    Clip("4_low_but_right_family.mp3", "Family",
         "Heard right but scored low: a repeat for nothing. Why the cutoffs are re-tuned from reviewed clips.",
         _greeting("017"), "greeting_017"),
    Clip("5_no_speech_silence.wav", None,
         "Two seconds of silence: rejected before Whisper runs, so it can't invent words.", _silence),
    Clip("6_too_short.wav", "Hello",
         "Button let go too early (0.2 s of 'Hello'): too short to hold a word.", _cut_short),
]  # fmt: skip


def _norm(text: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9' ]", "", (text or "").lower()).strip()


def _app_says(r) -> str:
    return APP_SAYS.get(r.action.value) or f'"Please say that again" + hint: {HINTS.get(r.reason, r.reason)}'


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ml.speech.demo", description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", default="speech_demo", help="output folder (default: speech_demo)")
    ap.add_argument("--model", default=DEFAULT_MODEL, help=f"faster-whisper model (default: {DEFAULT_MODEL})")
    ap.add_argument("--language", default="en", help="Whisper language (default: en; the clips are English)")
    ap.add_argument("--accept-clip", help="use this recording for clip 1 instead of the macOS voice")
    ap.add_argument("--db", action="store_true",
                    help="keep the review queue in the backend's Postgres (docker compose up -d db in backend/)")
    args = ap.parse_args(argv)

    out = Path(args.out)
    clips_dir = out / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    print(f"Model {args.model}, language {args.language}, cutoffs HIGH {HIGH_CONFIDENCE} / LOW {LOW_CONFIDENCE}\n")

    rows, results = [], {}
    for clip in CLIPS:
        path = clips_dir / clip.file
        if clip.file.startswith("1_") and args.accept_clip:
            path = clips_dir / f"1_accept{Path(args.accept_clip).suffix}"
            shutil.copyfile(args.accept_clip, path)
        else:
            clip.make(path)
        r = transcribe(path, args.language, model_size=args.model)
        results[clip.file[0]] = (path, r)
        right = "-" if clip.expected is None or not r.ok else ("yes" if _norm(r.text) == _norm(clip.expected) else "**no**")
        conf = f"{r.confidence:.2f}" if r.ok else "-"
        level = r.confidence_level.value if r.confidence_level else r.status.value
        rows.append(f"| {path.name} | {clip.expected or '(silence)'} | {r.text or '-'} | {right} | {conf} | {level} "
                    f"| `{r.action.value}` | {_app_says(r)} | {clip.story} |")

    table = "\n".join([
        "| Clip | Expected | Heard | Right? | Confidence | Level | Action | App shows | Story |",
        "|---|---|---|---|---|---|---|---|---|",
        *rows,
    ])  # fmt: skip
    print(table)

    path3, _ = results["3"]
    tries = [transcribe(path3, args.language, model_size=args.model, attempt=a) for a in range(1, MAX_ATTEMPTS + 1)]
    walk = "  ->  ".join(f"try {a}: {r.action.value}" for a, r in enumerate(tries, 1))
    print(f"\nSame clip three times ({path3.name}):  {walk}")

    # A fresh demo queue each run. Never touch a folder this script didn't create.
    qdir = out / ("research_audio" if args.db else "review_queue")
    if qdir.exists() and not (qdir / _QUEUE_MARKER).exists():
        raise SystemExit(f"{qdir} exists and isn't a demo queue; pick another --out")
    if args.db:
        from .review_db import DbReviewQueue  # needs the backend's packages (psycopg)

        try:
            q = DbReviewQueue(qdir)
            if stale := q.count_speaker(SPEAKER):  # rows left by the last run
                q.delete_speaker(SPEAKER, via="demo reset")
                print(f"\nCleared {stale} row(s) for {SPEAKER} left by the last demo run (logged as 'demo reset')")
        except ReviewError as e:
            raise SystemExit(e) from None
    if qdir.exists():
        shutil.rmtree(qdir)
    qdir.mkdir(parents=True)
    (qdir / _QUEUE_MARKER).touch()
    if not args.db:
        q = ReviewQueue(qdir)
    consent = {"consent_version": "demo-v1", "spoken_language": "en", "model": args.model}

    def save(n: str, speaker: str = SPEAKER, uses=("scorer_evaluation",), force: bool = False):
        path, r = results[n]
        clip = CLIPS[int(n) - 1]
        word_id = q.word_id(clip.word) if args.db and clip.word else None
        return q.save(path, r, speaker_id=speaker, consent_uses=uses, expected_text=clip.expected,
                      word_id=word_id, force=force, **consent)  # fmt: skip

    where = "the backend's recordings table" if args.db else "a folder"
    print(f"\nReview queue in {where} (only low-confidence clips, only with research consent):")
    print(f"  clip 1, high confidence           -> {save('1') or 'not kept'}")
    print(f"  clip 3, low confidence             -> kept {save('3')}")
    print(f"  clip 4, low confidence             -> kept {save('4')}")
    print(f"  clip 2, user said No to 'Agreed?'  -> kept {save('2', force=True)}")
    print(f"  clip 3, speaker without research consent -> {save('3', 'DEMO02', ('reference_audio',)) or 'not kept'}")

    (out / "results.md").write_text(
        f"# Retry demo results\n\nModel `{args.model}`, language `{args.language}`, "
        f"cutoffs HIGH {HIGH_CONFIDENCE} / LOW {LOW_CONFIDENCE}.\n\n{table}\n\n"
        f"Same clip three times ({path3.name}): {walk}\n",
        encoding="utf-8",
    )
    print(f"\nClips for the slides: {clips_dir}/   Table: {out / 'results.md'}")
    print("\nShow review and deletion live:")
    tool = "review_db" if args.db else "review"
    for cmd in ("list", 'verify <clip_id> "Speak" --reviewer R01',
                'reject <clip_id> --reviewer R01 --note "not usable"',
                f"export {out}/manifest.jsonl", f"delete-speaker {SPEAKER}", f"delete-speaker {SPEAKER} --yes",
                *(["deletions"] if args.db else [])):  # fmt: skip
        print(f"  python -m ml.speech.{tool} {qdir} {cmd}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
