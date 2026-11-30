# VerdantFlare Music YuE2 Service

Score-conditioned music cover and lead-sheet transcription worker for the 5090 GPU cluster (`SheetSage2` + `YuE2-3B` + `YuE2-Vae`).

- **Control Plane**: FastAPI on port `8002` with non-blocking `/health` (`< 50 ms`) and `/ready` probes.
- **GPU Governance**: Station 6-tuple GPU grant validation, GPU UUID attestation, fail-closed durable fencing, and isolated subprocess execution for deterministic VRAM release between `SheetSage2` and `YuE2-3B/Vae`.
- **Upstream Weights License**: `CC-BY-NC-4.0` (non-commercial research and personal creative production only).
