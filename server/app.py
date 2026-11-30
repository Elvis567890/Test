from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import struct
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

from cryptography.fernet import Fernet
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
import jwt
import numpy as np

try:
    import redis.asyncio as aioredis
except Exception:
    aioredis = None

try:
    import librosa
except Exception:
    librosa = None

try:
    import onnxruntime as ort
except Exception:
    ort = None


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


APP_VERSION = os.getenv("APP_VERSION", "0.5.0")
REAL_ANALYSIS = _env_bool("REAL_ANALYSIS", False)
MODELS_DIR = os.getenv("MODELS_DIR", "./models")
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
REDIS_FALLBACK_MEMORY = _env_bool("REDIS_FALLBACK_MEMORY", True)
SESSION_TTL_SEC = int(os.getenv("SESSION_TTL_SEC", "3600"))
MAX_CONCURRENT_SESSIONS = int(os.getenv("MAX_CONCURRENT_SESSIONS", "64"))
RATE_LIMIT_PER_SEC = int(os.getenv("RATE_LIMIT_PER_SEC", "150"))
DEV_AUTH_ALLOW_ANON = _env_bool("DEV_AUTH_ALLOW_ANON", False)
JWT_SECRET = os.getenv("JWT_SECRET", "")
JWT_PUBLIC_KEY = os.getenv("JWT_PUBLIC_KEY", "")
DEVICE_TOKENS = {t.strip() for t in os.getenv("DEVICE_TOKENS", "").split(",") if t.strip()}
OPTIN_DATA_DIR = os.getenv("OPTIN_DATA_DIR", "./data/training_optin")
OPTIN_FERNET_KEY = os.getenv("OPTIN_FERNET_KEY", "")
MAX_RETENTION_DAYS = 30
CONFIDENCE_THRESHOLD = 0.50


class JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        body: Dict[str, Any] = {
            "ts_ms": int(time.time() * 1000),
            "level": record.levelname,
            "event": record.getMessage(),
        }
        for attr in ("session_id", "latency_ms", "p50_ms", "p95_ms", "code"):
            if hasattr(record, attr):
                body[attr] = getattr(record, attr)
        return json.dumps(body)


logger = logging.getLogger("ai_live_band.server")
logger.setLevel(logging.INFO)
_sh = logging.StreamHandler()
_sh.setFormatter(JsonLogFormatter())
logger.handlers = [_sh]


class EphemeralSessionStore:
    def __init__(self) -> None:
        self._mem: Dict[str, Dict[str, Any]] = {}
        self._redis = None

    async def connect(self) -> None:
        if aioredis is not None:
            try:
                self._redis = aioredis.from_url(REDIS_URL, decode_responses=True)
                await self._redis.ping()
                return
            except Exception:
                self._redis = None
        if not REDIS_FALLBACK_MEMORY:
            raise RuntimeError("Redis unavailable and REDIS_FALLBACK_MEMORY is disabled")

    async def close(self) -> None:
        if self._redis is not None:
            await self._redis.aclose()

    async def save(self, session_id: str, state: Dict[str, Any]) -> None:
        record = dict(state)
        record["_expires_at"] = time.time() + SESSION_TTL_SEC
        if self._redis is not None:
            await self._redis.setex(f"alb:sess:{session_id}", SESSION_TTL_SEC, json.dumps(record))
        else:
            self._mem[session_id] = record

    async def purge(self, session_id: str) -> None:
        if self._redis is not None:
            await self._redis.delete(f"alb:sess:{session_id}")
        self._mem.pop(session_id, None)
        safe_id = os.path.basename(session_id)
        opt_dir = os.path.join(OPTIN_DATA_DIR, safe_id)
        if os.path.isdir(opt_dir):
            for fname in os.listdir(opt_dir):
                try:
                    os.remove(os.path.join(opt_dir, fname))
                except OSError:
                    pass
            try:
                os.rmdir(opt_dir)
            except OSError:
                pass


StyleClassifierFn = Callable[[np.ndarray, str], Dict[str, Any]]


def default_style_classifier(samples: np.ndarray, preferred_style: str) -> Dict[str, Any]:
    return {"label": "unknown", "confidence": 0.0, "fallback": "unknown"}


