"""Isolated subprocess worker for m-a-p/YuE2-3B + m-a-p/YuE2-Vae score-conditioned cover."""
from __future__ import annotations

import argparse
import gc
import json
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
import wave
from typing import Any

from .score_schema import extract_abc_for_yue2, validate_score_payload


def _write_pcm24_stereo_wav(path: Path, *, duration_seconds: float, sample_rate: int = 48000) -> None:
    """Write a clean 48 kHz / 24-bit stereo sine-chord WAV (used by mock backend for unit tests)."""
    total_frames = max(1, int(round(duration_seconds * sample_rate)))
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(3)  # 24-bit PCM
        wf.setframerate(sample_rate)
        chunk_frames = 4096
        max_amp = 0.25 * (2**23 - 1)
        written = 0
        while written < total_frames:
            n = min(chunk_frames, total_frames - written)
            buf = bytearray(n * 6)
            for i in range(n):
                t = (written + i) / sample_rate
                val = math.sin(2.0 * math.pi * 261.63 * t) * 0.5 + math.sin(2.0 * math.pi * 329.63 * t) * 0.5
                sample = int(max(-8388607, min(8388607, round(val * max_amp))))
                b3 = struct.pack("<i", sample)[:3]
                off = i * 6
                buf[off : off + 3] = b3
                buf[off + 3 : off + 6] = b3
            wf.writeframes(bytes(buf))
            written += n


def _transcode_to_pcm24_48k_stereo(src: Path, dst: Path, *, max_duration_seconds: float | None = None) -> None:
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(src),
    ]
    if max_duration_seconds is not None and max_duration_seconds > 0:
        cmd.extend(["-t", f"{max_duration_seconds:.3f}"])
    cmd.extend(
        [
            "-ar",
            "48000",
            "-ac",
            "2",
            "-c:a",
            "pcm_s24le",
            str(dst),
        ]
    )
    subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def run_cover(
    *,
    score_json_path: Path,
    lyrics: str,
    instructions: str,
    model_dir: Path,
    vae_dir: Path,
    output_wav: Path,
    cot: str = "melody",
    seed: int = 831001,
    max_duration_seconds: float = 60.0,
    voice_prefix_path: Path | None = None,
    backend_mode: str = "real",
) -> dict[str, Any]:
    score_payload = json.loads(score_json_path.read_text(encoding="utf-8"))
    validate_score_payload(score_payload, require_reviewed_stage=True)
    abc_text = extract_abc_for_yue2(score_payload, cot=cot)
    peak_vram_bytes = 0

    if backend_mode == "mock":
        dur = max(1.0, min(float(max_duration_seconds), 5.0))
        _write_pcm24_stereo_wav(output_wav, duration_seconds=dur, sample_rate=48000)
    else:
        import torch
        from yue2 import YuE2Pipeline

        device = "cuda" if torch.cuda.is_available() else "cpu"
        if device == "cuda":
            torch.cuda.reset_peak_memory_stats()
        pipe = YuE2Pipeline.from_pretrained(
            str(model_dir),
            vae=str(vae_dir),
            device=device,
            progress=False,
        )
        try:
            kwargs: dict[str, Any] = {
                "style": instructions,
                "lyrics": lyrics,
                "abc": abc_text,
                "cot": cot,
                "seed": int(seed),
            }
            # Pass optional voice prefix only when supported by the installed yue2_infer version
            if voice_prefix_path is not None and voice_prefix_path.is_file():
                import inspect

                sig = inspect.signature(pipe.__call__)
                for candidate_kw in ("voice_prefix", "audio_prompt", "prompt_audio"):
                    if candidate_kw in sig.parameters:
                        kwargs[candidate_kw] = str(voice_prefix_path)
                        break
            song = pipe(**kwargs)
            raw_flac = output_wav.with_suffix(".raw.flac")
            song.save(str(raw_flac))
            if device == "cuda":
                peak_vram_bytes = int(torch.cuda.max_memory_allocated())
            _transcode_to_pcm24_48k_stereo(raw_flac, output_wav, max_duration_seconds=max_duration_seconds)
            try:
                raw_flac.unlink(missing_ok=True)
            except OSError:
                pass
        finally:
            try:
                pipe.close()
            except Exception:
                pass
            del pipe
            gc.collect()
            if device == "cuda":
                torch.cuda.empty_cache()

    return {
        "output_wav": str(output_wav),
        "sample_rate": 48000,
        "bit_depth": 24,
        "channels": 2,
        "cot": cot,
        "seed": int(seed),
        "peak_vram_bytes": peak_vram_bytes,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="YuE2 score-conditioned cover worker")
    parser.add_argument("--config-json", required=True)
    parser.add_argument("--meta-json", required=True)
    args = parser.parse_args(argv)
    cfg = json.loads(Path(args.config_json).read_text(encoding="utf-8"))
    meta = run_cover(
        score_json_path=Path(cfg["score_json_path"]),
        lyrics=str(cfg["lyrics"]),
        instructions=str(cfg["instructions"]),
        model_dir=Path(cfg["model_dir"]),
        vae_dir=Path(cfg["vae_dir"]),
        output_wav=Path(cfg["output_wav"]),
        cot=str(cfg.get("cot") or "melody"),
        seed=int(cfg.get("seed") or 831001),
        max_duration_seconds=float(cfg.get("max_duration_seconds") or 60.0),
        voice_prefix_path=Path(cfg["voice_prefix_path"]) if cfg.get("voice_prefix_path") else None,
        backend_mode=str(cfg.get("backend_mode") or os.environ.get("YUE2_BACKEND_MODE", "real")),
    )
    Path(args.meta_json).write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
