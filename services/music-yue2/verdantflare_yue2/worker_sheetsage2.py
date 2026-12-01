"""Isolated subprocess worker for m-a-p/SheetSage2 lead-sheet transcription."""
from __future__ import annotations

import argparse
import gc
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import wave
from typing import Any

from .score_schema import validate_score_payload


def _probe_duration_seconds(audio_path: Path) -> float:
    try:
        out = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(audio_path),
            ],
            text=True,
            timeout=15,
        ).strip()
        val = float(out)
        if math.isfinite(val) and val > 0:
            return val
    except Exception:
        pass
    try:
        with wave.open(str(audio_path), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            if rate > 0 and frames > 0:
                return float(frames) / float(rate)
    except Exception:
        pass
    return 60.0


def _normalize_sheetsage2_result(
    raw_result: dict[str, Any],
    *,
    melody_only_abc: str,
    duration_seconds: float,
    source_audio_name: str,
) -> dict[str, Any]:
    events = raw_result.get("events") if isinstance(raw_result, dict) else None
    beats: list[float] = []
    notes: list[dict[str, Any]] = []
    chords: list[dict[str, Any]] = []
    key_label = "C:major"

    if isinstance(events, list):
        for ev in events:
            if not isinstance(ev, dict):
                continue
            etype = str(ev.get("type") or ev.get("kind") or "").lower()
            t = ev.get("time", ev.get("start"))
            if etype in ("beat", "downbeat") and isinstance(t, (int, float)):
                tf = float(t)
                if 0.0 <= tf <= duration_seconds:
                    beats.append(tf)
            elif etype == "key":
                val = str(ev.get("value") or ev.get("key") or ev.get("label") or "").strip()
                if val:
                    key_label = val
            elif etype == "chord":
                s = ev.get("start", ev.get("time"))
                e = ev.get("end")
                sym = str(ev.get("symbol") or ev.get("chord") or ev.get("value") or ev.get("label") or "").strip()
                if isinstance(s, (int, float)) and sym:
                    sf = max(0.0, min(float(s), duration_seconds))
                    ef = float(e) if isinstance(e, (int, float)) else min(duration_seconds, sf + 2.0)
                    ef = max(sf + 0.05, min(ef, duration_seconds))
                    chords.append({"start": round(sf, 4), "end": round(ef, 4), "symbol": sym})
            elif etype in ("note", "melody", "vocal_note"):
                s = ev.get("start", ev.get("onset", ev.get("time")))
                e = ev.get("end", ev.get("offset"))
                p = ev.get("pitch", ev.get("midi"))
                if isinstance(s, (int, float)) and isinstance(p, (int, float)):
                    sf = max(0.0, min(float(s), duration_seconds - 0.02))
                    ef = float(e) if isinstance(e, (int, float)) else min(duration_seconds, sf + 0.5)
                    ef = max(sf + 0.02, min(ef, duration_seconds))
                    notes.append(
                        {
                            "start": round(sf, 4),
                            "end": round(ef, 4),
                            "pitch": max(0, min(127, int(round(p)))),
                            "velocity": int(ev.get("velocity") or 90),
                        }
                    )

    beats = sorted(set(round(b, 4) for b in beats if 0.0 <= b <= duration_seconds))
    if len(beats) < 2:
        step = 0.75
        beats = [round(i * step, 4) for i in range(max(2, int(duration_seconds / step)))]
    if len(beats) >= 2:
        diffs = [beats[i + 1] - beats[i] for i in range(len(beats) - 1) if beats[i + 1] - beats[i] > 0.1]
        avg_diff = sum(diffs) / len(diffs) if diffs else 0.75
        bpm = max(30.0, min(240.0, 60.0 / avg_diff))
    else:
        bpm = 80.0

    # Ensure strictly increasing chord starts
    chords.sort(key=lambda c: c["start"])
    dedup_chords: list[dict[str, Any]] = []
    for c in chords:
        if not dedup_chords or c["start"] > dedup_chords[-1]["start"]:
            dedup_chords.append(c)
    if not dedup_chords:
        dedup_chords = [{"start": 0.0, "end": round(duration_seconds, 4), "symbol": key_label.split(":")[0]}]

    notes.sort(key=lambda n: (n["start"], n["end"]))
    if not notes:
        notes = [{"start": 0.0, "end": min(1.0, round(duration_seconds, 4)), "pitch": 60, "velocity": 80}]

    full_abc = str(raw_result.get("abc") or "").strip() if isinstance(raw_result, dict) else ""
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "score_stage": "raw",
        "source_audio_name": source_audio_name,
        "duration_seconds": round(duration_seconds, 4),
        "bpm": round(bpm, 2),
        "key": key_label,
        "beats": beats,
        "notes": notes,
        "chords": dedup_chords,
        "abc": full_abc or melody_only_abc,
        "melody_abc": melody_only_abc or full_abc,
    }
    diagnostics = validate_score_payload(payload, require_reviewed_stage=False)
    payload["diagnostics"] = diagnostics.to_dict()
    return payload