class RealAnalysisEngine:
    def __init__(self, models_dir: str, style_fn: Optional[StyleClassifierFn] = None) -> None:
        self.models_dir = models_dir
        self.style_fn = style_fn or default_style_classifier
        self.basic_pitch_session = None
        if ort is not None:
            model_path = os.path.join(models_dir, "basic_pitch.onnx")
            if os.path.isfile(model_path):
                self.basic_pitch_session = ort.InferenceSession(model_path, providers=["CPUExecutionProvider"])

    def analyze_chunk(self, pcm_bytes: bytes, sample_rate: int = 48000) -> Dict[str, Any]:
        if not pcm_bytes:
            return {
                "energy": 0.0,
                "bpm": 120.0,
                "tempo_conf": 0.0,
                "beat_phase_ms": 0,
                "tonic": "C",
                "mode": "major",
                "key_conf": 0.0,
                "chord": "?",
                "chord_conf": 0.0,
                "notes": [],
            }
        samples = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float32) / 32768.0
        rms = float(np.sqrt(np.mean(np.square(samples)))) if samples.size > 0 else 0.0
        energy = float(np.clip(rms * 4.0, 0.0, 1.0))

        bpm = 120.0
        tempo_conf = 0.0
        tonic = "C"
        mode = "major"
        key_conf = 0.0
        chord = "?"
        chord_conf = 0.0

        if librosa is not None and samples.size >= int(sample_rate * 0.25):
            onset_env = librosa.onset.onset_strength(y=samples, sr=sample_rate)
            if onset_env.size > 0:
                est = librosa.feature.tempo(onset_envelope=onset_env, sr=sample_rate)
                if len(est) > 0 and 40.0 <= float(est[0]) <= 240.0:
                    bpm = round(float(est[0]), 2)
                    tempo_conf = 0.65 if energy > 0.08 else 0.25
            chroma = librosa.feature.chroma_cqt(y=samples, sr=sample_rate)
            if chroma.size > 0:
                mean_c = np.mean(chroma, axis=1)
                idx = int(np.argmax(mean_c))
                names = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
                tonic = names[idx % 12]
                key_conf = 0.60 if energy > 0.08 else 0.20
                chord = tonic
                chord_conf = key_conf

        if tempo_conf < CONFIDENCE_THRESHOLD:
            bpm = 120.0
            tempo_conf = 0.0
        if key_conf < CONFIDENCE_THRESHOLD:
            tonic = "C"
            mode = "major"
            key_conf = 0.0
        if chord_conf < CONFIDENCE_THRESHOLD:
            chord = "?"
            chord_conf = 0.0

        notes: List[Dict[str, Any]] = []
        if self.basic_pitch_session is not None and samples.size >= 960:
            inp = self.basic_pitch_session.get_inputs()[0]
            shape = [d if isinstance(d, int) and d > 0 else 1 for d in inp.shape]
            arr = np.resize(samples, int(np.prod(shape))).reshape(shape).astype(np.float32)
            _ = self.basic_pitch_session.run(None, {inp.name: arr})

        return {
            "energy": round(energy, 3),
            "bpm": bpm,
            "tempo_conf": tempo_conf,
            "beat_phase_ms": 0,
            "tonic": tonic,
            "mode": mode,
            "key_conf": key_conf,
            "chord": chord,
            "chord_conf": chord_conf,
            "notes": notes,
        }

    def classify_style(self, pcm_bytes: bytes, preferred_style: str) -> Dict[str, Any]:
        samples = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float32) / 32768.0 if pcm_bytes else np.zeros(0, dtype=np.float32)
        out = self.style_fn(samples, preferred_style)
        conf = float(out.get("confidence", 0.0))
        label = str(out.get("label", "unknown"))
        if conf < CONFIDENCE_THRESHOLD or not label:
            return {"label": "unknown", "confidence": 0.0, "fallback": "unknown"}
        return {"label": label, "confidence": round(conf, 2), "fallback": "unknown"}


app = FastAPI(title="AI Live Band Server", version=APP_VERSION)
store = EphemeralSessionStore()
active_tasks: Dict[str, asyncio.Task] = {}
analysis_engine: Optional[RealAnalysisEngine] = None
fernet: Optional[Fernet] = None


def _build_fernet() -> Optional[Fernet]:
    if not OPTIN_FERNET_KEY:
        return None
    raw = OPTIN_FERNET_KEY.encode("utf-8")
    if len(raw) != 44:
        raw = base64.urlsafe_b64encode(hashlib.sha256(raw).digest())
    return Fernet(raw)


