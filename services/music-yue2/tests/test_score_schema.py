from __future__ import annotations

import pytest

from verdantflare_yue2.score_schema import ScoreValidationError, extract_abc_for_yue2, validate_score_payload


def _valid_score(stage: str = "reviewed") -> dict:
    return {
        "schema_version": "1.0",
        "score_stage": stage,
        "duration_seconds": 60.0,
        "bpm": 64.0,
        "key": "Bb:major",
        "beats": [0.0, 0.9375, 1.875],
        "notes": [
            {"start": 0.0, "end": 0.9, "pitch": 65, "velocity": 90},
            {"start": 0.95, "end": 1.8, "pitch": 77, "velocity": 92},
        ],
        "chords": [
            {"start": 0.0, "end": 4.0, "symbol": "Bb"},
            {"start": 4.0, "end": 8.0, "symbol": "Gm"},
        ],
        "abc": "X:1\nK:Bb\n\"Bb\"F2 G2 |\n",
        "melody_abc": "X:1\nK:Bb\nF2 G2 |\n",
    }


def test_validate_score_detects_octave_jump() -> None:
    diag = validate_score_payload(_valid_score("raw"), require_reviewed_stage=False)
    assert diag.note_count == 2
    assert diag.chord_count == 2
    assert len(diag.octave_jump_warnings) == 1
    assert diag.octave_jump_warnings[0]["semitone_jump"] == 12


def test_validate_score_rejects_raw_when_reviewed_required() -> None:
    with pytest.raises(ScoreValidationError, match="reviewed"):
        validate_score_payload(_valid_score("raw"), require_reviewed_stage=True)


def test_validate_score_rejects_non_monotonic_beats_and_out_of_bounds() -> None:
    bad = _valid_score("reviewed")
    bad["beats"] = [0.0, 1.5, 1.0]
    with pytest.raises(ScoreValidationError, match="strictly increasing"):
        validate_score_payload(bad)

    bad2 = _valid_score("reviewed")
    bad2["notes"][0]["end"] = 65.0
    with pytest.raises(ScoreValidationError, match="invalid interval"):
        validate_score_payload(bad2)


def test_extract_abc_prefers_melody_for_melody_cot() -> None:
    score = _valid_score("reviewed")
    assert '"Bb"' not in extract_abc_for_yue2(score, cot="melody")
    assert '"Bb"' in extract_abc_for_yue2(score, cot="full")
