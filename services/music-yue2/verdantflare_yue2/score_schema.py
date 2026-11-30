"""Lead-sheet score schema validation, diagnostics, and ABC conversion for SheetSage2 + YuE2."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class ScoreValidationError(ValueError):
    """Raised when a score payload violates the lead-sheet schema contract."""


@dataclass(frozen=True)
class ScoreDiagnostics:
    note_count: int
    chord_count: int
    beat_count: int
    duration_seconds: float
    bpm: float
    key: str
    pitch_min: int
    pitch_max: int
    octave_jump_warnings: list[dict[str, Any]]
    silent_gap_warnings: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "note_count": self.note_count,
            "chord_count": self.chord_count,
            "beat_count": self.beat_count,
            "duration_seconds": round(self.duration_seconds, 3),
            "bpm": round(self.bpm, 2),
            "key": self.key,
            "pitch_range": [self.pitch_min, self.pitch_max],
            "octave_jump_warnings": self.octave_jump_warnings,
            "silent_gap_warnings": self.silent_gap_warnings,
        }


def validate_score_payload(payload: Any, *, require_reviewed_stage: bool = False) -> ScoreDiagnostics:
    """Validate lead-sheet JSON structure, monotonic timelines, and bounds."""
    if not isinstance(payload, dict):
        raise ScoreValidationError("score payload must be a JSON object")

    schema_version = str(payload.get("schema_version") or "").strip()
    if schema_version not in ("1.0", "score.v1"):
        raise ScoreValidationError("unsupported or missing schema_version (expected '1.0')")

    if require_reviewed_stage:
        stage = str(payload.get("score_stage") or "").strip().lower()
        if stage != "reviewed":
            raise ScoreValidationError("score_stage must be 'reviewed' for cover generation")

    duration = payload.get("duration_seconds")
    if isinstance(duration, bool) or not isinstance(duration, (int, float)) or duration <= 0:
        raise ScoreValidationError("duration_seconds must be a positive number")
    duration_f = float(duration)

    bpm = payload.get("bpm")
    if isinstance(bpm, bool) or not isinstance(bpm, (int, float)) or not (20.0 <= float(bpm) <= 300.0):
        raise ScoreValidationError("bpm must be a number in [20, 300]")
    bpm_f = float(bpm)

    key = str(payload.get("key") or "").strip()
    if not key:
        raise ScoreValidationError("key must be a non-empty string")

    beats = payload.get("beats")
    if not isinstance(beats, list) or len(beats) == 0:
        raise ScoreValidationError("beats must be a non-empty list")
    prev_beat = -1.0
    for idx, b in enumerate(beats):
        val = b.get("time") if isinstance(b, dict) else b
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ScoreValidationError(f"beats[{idx}] must be numeric")
        bf = float(val)
        if bf < 0.0 or bf > duration_f + 1e-3:
            raise ScoreValidationError(f"beats[{idx}]={bf} out of [0, {duration_f}]")
        if bf <= prev_beat:
            raise ScoreValidationError(f"beats timeline must be strictly increasing at index {idx}")
        prev_beat = bf

    notes = payload.get("notes")
    if not isinstance(notes, list) or len(notes) == 0:
        raise ScoreValidationError("notes must be a non-empty list")
    prev_onset = -1.0
    prev_pitch: int | None = None
    prev_offset = 0.0
    pitches: list[int] = []
    octave_warnings: list[dict[str, Any]] = []
    silent_warnings: list[dict[str, Any]] = []
    for idx, item in enumerate(notes):
        if not isinstance(item, dict):
            raise ScoreValidationError(f"notes[{idx}] must be an object")
        start = item.get("start")
        end = item.get("end")
        pitch = item.get("pitch")
        if isinstance(start, bool) or not isinstance(start, (int, float)):
            raise ScoreValidationError(f"notes[{idx}].start must be numeric")
        if isinstance(end, bool) or not isinstance(end, (int, float)):
            raise ScoreValidationError(f"notes[{idx}].end must be numeric")
        if isinstance(pitch, bool) or not isinstance(pitch, int) or not (0 <= pitch <= 127):
            raise ScoreValidationError(f"notes[{idx}].pitch must be an integer in [0, 127]")
        sf, ef = float(start), float(end)
        if sf < 0.0 or ef <= sf or ef > duration_f + 1e-3:
            raise ScoreValidationError(f"notes[{idx}] has invalid interval [{sf}, {ef}] for duration {duration_f}")
        if sf < prev_onset:
            raise ScoreValidationError(f"notes timeline must be non-decreasing at index {idx}")
        if prev_pitch is not None and abs(pitch - prev_pitch) >= 12:
            octave_warnings.append(
                {
                    "index": idx,
                    "time": round(sf, 3),
                    "prev_pitch": prev_pitch,
                    "pitch": pitch,
                    "semitone_jump": pitch - prev_pitch,
                }
            )
        if idx > 0 and sf - prev_offset >= 4.0:
            silent_warnings.append(
                {
                    "start": round(prev_offset, 3),
                    "end": round(sf, 3),
                    "gap_seconds": round(sf - prev_offset, 3),
                }
            )
        pitches.append(pitch)
        prev_onset = sf
        prev_offset = max(prev_offset, ef)
        prev_pitch = pitch

    chords = payload.get("chords")
    if not isinstance(chords, list) or len(chords) == 0:
        raise ScoreValidationError("chords must be a non-empty list")
    prev_chord_start = -1.0
    for idx, item in enumerate(chords):
        if not isinstance(item, dict):
            raise ScoreValidationError(f"chords[{idx}] must be an object")
        start = item.get("start")
        end = item.get("end")
        symbol = str(item.get("symbol") or "").strip()
        if not symbol:
            raise ScoreValidationError(f"chords[{idx}].symbol must be non-empty")
        if isinstance(start, bool) or not isinstance(start, (int, float)):
            raise ScoreValidationError(f"chords[{idx}].start must be numeric")
        if isinstance(end, bool) or not isinstance(end, (int, float)):
            raise ScoreValidationError(f"chords[{idx}].end must be numeric")
        sf, ef = float(start), float(end)
        if sf < 0.0 or ef <= sf or ef > duration_f + 1e-3:
            raise ScoreValidationError(f"chords[{idx}] has invalid interval [{sf}, {ef}] for duration {duration_f}")
        if sf <= prev_chord_start:
            raise ScoreValidationError(f"chords timeline must be strictly increasing at index {idx}")
        prev_chord_start = sf

    abc = payload.get("abc")
    if abc is not None and not isinstance(abc, str):
        raise ScoreValidationError("abc must be a string when provided")

    return ScoreDiagnostics(
        note_count=len(notes),
        chord_count=len(chords),
        beat_count=len(beats),
        duration_seconds=duration_f,
        bpm=bpm_f,
        key=key,
        pitch_min=min(pitches),
        pitch_max=max(pitches),
        octave_jump_warnings=octave_warnings,
        silent_gap_warnings=silent_warnings,
    )


def extract_abc_for_yue2(payload: dict[str, Any], *, cot: str = "melody") -> str:
    """Return ABC string for YuE2Pipeline, preferring melody_abc when cot='melody'."""
    if cot == "melody":
        mel = str(payload.get("melody_abc") or "").strip()
        if mel:
            return mel
    abc = str(payload.get("abc") or "").strip()
    if abc:
        return abc
    # Synthesize minimal valid ABC header + melody tokens from validated notes if absent
    key = str(payload.get("key") or "C:major").split(":")[0]
    bpm = int(round(float(payload.get("bpm") or 80.0)))
    pitch_names = ["C", "^C", "D", "^D", "E", "F", "^F", "G", "^G", "A", "^A", "B"]
    tokens: list[str] = []
    for n in payload.get("notes") or []:
        p = int(n["pitch"])
        name = pitch_names[p % 12]
        octave = (p // 12) - 1
        if octave <= 3:
            tok = name + ("," * (4 - octave))
        elif octave == 4:
            tok = name
        elif octave == 5:
            tok = name.lower()
        else:
            tok = name.lower() + ("'" * (octave - 5))
        tokens.append(tok)
    body = " ".join(tokens[:256]) or "C D E F"
    return f"X:1\nM:4/4\nL:1/8\nQ:1/4={bpm}\nK:{key}\n{body}\n"