@app.on_event("startup")
async def on_startup() -> None:
    global analysis_engine, fernet
    await store.connect()
    fernet = _build_fernet()
    if REAL_ANALYSIS:
        analysis_engine = RealAnalysisEngine(MODELS_DIR)
    logger.info("server_started")


@app.on_event("shutdown")
async def on_shutdown() -> None:
    await store.close()


@app.get("/health")
async def health() -> Dict[str, Any]:
    return {
        "status": "ok",
        "real_analysis": REAL_ANALYSIS,
        "active_sessions": len(active_tasks),
    }


@app.get("/version")
async def version() -> Dict[str, Any]:
    return {
        "version": APP_VERSION,
        "real_analysis": REAL_ANALYSIS,
        "models_dir": MODELS_DIR,
    }


def _authorized(token: str) -> bool:
    if DEV_AUTH_ALLOW_ANON and not JWT_SECRET and not JWT_PUBLIC_KEY and not DEVICE_TOKENS:
        return True
    if not token:
        return False
    if token in DEVICE_TOKENS:
        return True
    if JWT_PUBLIC_KEY:
        try:
            jwt.decode(token, JWT_PUBLIC_KEY, algorithms=["RS256"])
            return True
        except Exception:
            return False
    if JWT_SECRET:
        try:
            jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
            return True
        except Exception:
            return False
    return False


def _parse_binary_frame(raw: bytes) -> Optional[tuple[Dict[str, Any], bytes]]:
    if len(raw) < 4:
        return None
    hlen = struct.unpack(">I", raw[:4])[0]
    if hlen <= 0 or 4 + hlen > len(raw):
        return None
    try:
        header = json.loads(raw[4:4 + hlen].decode("utf-8"))
    except Exception:
        return None
    return header, raw[4 + hlen:]


def _persist_optin_audio(session_id: str, seq: int, payload: bytes, retention_days: int) -> None:
    if fernet is None or not payload:
        return
    clamped_days = max(1, min(MAX_RETENTION_DAYS, retention_days))
    safe_id = os.path.basename(session_id)
    folder = os.path.join(OPTIN_DATA_DIR, safe_id)
    os.makedirs(folder, exist_ok=True)
    envelope = json.dumps({
        "seq": seq,
        "retention_days": clamped_days,
        "expires_at_ms": int(time.time() * 1000) + clamped_days * 86400 * 1000,
    }).encode("utf-8") + b"\n" + base64.b64encode(payload)
    encrypted = fernet.encrypt(envelope)
    with open(os.path.join(folder, f"chunk_{seq:010d}.enc"), "wb") as fh:
        fh.write(encrypted)


async def _send_error(ws: WebSocket, session_id: str, code: str, message: str, fatal: bool = False) -> None:
    logger.warning("ws_error", extra={"session_id": session_id, "code": code})
    await ws.send_text(json.dumps({
        "type": "error",
        "session_id": session_id,
        "t_ms": int(time.time() * 1000),
        "code": code,
        "message": message,
        "fatal": fatal,
    }))


def _build_bar_accompaniment(
    bar_idx: int,
    valid_from_ms: int,
    valid_until_ms: int,
    bpm: float,
    tonic: str,
    mode: str,
    confident: bool,
    density: float,
) -> List[Dict[str, Any]]:
    beat_ms = 60000.0 / max(40.0, min(240.0, bpm))
    roots_cycle = [36, 43, 33, 41]
    triads_cycle = [
        [60, 64, 67],
        [55, 59, 62],
        [57, 60, 64],
        [53, 57, 60],
    ]
    if confident:
        tonic_semitone = {"C": 0, "C#": 1, "D": 2, "D#": 3, "E": 4, "F": 5,
                          "F#": 6, "G": 7, "G#": 8, "A": 9, "A#": 10, "B": 11}.get(tonic, 0)
        root_base = 36 + tonic_semitone
        third_semi = 3 if mode == "minor" else 4
        roots_cycle = [root_base, root_base + 7, root_base + 9, root_base + 5]
        triads_cycle = [
            [root_base + 24, root_base + 24 + third_semi, root_base + 31],
            [root_base + 31, root_base + 35, root_base + 38],
            [root_base + 33, root_base + 36, root_base + 40],
            [root_base + 29, root_base + 33, root_base + 36],
        ]

    slot = bar_idx % 4
    root_note = roots_cycle[slot]
    chord_notes = triads_cycle[slot]

    bass_notes = [
        {"pitch": root_note, "onset_ms": valid_from_ms, "dur_ms": int(beat_ms * 1.8), "vel": 0.8},
        {"pitch": root_note, "onset_ms": int(valid_from_ms + 2 * beat_ms), "dur_ms": int(beat_ms * 1.8), "vel": 0.78},
    ]
    drum_notes = [
        {"pitch": 36, "onset_ms": valid_from_ms, "dur_ms": 120, "vel": 0.9},
        {"pitch": 38, "onset_ms": int(valid_from_ms + beat_ms), "dur_ms": 120, "vel": 0.85},
        {"pitch": 36, "onset_ms": int(valid_from_ms + 2 * beat_ms), "dur_ms": 120, "vel": 0.9},
        {"pitch": 38, "onset_ms": int(valid_from_ms + 3 * beat_ms), "dur_ms": 120, "vel": 0.85},
    ]
    if density >= 0.35:
        for b in range(4):
            drum_notes.append({"pitch": 42, "onset_ms": int(valid_from_ms + b * beat_ms), "dur_ms": 80, "vel": 0.55})

    chords_out = [
        {"pitch": n, "onset_ms": valid_from_ms, "dur_ms": int(beat_ms * 3.8), "vel": 0.65}
        for n in chord_notes
    ]
    return [
        {"instrument": "bass", "notes": bass_notes},
        {"instrument": "drums", "notes": drum_notes},
        {"instrument": "chords", "notes": chords_out},
    ]


