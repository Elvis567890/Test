# AI Live Band

## Setup & Env Vars
- Server: `REAL_ANALYSIS` (`false`/`true`), `MODELS_DIR` (`./models`), `REDIS_URL`, `REDIS_FALLBACK_MEMORY` (`true`), `DEV_AUTH_ALLOW_ANON` (`false`), `JWT_SECRET` / `JWT_PUBLIC_KEY` / `DEVICE_TOKENS`, `OPTIN_FERNET_KEY`, `OPTIN_DATA_DIR`.
- Client runtime config (no secrets in binary): `AI_LIVE_BAND_WSS_URL`, `AI_LIVE_BAND_TOKEN`.

## Run Commands
- Smoke manifest (non-blocking): `python3 eval/eval.py --manifest eval/sample_manifest.json --mode smoke --min-clips 5`
- Deployment gate (15-25 clips): `python3 eval/eval.py --manifest eval/eval_manifest.json --mode gate`
- Server: `uvicorn server.app:app --host 0.0.0.0 --port 8765`

## Latency Measurement
- Server logs JSON `latency_histogram` with `p50_ms` and `p95_ms` per `session_id`.
- Client displays opt-in telemetry `p50` and `p95` without blocking UI.

## Dependencies, Licenses, Cost & Local Fallbacks
| Dependency | License | Cost | Local Fallback |
|---|---|---|---|
| JUCE 8.0.6 | GPLv3 / Commercial | Free open-source / paid comm | Local CMake build |
| TinySoundFont (`tsf.h`) | MIT | Free | Vendored header |
| SoundFont (`.sf2`) | Check SF2 license | Free | Bundled binary asset |
| IXWebSocket `v11.4.4` | BSD-3-Clause | Free | Offline local metronome |
| FastAPI + Uvicorn | MIT / BSD-3-Clause | Free | Local Python process |
| Redis | RSALv2/SSPL/BSD | Free self-hosted | `REDIS_FALLBACK_MEMORY=true` |
| PyJWT + cryptography | MIT / Apache-2 / BSD | Free | Local token check |
| NumPy | BSD-3-Clause | Free | Local CPU math |
| librosa | ISC | Free | 120 BPM / C major fallback |
| onnxruntime | MIT | Free | Default `"unknown"` / fallback |