def run_transcribe(
    *,
    audio_path: Path,
    model_dir: Path,
    output_json: Path,
    backend_mode: str = "real",
) -> dict[str, Any]:
    duration = _probe_duration_seconds(audio_path)
    peak_vram_bytes = 0

    if backend_mode == "mock":
        payload = _normalize_sheetsage2_result(
            {
                "abc": "X:1\nM:4/4\nL:1/8\nQ:1/4=64\nK:Bb\n\"Bb\"F2 G2 A2 B2 | \"Gm\"d2 c2 B2 A2 |\n",
                "events": [
                    {"type": "key", "value": "Bb:major"},
                    {"type": "beat", "time": 0.0},
                    {"type": "beat", "time": 0.9375},
                    {"type": "beat", "time": 1.875},
                    {"type": "chord", "start": 0.0, "end": min(4.0, duration), "symbol": "Bb"},
                    {"type": "note", "start": 0.0, "end": min(0.9, duration), "pitch": 65},
                    {"type": "note", "start": min(0.95, duration * 0.5), "end": min(1.8, duration), "pitch": 67},
                ],
            },
            melody_only_abc="X:1\nM:4/4\nL:1/8\nQ:1/4=64\nK:Bb\nF2 G2 A2 B2 | d2 c2 B2 A2 |\n",
            duration_seconds=duration,
            source_audio_name=audio_path.name,
        )
    else:
        import torch
        from transformers import AutoConfig, AutoModel

        device = "cuda" if torch.cuda.is_available() else "cpu"
        if device == "cuda":
            torch.cuda.reset_peak_memory_stats()
        cfg = AutoConfig.from_pretrained(
            str(model_dir),
            trust_remote_code=True,
            local_files_only=True,
        )
        local_mert = model_dir.parent / "MERT-v2-FullSong"
        if local_mert.is_dir() and hasattr(cfg, "base_model_name_or_path"):
            cfg.base_model_name_or_path = str(local_mert)
            if hasattr(cfg, "base_model_revision"):
                cfg.base_model_revision = None
        model = AutoModel.from_pretrained(
            str(model_dir),
            config=cfg,
            trust_remote_code=True,
            local_files_only=True,
        ).eval().to(device)
        try:
            full_res = model.transcribe(str(audio_path))
            mel_res = model.transcribe(str(audio_path), melody_only=True)
            mel_abc = str(mel_res.get("abc") or "") if isinstance(mel_res, dict) else ""
            if device == "cuda":
                peak_vram_bytes = int(torch.cuda.max_memory_allocated())
            payload = _normalize_sheetsage2_result(
                full_res if isinstance(full_res, dict) else {},
                melody_only_abc=mel_abc,
                duration_seconds=duration,
                source_audio_name=audio_path.name,
            )
        finally:
            del model
            gc.collect()
            if device == "cuda":
                torch.cuda.empty_cache()

    output_json.parent.mkdir(parents=True, exist_ok=True)
    output_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "output_json": str(output_json),
        "peak_vram_bytes": peak_vram_bytes,
        "diagnostics": payload["diagnostics"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SheetSage2 transcription worker")
    parser.add_argument("--audio", required=True)
    parser.add_argument("--model-dir", required=True)
    parser.add_argument("--output-json", required=True)
    parser.add_argument("--meta-json", required=True)
    parser.add_argument("--backend-mode", default=os.environ.get("YUE2_BACKEND_MODE", "real"))
    args = parser.parse_args(argv)
    meta = run_transcribe(
        audio_path=Path(args.audio),
        model_dir=Path(args.model_dir),
        output_json=Path(args.output_json),
        backend_mode=args.backend_mode,
    )
    Path(args.meta_json).write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
