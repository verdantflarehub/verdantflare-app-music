# Upstream Notices (`music-yue2`)

This service packages inference wrappers around the following upstream open-source models from the Multimodal Art Projection (M-A-P) community:

- `m-a-p/YuE2-3B` — License: `CC-BY-NC-4.0` (Non-Commercial)
- `m-a-p/YuE2-Vae` — License: `CC-BY-NC-4.0` (Non-Commercial)
- `m-a-p/SheetSage2` — License: `CC-BY-NC-4.0` (Non-Commercial)
- `m-a-p/MERT-v2-FullSong` — Base encoder adapter dependency for `SheetSage2`

Model weights are NOT baked into the container image; they are pre-provisioned offline onto the 5090 `local-nvme` persistent volume (`/models/yue2`). Commercial deployment requires separate upstream commercial licensing or replacement models.