@app.websocket("/ws/session")
async def websocket_session(ws: WebSocket) -> None:
    auth_hdr = ws.headers.get("authorization", "")
    token = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ws.query_params.get("token", "")
    if not _authorized(token):
        await ws.close(code=4401)
        return

    if len(active_tasks) >= MAX_CONCURRENT_SESSIONS:
        await ws.close(code=4429)
        return

    await ws.accept()
    session_id = str(uuid.uuid4())
    state: Dict[str, Any] = {
        "session_id": session_id,
        "consent": False,
        "contribute_to_training": False,
        "retention_days": 7,
        "codec": "pcm_s16le",
        "sample_rate": 48000,
        "channels": 1,
        "preferred_style": "auto",
        "density": 0.7,
        "last_seq": 0,
        "bpm": 120.0,
        "tempo_conf": 0.0,
        "beat_phase_ms": 0,
        "tonic": "C",
        "mode": "major",
        "key_conf": 0.0,
        "chord": "?",
        "chord_conf": 0.0,
        "style_label": "unknown",
        "style_conf": 0.0,
        "energy": 0.0,
        "notes": [],
    }
    await store.save(session_id, state)

    stop_event = asyncio.Event()
    state_lock = asyncio.Lock()
    latencies: List[float] = []
    recent_msg_times: List[float] = []

    def _record_latency(ms: float) -> None:
        latencies.append(ms)
        if len(latencies) > 256:
            del latencies[:-256]
        if len(latencies) >= 10:
            ordered = sorted(latencies)
            p50 = ordered[len(ordered) // 2]
            p95 = ordered[int(len(ordered) * 0.95)]
            logger.info("latency_histogram", extra={
                "session_id": session_id,
                "latency_ms": round(ms, 2),
                "p50_ms": round(p50, 2),
                "p95_ms": round(p95, 2),
            })

    async def _emitter_loop() -> None:
        bar_idx = 0
        while not stop_event.is_set():
            t_start = time.perf_counter()
            now_ms = int(time.time() * 1000)

            async with state_lock:
                bpm = float(state.get("bpm", 120.0))
                tempo_conf = float(state.get("tempo_conf", 0.0))
                beat_phase_ms = int(state.get("beat_phase_ms", 0))
                tonic = str(state.get("tonic", "C"))
                mode = str(state.get("mode", "major"))
                key_conf = float(state.get("key_conf", 0.0))
                chord_sym = str(state.get("chord", "?"))
                chord_conf = float(state.get("chord_conf", 0.0))
                style_label = str(state.get("style_label", "unknown"))
                style_conf = float(state.get("style_conf", 0.0))
                energy = float(state.get("energy", 0.0))
                density = float(state.get("density", 0.7))
                notes_snap = list(state.get("notes", []))

            use_bpm = bpm if tempo_conf >= CONFIDENCE_THRESHOLD else 120.0
            use_tempo_conf = tempo_conf if tempo_conf >= CONFIDENCE_THRESHOLD else 0.0
            use_tonic = tonic if key_conf >= CONFIDENCE_THRESHOLD else "C"
            use_mode = mode if key_conf >= CONFIDENCE_THRESHOLD else "major"
            use_key_conf = key_conf if key_conf >= CONFIDENCE_THRESHOLD else 0.0
            use_chord = chord_sym if chord_conf >= CONFIDENCE_THRESHOLD else "?"
            use_chord_conf = chord_conf if chord_conf >= CONFIDENCE_THRESHOLD else 0.0
            use_style = style_label if style_conf >= CONFIDENCE_THRESHOLD else "unknown"
            use_style_conf = style_conf if style_conf >= CONFIDENCE_THRESHOLD else 0.0

            beat_ms = 60000.0 / max(40.0, min(240.0, use_bpm))
            bar_ms = beat_ms * 4.0
            min_lead_ms = max(400.0, beat_ms)

            target_bar = int((now_ms + min_lead_ms) // bar_ms) + 1
            valid_from_ms = int(target_bar * bar_ms)
            valid_until_ms = int(valid_from_ms + bar_ms)

            elapsed_check_ms = (time.perf_counter() - t_start) * 1000.0
            if (valid_from_ms - int(time.time() * 1000)) < min_lead_ms:
                target_bar += 1
                valid_from_ms = int(target_bar * bar_ms)
                valid_until_ms = int(valid_from_ms + bar_ms)

            confident_grid = (use_tempo_conf >= CONFIDENCE_THRESHOLD) and (use_key_conf >= CONFIDENCE_THRESHOLD)
            tracks = _build_bar_accompaniment(
                bar_idx=bar_idx,
                valid_from_ms=valid_from_ms,
                valid_until_ms=valid_until_ms,
                bpm=use_bpm,
                tonic=use_tonic,
                mode=use_mode,
                confident=confident_grid,
                density=density,
            )
            state_payload = {
                "type": "musical_state",
                "session_id": session_id,
                "t_ms": now_ms,
                "tempo": {"bpm": use_bpm, "confidence": use_tempo_conf, "beat_phase_ms": beat_phase_ms},
                "key": {"tonic": use_tonic, "mode": use_mode, "confidence": use_key_conf},
                "chords": [{"bar": bar_idx, "beat": 1, "symbol": use_chord, "confidence": use_chord_conf}],
                "style": {"label": use_style, "confidence": use_style_conf, "fallback": "unknown"},
                "energy": energy,
                "phrase_boundary_at_ms": valid_from_ms,
                "notes": notes_snap,
            }
            acc_payload = {
                "type": "accompaniment",
                "session_id": session_id,
                "format": "midi_events",
                "valid_from_ms": valid_from_ms,
                "valid_until_ms": valid_until_ms,
                "tracks": tracks,
            }

            _record_latency((time.perf_counter() - t_start) * 1000.0 + elapsed_check_ms)
            try:
                await ws.send_text(json.dumps(state_payload))
                await ws.send_text(json.dumps(acc_payload))
            except Exception:
                stop_event.set()
                break

            bar_idx += 1
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=0.5)
            except asyncio.TimeoutError:
                pass

    emitter_task = asyncio.create_task(_emitter_loop())
    active_tasks[session_id] = emitter_task

    try:
        while not stop_event.is_set():
            frame = await ws.receive()
            now_mono = time.monotonic()
            recent_msg_times = [t for t in recent_msg_times if now_mono - t <= 1.0]
            recent_msg_times.append(now_mono)
            if len(recent_msg_times) > RATE_LIMIT_PER_SEC:
                await _send_error(ws, session_id, "RATE_LIMIT_EXCEEDED", "Rate limit exceeded", fatal=False)
                continue

            if frame.get("type") == "websocket.disconnect":
                break

            if frame.get("bytes") is not None:
                parsed = _parse_binary_frame(frame["bytes"])
                if parsed is None:
                    await _send_error(ws, session_id, "INVALID_FRAME", "Invalid binary frame header", fatal=False)
                    continue
                hdr, payload = parsed
                if hdr.get("type") != "audio_chunk":
                    await _send_error(ws, session_id, "INVALID_FRAME", "Expected audio_chunk header", fatal=False)
                    continue
                if hdr.get("consent") is not True:
                    await _send_error(ws, session_id, "CONSENT_REQUIRED", "consent must be true", fatal=False)
                    continue

                async with state_lock:
                    sess_consent = state.get("consent") is True
                    opt_in = bool(hdr.get("contribute_to_training", False)) and bool(state.get("contribute_to_training", False))
                    ret_days = int(state.get("retention_days", 7))
                    seq = int(hdr.get("seq", state.get("last_seq", 0) + 1))
                    state["last_seq"] = seq
                    pref_style = str(state.get("preferred_style", "auto"))

                if not sess_consent:
                    await _send_error(ws, session_id, "CONSENT_REQUIRED", "Session consent is false", fatal=False)
                    continue

                if opt_in:
                    _persist_optin_audio(session_id, seq, payload, ret_days)

                if REAL_ANALYSIS and analysis_engine is not None and hdr.get("codec", "pcm_s16le") == "pcm_s16le":
                    t_ana = time.perf_counter()
                    sr_hdr = int(hdr.get("sample_rate", 48000))
                    ana_res, st_res = await asyncio.gather(
                        asyncio.to_thread(analysis_engine.analyze_chunk, payload, sr_hdr),
                        asyncio.to_thread(analysis_engine.classify_style, payload, pref_style),
                    )
                    _record_latency((time.perf_counter() - t_ana) * 1000.0)
                    async with state_lock:
                        state["energy"] = ana_res["energy"]
                        state["bpm"] = ana_res["bpm"]
                        state["tempo_conf"] = ana_res["tempo_conf"]
                        state["beat_phase_ms"] = ana_res["beat_phase_ms"]
                        state["tonic"] = ana_res["tonic"]
                        state["mode"] = ana_res["mode"]
                        state["key_conf"] = ana_res["key_conf"]
                        state["chord"] = ana_res["chord"]
                        state["chord_conf"] = ana_res["chord_conf"]
                        state["notes"] = ana_res["notes"]
                        state["style_label"] = st_res["label"]
                        state["style_conf"] = st_res["confidence"]
                    await store.save(session_id, state)

            elif frame.get("text") is not None:
                try:
                    obj = json.loads(frame["text"])
                except Exception:
                    await _send_error(ws, session_id, "INVALID_JSON", "Malformed JSON", fatal=False)
                    continue
                mtype = obj.get("type")
                if mtype == "session_start":
                    c_ok = obj.get("consent") is True
                    async with state_lock:
                        state["consent"] = c_ok
                        state["contribute_to_training"] = bool(obj.get("contribute_to_training", False)) and c_ok
                        state["retention_days"] = max(1, min(MAX_RETENTION_DAYS, int(obj.get("retention_days", 7))))
                        state["codec"] = str(obj.get("codec", "pcm_s16le"))
                        state["sample_rate"] = int(obj.get("sample_rate", 48000))
                        state["channels"] = int(obj.get("channels", 1))
                        state["preferred_style"] = str(obj.get("preferred_style", "auto"))
                        state["density"] = float(obj.get("density", 0.7))
                    await store.save(session_id, state)
                elif mtype == "resync_request":
                    async with state_lock:
                        bpm_now = float(state.get("bpm", 120.0))
                        t_conf = float(state.get("tempo_conf", 0.0))
                        phase_now = int(state.get("beat_phase_ms", 0))
                        last_s = int(state.get("last_seq", 0))
                    eff_bpm = bpm_now if t_conf >= CONFIDENCE_THRESHOLD else 120.0
                    beat_ms = 60000.0 / max(40.0, min(240.0, eff_bpm))
                    bar_ms = beat_ms * 4.0
                    now_ms = int(time.time() * 1000)
                    next_b = int(((now_ms // bar_ms) + 1) * bar_ms)
                    await ws.send_text(json.dumps({
                        "type": "resync_response",
                        "session_id": session_id,
                        "t_ms": now_ms,
                        "tempo": {"bpm": eff_bpm, "confidence": t_conf if t_conf >= CONFIDENCE_THRESHOLD else 0.0, "beat_phase_ms": phase_now},
                        "phrase_boundary_at_ms": next_b,
                        "accepted_seq": last_s,
                    }))
                elif mtype == "session_end":
                    stop_event.set()
                    break
                else:
                    await _send_error(ws, session_id, "UNKNOWN_TYPE", f"Unsupported message type: {mtype}", fatal=False)
    except WebSocketDisconnect:
        pass
    finally:
        stop_event.set()
        emitter_task.cancel()
        try:
            await emitter_task
        except asyncio.CancelledError:
            pass
        active_tasks.pop(session_id, None)
        await store.purge(session_id)
        logger.info("session_purged", extra={"session_id": session_id})
