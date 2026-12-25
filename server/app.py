import asyncio
import json
import logging
import os
import sqlite3
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
import numpy as np
from fastapi import FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel

_SERVER_DIR = str(Path(__file__).resolve().parent)
if _SERVER_DIR not in sys.path:
    sys.path.insert(0, _SERVER_DIR)

from server.arranger import _normalize_plan_endpoint, build_arrangement_plan
from server.live_dsp import analyze_raw1_pcm, estimate_key_music21

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("afrinode.server")

APP_TOKEN = os.getenv("AFRINODE_ACCESS_TOKEN", "ai-live-band-2024")
DEFAULT_BYO_MRT3_URL = os.getenv("AFRINODE_BYO_MRT3_URL", "").strip()
DEFAULT_SIDECAR_PLAN_URL = os.getenv("AFRINODE_SIDECAR_PLAN_URL", "").strip()
DEFAULT_RAILWAY_PLAN_URL = "https://elvis567890-midi-railway-production.up.railway.app/plan"
DISABLE_ZEROGPU = os.getenv("AFRINODE_DISABLE_ZEROGPU", "1").strip().lower() in ("1", "true", "yes")
MIDI_SPACE_URL = os.getenv("MIDI_SPACE_URL", "").strip()
HF_TOKEN_ENV = os.getenv("HF_TOKEN", "").strip()
DB_PATH = Path(os.getenv("AFRINODE_DB_PATH", "/tmp/afrinode_sessions.db"))
GROOVE_LOCK_SEC = 2.5
TEMPO_RECONSTRUCT_BPM = 7.0
VOICE_HOLD_SEC = 1.8
MAX_CONCURRENT_SESSIONS = min(2, max(1, int(os.getenv("AFRINODE_MAX_SESSIONS", "2"))))
IDLE_SESSION_TTL_SEC = float(os.getenv("AFRINODE_IDLE_TTL_SEC", "120.0"))
WS_SIDECAR_WAIT_SEC = min(2.0, float(os.getenv("AFRINODE_WS_SIDECAR_WAIT_SEC", "2.0")))
SIDECAR_LIVE_TIMEOUT_SEC = float(os.getenv("AFRINODE_SIDECAR_TIMEOUT_SEC", "8.0"))
MIDI_CACHE_TTL_SEC = max(45.0, float(os.getenv("MIDI_CACHE_TTL_SEC", "180")))
MIDI_BUCKET_BPM = max(2.0, float(os.getenv("MIDI_BUCKET_BPM", "2.0")))
PLAN_PREFETCH_MAX_ENTRIES = max(1, int(os.getenv("PLAN_PREFETCH_MAX_ENTRIES", "8")))
PLAN_PREFETCH_TTL_SEC = max(15.0, float(os.getenv("PLAN_PREFETCH_TTL_SEC", "60.0")))
NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]

ROLE_GM_PROGRAMS: Dict[str, int] = {
    "bass": 33,
    "strings": 48,
    "pad": 48,
    "piano": 0,
    "lead": 66,
    "drums": 0,
}

RUNTIME_LINKS: Dict[str, str] = {
    "byo_mrt3_url": DEFAULT_BYO_MRT3_URL,
    "sidecar_plan_url": DEFAULT_SIDECAR_PLAN_URL,
}

STYLE_PRESETS: Dict[str, Dict[str, int]] = {
    "Gospel": {"drums": 0, "bass": 34, "piano": 0, "epiano": 4, "ac_guitar": 25, "el_guitar": 27, "organ": 16, "strings": 48, "pad": 89, "lead": 66, "perc": 114},
    "Contemporary Worship": {"drums": 0, "bass": 33, "piano": 0, "epiano": 5, "ac_guitar": 25, "el_guitar": 28, "organ": 18, "strings": 48, "pad": 91, "lead": 73, "perc": 112},
    "Traditional Worship": {"drums": 0, "bass": 32, "piano": 0, "epiano": 4, "ac_guitar": 24, "el_guitar": 27, "organ": 19, "strings": 49, "pad": 88, "lead": 71, "perc": 47},
    "Afro-Gospel": {"drums": 0, "bass": 33, "piano": 0, "epiano": 4, "ac_guitar": 25, "el_guitar": 27, "organ": 16, "strings": 48, "pad": 89, "lead": 65, "perc": 114},
    "Reggae": {"drums": 0, "bass": 33, "piano": 0, "epiano": 4, "ac_guitar": 24, "el_guitar": 27, "organ": 17, "strings": 48, "pad": 94, "lead": 72, "perc": 112},
    "Ballad": {"drums": 0, "bass": 32, "piano": 0, "epiano": 4, "ac_guitar": 24, "el_guitar": 27, "organ": 18, "strings": 48, "pad": 89, "lead": 73, "perc": 47},
    "Pop": {"drums": 0, "bass": 38, "piano": 0, "epiano": 5, "ac_guitar": 25, "el_guitar": 27, "organ": 16, "strings": 48, "pad": 90, "lead": 81, "perc": 112},
    "Rock": {"drums": 0, "bass": 34, "piano": 1, "epiano": 4, "ac_guitar": 25, "el_guitar": 29, "organ": 18, "strings": 48, "pad": 91, "lead": 30, "perc": 47},
    "Slow Worship": {"drums": 0, "bass": 32, "piano": 0, "epiano": 5, "ac_guitar": 24, "el_guitar": 27, "organ": 19, "strings": 48, "pad": 91, "lead": 73, "perc": 47},
}

_SIDECAR_LOCK = threading.Lock()
_SIDECAR_IN_FLIGHT: set[Tuple[int, int, int]] = set()
_SIDECAR_PLANS: Dict[Tuple[int, int, int], Tuple[float, Dict[str, Any]]] = {}
_LAST_SIDECAR_ERROR = "none"
_LAST_RAILWAY_HTTP_STATUS: Optional[int] = None

_PREFETCH_LOCK = threading.Lock()
_PREFETCH_IN_FLIGHT: set[str] = set()
PLAN_PREFETCH_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}


def _prune_bounded_cache_locked(
    cache: Dict[Any, Tuple[float, Any]],
    now: float,
    ttl_sec: float,
    max_entries: int,
) -> None:
    expired = [k for k, (ts, _) in cache.items() if (now - ts) > ttl_sec]
    for k in expired:
        cache.pop(k, None)
    while len(cache) >= max_entries:
        oldest_key = min(cache.keys(), key=lambda k: cache[k][0])
        cache.pop(oldest_key, None)


def _clamp_prog(val: Any, fallback: int) -> int:
    try:
        return max(0, min(127, int(val)))
    except (TypeError, ValueError):
        return max(0, min(127, int(fallback)))


def _program_for_channel(channel: int, raw_program: Any = None) -> int:
    if raw_program is not None:
        return _clamp_prog(raw_program, ROLE_GM_PROGRAMS["piano"])
    if channel == 9:
        return ROLE_GM_PROGRAMS["drums"]
    if channel == 1:
        return ROLE_GM_PROGRAMS["bass"]
    if channel in (7, 8, 13, 14):
        return ROLE_GM_PROGRAMS["strings"]
    if channel == 10:
        return ROLE_GM_PROGRAMS["lead"]
    return ROLE_GM_PROGRAMS["piano"]


def normalize_events_contract(events: Any) -> List[Dict[str, Any]]:
    if not isinstance(events, list):
        return []
    cleaned: List[Dict[str, Any]] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        item = dict(ev)
        ch = max(0, min(15, int(item.get("channel", item.get("ch", 0)) or 0)))
        if ch == 8 and item.get("role") == "drums":
            ch = 9
        item["channel"] = ch
        raw_prog = item.get("program", item.get("preset", item.get("prog")))
        item["program"] = _program_for_channel(ch, raw_prog)
        cleaned.append(item)
    return cleaned


def _sanitize_sidecar_url(url: str) -> str:
    cleaned = (url or "").strip()
    if not cleaned or "onrender.com" in cleaned or "hf.space" in cleaned:
        return ""
    return cleaned


def _active_byo_url() -> str:
    return _sanitize_sidecar_url(RUNTIME_LINKS.get("byo_mrt3_url") or DEFAULT_BYO_MRT3_URL)


def _active_sidecar_plan_url() -> str:
    url = _sanitize_sidecar_url(RUNTIME_LINKS.get("sidecar_plan_url") or DEFAULT_SIDECAR_PLAN_URL)
    if url:
        norm = _normalize_plan_endpoint(url) or url
        return norm[:-5] + "/plan" if norm.endswith("/plan/plan") else norm
    byo = _active_byo_url()
    if byo:
        norm = _normalize_plan_endpoint(byo) or byo
        return norm[:-5] + "/plan" if norm.endswith("/plan/plan") else norm
    return DEFAULT_RAILWAY_PLAN_URL


def _midi_bucket_key(tempo_bpm: float, bars: int, seed: int) -> Tuple[int, int, int]:
    step = max(2.0, MIDI_BUCKET_BPM)
    return (int(round(float(tempo_bpm) / step)), int(bars), int(seed))


def _build_railway_payload(tempo_bpm: float, bars: int, seed: int, vocal_meta: Dict[str, Any]) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "tempo_bpm": float(tempo_bpm),
        "bars": int(bars),
        "seed": int(seed),
    }
    for k in ("key", "chords", "energy", "onset_density", "chroma", "vocal_active"):
        if k in vocal_meta and vocal_meta[k] is not None:
            payload[k] = vocal_meta[k]
    return payload


def _call_railway_plan_sync(tempo_bpm: float, bars: int, seed: int, vocal_meta: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    global _LAST_SIDECAR_ERROR, _LAST_RAILWAY_HTTP_STATUS
    endpoint = _active_sidecar_plan_url()
    if not endpoint:
        _LAST_RAILWAY_HTTP_STATUS = None
        _LAST_SIDECAR_ERROR = "no railway plan URL configured"
        return None
    payload = _build_railway_payload(tempo_bpm, bars, seed, vocal_meta)
    try:
        req = urllib.request.Request(
            endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=max(SIDECAR_LIVE_TIMEOUT_SEC, 8.0)) as resp:
            _LAST_RAILWAY_HTTP_STATUS = getattr(resp, "status", 200)
            data = json.loads(resp.read().decode("utf-8"))
        _LAST_SIDECAR_ERROR = "none"
        return data if isinstance(data, dict) else None
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:240]
        _LAST_RAILWAY_HTTP_STATUS = int(exc.code)
        _LAST_SIDECAR_ERROR = f"HTTP {exc.code}: {body}"
        logger.warning("railway /plan HTTP error: %s", _LAST_SIDECAR_ERROR)
        return None
    except Exception as exc:
        _LAST_RAILWAY_HTTP_STATUS = None
        _LAST_SIDECAR_ERROR = f"{type(exc).__name__}: {exc}"
        logger.warning("railway /plan call failed: %s", _LAST_SIDECAR_ERROR)
        return None


async def fetch_railway_plan_awaited(
    tempo_bpm: float,
    bars: int,
    seed: int,
    vocal_meta: Dict[str, Any],
    timeout_sec: float = 8.0,
) -> Optional[Dict[str, Any]]:
    global _LAST_SIDECAR_ERROR, _LAST_RAILWAY_HTTP_STATUS
    endpoint = _active_sidecar_plan_url()
    if not endpoint:
        _LAST_RAILWAY_HTTP_STATUS = None
        _LAST_SIDECAR_ERROR = "no railway plan URL configured"
        return None
    key = _midi_bucket_key(tempo_bpm, bars, seed)
    now = time.monotonic()
    with _SIDECAR_LOCK:
        cached = _SIDECAR_PLANS.get(key)
        if cached is not None and (now - cached[0]) <= MIDI_CACHE_TTL_SEC:
            entry = dict(cached[1])
            entry["_cache_hit"] = True
            entry["elapsed_ms"] = 0.0
            entry["railway_http_status"] = _LAST_RAILWAY_HTTP_STATUS or 200
            return entry

    payload = _build_railway_payload(tempo_bpm, bars, seed, vocal_meta)
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(connect=5.0, read=timeout_sec, write=5.0, pool=5.0)) as client:
            resp = await client.post(endpoint, json=payload)
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
        _LAST_RAILWAY_HTTP_STATUS = int(resp.status_code)
        if resp.status_code != 200:
            _LAST_SIDECAR_ERROR = f"HTTP {resp.status_code}: {resp.text[:240]}"
            logger.warning("railway /plan awaited failed (%sms): %s", elapsed_ms, _LAST_SIDECAR_ERROR)
            return None
        data = resp.json()
        if not isinstance(data, dict) or not isinstance(data.get("events"), list) or not data["events"]:
            _LAST_SIDECAR_ERROR = "invalid or empty events from railway"
            return None
        _LAST_SIDECAR_ERROR = "none"
        with _SIDECAR_LOCK:
            _prune_bounded_cache_locked(
                _SIDECAR_PLANS,
                time.monotonic(),
                MIDI_CACHE_TTL_SEC,
                PLAN_PREFETCH_MAX_ENTRIES,
            )
            _SIDECAR_PLANS[key] = (time.monotonic(), dict(data))
        out = dict(data)
        out["_cache_hit"] = False
        out["elapsed_ms"] = elapsed_ms
        out["railway_http_status"] = 200
        return out
    except Exception as exc:
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
        _LAST_RAILWAY_HTTP_STATUS = None
        _LAST_SIDECAR_ERROR = f"{type(exc).__name__}: {exc}"
        logger.warning("railway /plan awaited exception (%sms): %s", elapsed_ms, _LAST_SIDECAR_ERROR)
        return None


def _background_railway_refresh(tempo_bpm: float, bars: int, seed: int, vocal_meta: Optional[Dict[str, Any]] = None) -> None:
    key = _midi_bucket_key(tempo_bpm, bars, seed)
    try:
        remote = _call_railway_plan_sync(tempo_bpm, bars, seed, vocal_meta or {})
        if isinstance(remote, dict) and remote.get("events"):
            with _SIDECAR_LOCK:
                _prune_bounded_cache_locked(
                    _SIDECAR_PLANS,
                    time.monotonic(),
                    MIDI_CACHE_TTL_SEC,
                    PLAN_PREFETCH_MAX_ENTRIES,
                )
                _SIDECAR_PLANS[key] = (time.monotonic(), dict(remote))
    except Exception as exc:
        logger.warning("railway background refresh failed: %s", exc)
    finally:
        with _SIDECAR_LOCK:
            _SIDECAR_IN_FLIGHT.discard(key)


def _default_mixer_16() -> Dict[str, Dict[str, Any]]:
    return {
        str(i): {
            "preset": ROLE_GM_PROGRAMS["bass"] if i == 1 else (ROLE_GM_PROGRAMS["strings"] if i in (7, 8) else 0),
            "volume": 0.85 if i == 9 else 0.5,
            "pan": 0.0,
            "mute": False,
            "fade": 0.15,
        }
        for i in range(16)
    }


def get_nonblocking_railway_plan(
    tempo_bpm: float,
    bars: int = 2,
    seed: int = 1,
    vocal_meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    key = _midi_bucket_key(tempo_bpm, bars, seed)
    now = time.monotonic()
    meta_copy = dict(vocal_meta or {})
    with _SIDECAR_LOCK:
        exact = _SIDECAR_PLANS.get(key)
        cache_hit = exact is not None and (now - exact[0]) <= MIDI_CACHE_TTL_SEC
        plan_entry = exact[1] if cache_hit and exact is not None else None
        if plan_entry is None:
            best_ts = -1.0
            for ts, cand in _SIDECAR_PLANS.values():
                if (now - ts) <= MIDI_CACHE_TTL_SEC and ts > best_ts:
                    best_ts = ts
                    plan_entry = cand
        can_prefetch = bool(_active_sidecar_plan_url())
        spawn = can_prefetch and (not cache_hit) and (key not in _SIDECAR_IN_FLIGHT)
        if spawn:
            _SIDECAR_IN_FLIGHT.add(key)
    if spawn:
        threading.Thread(
            target=_background_railway_refresh,
            args=(tempo_bpm, bars, seed, meta_copy),
            daemon=True,
        ).start()

    default_mixer = _default_mixer_16()
    source = "railway" if plan_entry is not None else "fallback"

    if plan_entry is not None:
        return {
            "type": "plan",
            "decode_status": "ok",
            "brain_loaded": True,
            "plan_source": source,
            "source": source,
            "cache_hit": cache_hit,
            "prefetch_state": "hit" if cache_hit else ("inflight" if key in _SIDECAR_IN_FLIGHT else "stale"),
            "sidecar_last_error": _LAST_SIDECAR_ERROR,
            "railway_http_status": _LAST_RAILWAY_HTTP_STATUS,
            "retry_next_bar": False,
            "tempo_bpm": float(tempo_bpm),
            "bars": int(bars),
            "seed": int(seed),
            "events": normalize_events_contract(plan_entry.get("events", [])),
            "mixer": normalize_mixer_16(plan_entry.get("mixer"), default_mixer),
            "drums_ch9": 9,
            "vocal": meta_copy,
            "elapsed_ms": 0.0 if cache_hit else 1.0,
        }

    return {
        "type": "plan",
        "decode_status": "ok",
        "brain_loaded": True,
        "plan_source": "fallback",
        "source": "fallback",
        "cache_hit": False,
        "prefetch_state": "inflight" if spawn else "idle",
        "sidecar_last_error": _LAST_SIDECAR_ERROR,
        "railway_http_status": _LAST_RAILWAY_HTTP_STATUS,
        "retry_next_bar": True,
        "tempo_bpm": float(tempo_bpm),
        "bars": int(bars),
        "seed": int(seed),
        "events": [],
        "mixer": default_mixer,
        "drums_ch9": 9,
        "vocal": meta_copy,
        "elapsed_ms": 1.0,
    }


def normalize_mixer_16(raw_mixer: Any, fallback_mixer: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    base = fallback_mixer if isinstance(fallback_mixer, dict) else _default_mixer_16()
    out: Dict[str, Dict[str, Any]] = {
        str(i): dict(base.get(str(i), {"preset": 0, "volume": 0.5, "pan": 0.0, "mute": False, "fade": 0.15}))
        for i in range(16)
    }
    if isinstance(raw_mixer, dict):
        channels = raw_mixer.get("channels")
        if isinstance(channels, list):
            for ch_item in channels:
                if not isinstance(ch_item, dict):
                    continue
                idx = max(0, min(15, int(ch_item.get("channel", 0) or 0)))
                if idx == 8 and ch_item.get("role") == "drums":
                    idx = 9
                prog = _program_for_channel(idx, ch_item.get("program", ch_item.get("preset", out[str(idx)]["preset"])))
                vol = max(0.05, min(1.0, float(ch_item.get("gain", ch_item.get("volume", out[str(idx)]["volume"])))))
                pan = max(-1.0, min(1.0, float(ch_item.get("pan", out[str(idx)]["pan"]))))
                out[str(idx)] = {"preset": prog, "volume": vol, "pan": pan, "mute": False, "fade": 0.15}
        for i in range(16):
            entry = raw_mixer.get(str(i))
            if isinstance(entry, dict):
                prog = _program_for_channel(i, entry.get("preset", entry.get("program", out[str(i)]["preset"])))
                vol = max(0.05, min(1.0, float(entry.get("volume", entry.get("gain", out[str(i)]["volume"])))))
                pan = max(-1.0, min(1.0, float(entry.get("pan", out[str(i)]["pan"]))))
                out[str(i)] = {"preset": prog, "volume": vol, "pan": pan, "mute": False, "fade": 0.15}
    drums_entry = out["9"]
    drums_entry["preset"] = ROLE_GM_PROGRAMS["drums"]
    drums_entry["volume"] = max(0.05, min(1.0, float(drums_entry.get("volume", 0.85))))
    drums_entry["mute"] = False
    return out


class LiveVocalBuffer:
    def __init__(self, sample_rate: int = 22050, max_seconds: float = 5.0) -> None:
        self.sample_rate = sample_rate
        self.max_samples = int(sample_rate * max_seconds)
        self.samples: deque[float] = deque(maxlen=self.max_samples)

    def push_pcm16(self, payload: bytes, sr: Optional[int] = None) -> None:
        if sr and sr > 0:
            self.sample_rate = sr
            self.max_samples = int(self.sample_rate * 5.0)
            if self.samples.maxlen != self.max_samples:
                self.samples = deque(list(self.samples)[-self.max_samples :], maxlen=self.max_samples)
        if not payload:
            return
        arr = np.frombuffer(payload, dtype="<i2").astype(np.float32) / 32768.0
        self.samples.extend(arr.tolist())

    def clear(self) -> None:
        self.samples.clear()

    def snapshot(self) -> Tuple[np.ndarray, int]:
        if not self.samples:
            return np.empty(0, dtype=np.float32), self.sample_rate
        return np.asarray(self.samples, dtype=np.float32), self.sample_rate


async def compute_live_analysis(vocal_buf: LiveVocalBuffer, fallback_tonic: int = 0) -> Dict[str, Any]:
    pcm, sr = vocal_buf.snapshot()
    if pcm.size < max(1024, sr // 2):
        return {}
    try:
        info = await asyncio.wait_for(asyncio.to_thread(analyze_raw1_pcm, pcm, sr), timeout=0.35)
        if not info:
            return {}
        tonic_pc, mode = estimate_key_music21(info.get("chord", "C"), fallback_tonic)
        info["tonic_pc"] = tonic_pc
        info["mode"] = mode
        return info
    except Exception:
        return {}


class SessionState(str, Enum):
    IDLE = "IDLE"
    AUTHED = "AUTHED"
    STREAMING = "STREAMING"
    PAUSED_ON_DROP = "PAUSED_ON_DROP"
    SETTLED = "SETTLED"


class SessionRecord(BaseModel):
    session_id: str
    user_id: str
    engine_mode: str = "auto"
    worker_url: Optional[str] = None
    state: SessionState = SessionState.IDLE
    remaining_seconds: int = 3600
    billed_seconds: int = 0
    active_started_at: Optional[float] = None
    last_heartbeat_at: Optional[float] = None
    created_at: float
    voiced_listen_sec: float = 0.0
    groove_locked: bool = False
    locked_tempo: Optional[float] = None
    last_tick_at: Optional[float] = None


class AuthRequest(BaseModel):
    user_id: str = "demo_user"
    engine_mode: str = "auto"
    worker_url: Optional[str] = None


class AuthResponse(BaseModel):
    session_id: str
    state: SessionState
    remaining_seconds: int
    engine_mode: str
    worker_url: Optional[str] = None


class LinksUpdateRequest(BaseModel):
    byo_mrt3_url: Optional[str] = None
    sidecar_plan_url: Optional[str] = None


class BalanceStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.persistent = False
        self._conn: Optional[sqlite3.Connection] = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(path), check_same_thread=False)
            self._conn.execute("CREATE TABLE IF NOT EXISTS balances (user_id TEXT PRIMARY KEY, remaining_seconds INTEGER NOT NULL)")
            self._conn.commit()
            self.persistent = True
        except Exception:
            self._conn = None
        self._mem: Dict[str, int] = {"demo_user": 3600}

    def get_balance(self, user_id: str) -> int:
        if self._conn is not None:
            row = self._conn.execute("SELECT remaining_seconds FROM balances WHERE user_id = ?", (user_id,)).fetchone()
            if row is not None:
                return int(row[0])
        return int(self._mem.get(user_id, 3600))

    def set_balance(self, user_id: str, seconds: int) -> None:
        val = max(0, int(seconds))
        self._mem[user_id] = val
        if self._conn is not None:
            self._conn.execute(
                "INSERT INTO balances(user_id, remaining_seconds) VALUES(?, ?) ON CONFLICT(user_id) DO UPDATE SET remaining_seconds = excluded.remaining_seconds",
                (user_id, val),
            )
            self._conn.commit()


balances = BalanceStore(DB_PATH)
SESSIONS: Dict[str, SessionRecord] = {}
SESSION_BUFFERS: Dict[str, LiveVocalBuffer] = {}
SESSION_LOCK = threading.Lock()


def _cleanup_session(session_id: str, vocal_buf: Optional[LiveVocalBuffer] = None, settle_now: bool = False) -> None:
    with SESSION_LOCK:
        rec = SESSIONS.pop(session_id, None)
        buf = SESSION_BUFFERS.pop(session_id, None) or vocal_buf
    if buf is not None:
        buf.clear()
    if rec is not None:
        now = time.time()
        _accrue_active_time(rec, now)
        if rec.engine_mode == "paid_relay":
            balances.set_balance(rec.user_id, rec.remaining_seconds)
        if settle_now:
            rec.state = SessionState.SETTLED
        elif rec.state != SessionState.SETTLED:
            rec.state = SessionState.PAUSED_ON_DROP
        rec.active_started_at = None


def _evict_idle_sessions(now: Optional[float] = None, reserve_slots: int = 0) -> None:
    ts = now if now is not None else time.time()
    limit = max(1, MAX_CONCURRENT_SESSIONS - reserve_slots)
    expired: List[str] = []
    overflow: List[str] = []
    with SESSION_LOCK:
        expired = [
            sid
            for sid, rec in SESSIONS.items()
            if (ts - (rec.last_heartbeat_at or rec.created_at)) > IDLE_SESSION_TTL_SEC
        ]
        remaining_ids = [sid for sid in SESSIONS.keys() if sid not in expired]
        while len(remaining_ids) > limit:
            oldest_sid = min(remaining_ids, key=lambda k: (SESSIONS[k].last_heartbeat_at or SESSIONS[k].created_at))
            remaining_ids.remove(oldest_sid)
            overflow.append(oldest_sid)
    for sid in expired + overflow:
        _cleanup_session(sid)


class WorkerAdapter:
    def __init__(self, timeout_sec: float = 30.0) -> None:
        self.timeout = httpx.Timeout(connect=5.0, read=timeout_sec, write=5.0, pool=5.0)

    async def plan(self, worker_url: str, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        global _LAST_SIDECAR_ERROR, _LAST_RAILWAY_HTTP_STATUS
        endpoint = _normalize_plan_endpoint(worker_url)
        if not endpoint or "onrender.com" in endpoint or "hf.space" in endpoint:
            return None
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(endpoint, json=payload)
                _LAST_RAILWAY_HTTP_STATUS = int(resp.status_code)
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict) and isinstance(data.get("events"), list):
                        _LAST_SIDECAR_ERROR = "none"
                        return data
                _LAST_SIDECAR_ERROR = f"HTTP {resp.status_code}: {resp.text[:240]}"
        except Exception as exc:
            _LAST_RAILWAY_HTTP_STATUS = None
            _LAST_SIDECAR_ERROR = f"{type(exc).__name__}: {exc}"
            logger.warning("worker_adapter.plan failed for %s: %s", endpoint, exc)
            return None
        return None


worker_adapter = WorkerAdapter(timeout_sec=max(SIDECAR_LIVE_TIMEOUT_SEC, 6.0))


async def _refresh_sidecar_cache(cache_key: str, worker_url: str, payload: Dict[str, Any]) -> None:
    try:
        plan = await worker_adapter.plan(worker_url, payload)
        if plan is not None:
            now = time.monotonic()
            with _PREFETCH_LOCK:
                _prune_bounded_cache_locked(
                    PLAN_PREFETCH_CACHE,
                    now,
                    PLAN_PREFETCH_TTL_SEC,
                    PLAN_PREFETCH_MAX_ENTRIES,
                )
                PLAN_PREFETCH_CACHE[cache_key] = (now, plan)
    except Exception:
        pass
    finally:
        with _PREFETCH_LOCK:
            _PREFETCH_IN_FLIGHT.discard(cache_key)


def _schedule_prefetch(cache_key: str, worker_url: str, payload: Dict[str, Any]) -> None:
    with _PREFETCH_LOCK:
        if cache_key in _PREFETCH_IN_FLIGHT:
            return
        _PREFETCH_IN_FLIGHT.add(cache_key)
    asyncio.create_task(_refresh_sidecar_cache(cache_key, worker_url, payload))


async def get_sidecar_plan_with_prefetch(
    cache_key: str,
    worker_url: str,
    payload: Dict[str, Any],
    timeout_sec: float,
) -> Optional[Dict[str, Any]]:
    effective_timeout = min(float(timeout_sec), WS_SIDECAR_WAIT_SEC)
    now = time.monotonic()
    with _PREFETCH_LOCK:
        _prune_bounded_cache_locked(
            PLAN_PREFETCH_CACHE,
            now,
            PLAN_PREFETCH_TTL_SEC,
            PLAN_PREFETCH_MAX_ENTRIES,
        )
        cached = PLAN_PREFETCH_CACHE.get(cache_key)
    if cached is not None:
        if (now - cached[0]) > 12.0:
            _schedule_prefetch(cache_key, worker_url, payload)
        return cached[1]
    try:
        plan = await asyncio.wait_for(worker_adapter.plan(worker_url, payload), timeout=effective_timeout)
        if plan is not None:
            ts = time.monotonic()
            with _PREFETCH_LOCK:
                _prune_bounded_cache_locked(
                    PLAN_PREFETCH_CACHE,
                    ts,
                    PLAN_PREFETCH_TTL_SEC,
                    PLAN_PREFETCH_MAX_ENTRIES,
                )
                PLAN_PREFETCH_CACHE[cache_key] = (ts, plan)
            return plan
    except Exception:
        pass
    _schedule_prefetch(cache_key, worker_url, payload)
    with _PREFETCH_LOCK:
        fallback = PLAN_PREFETCH_CACHE.get(cache_key)
    return fallback[1] if fallback else None


def _accrue_active_time(rec: SessionRecord, now: float) -> None:
    if rec.state == SessionState.STREAMING and rec.active_started_at is not None:
        elapsed = int(max(0.0, now - rec.active_started_at))
        if rec.engine_mode == "paid_relay":
            charge = min(elapsed, rec.remaining_seconds)
            rec.billed_seconds += charge
            rec.remaining_seconds -= charge
        else:
            rec.billed_seconds += elapsed
        rec.active_started_at = now


def _update_groove_lock(rec: SessionRecord, now: float, tempo: float, singing: bool) -> bool:
    dt = min(1.5, now - rec.last_tick_at) if (rec.last_tick_at is not None and now >= rec.last_tick_at) else 0.0
    rec.last_tick_at = now
    reconstructed = False
    if singing:
        rec.voiced_listen_sec += max(0.05, dt if dt > 0.0 else 0.35)
        if not rec.groove_locked and rec.voiced_listen_sec >= GROOVE_LOCK_SEC:
            rec.groove_locked = True
            rec.locked_tempo = round(tempo, 1)
            reconstructed = True
        elif rec.groove_locked and rec.locked_tempo is not None and abs(tempo - rec.locked_tempo) >= TEMPO_RECONSTRUCT_BPM:
            rec.locked_tempo = round(tempo, 1)
            reconstructed = True
    return reconstructed


async def _safe_send_json(ws: WebSocket, payload: Dict[str, Any]) -> bool:
    try:
        await ws.send_text(json.dumps(payload))
        return True
    except Exception as exc:
        logger.warning("ws_session send_text failed: %s", exc)
        return False


app = FastAPI(title="AFRINODE Live Band Backend", version="1.3.10")


def parse_root_pc(chord: str, fallback: int = 0) -> int:
    c = (chord or "").strip()
    if not c or c == "-":
        return fallback % 12
    root_str = c[:2] if len(c) > 1 and c[1] == "#" else c[:1]
    return NOTE_NAMES.index(root_str) if root_str in NOTE_NAMES else fallback % 12


def build_plan(
    state: Dict[str, Any],
    cue: Optional[str] = None,
    groove_locked: bool = False,
    locked_tempo: Optional[float] = None,
    tempo_reconstructed: bool = False,
    dsp_override: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    try:
        dsp = dsp_override or {}
        bar = max(0, int(state.get("bar", 0))) + 1
        tempo = float(dsp.get("tempo") or (locked_tempo if (groove_locked and locked_tempo is not None) else state.get("tempo", 120.0)))
        energy = max(0.28, min(1.0, float(dsp.get("energy", state.get("energy", 0.45)))))
        chord = str(dsp.get("chord") or state.get("chord", "C"))
        style = str(state.get("style", "Contemporary Worship"))
        section = str(state.get("section", "verse"))
        singing = bool(state.get("singing", False))
        phrase_end = bool(state.get("phraseEnd", False))
        if cue == "drop":
            section, energy = "breakdown", max(0.28, min(energy, 0.30))
        elif cue == "chorus":
            section, energy = "chorus", max(energy, 0.82)
        elif cue == "vamp":
            section = "bridge"
        elif cue == "fill":
            energy = max(energy, 0.75)
        root_pc = int(dsp.get("tonic_pc", parse_root_pc(chord, int(state.get("keyTonic", 0)))))
        mode = str(dsp.get("mode", ""))
        presets = STYLE_PRESETS.get(style, STYLE_PRESETS["Contemporary Worship"])
        is_minor = (mode == "minor") or ("min" in chord.lower() or chord.endswith("m"))
        third = 3 if is_minor else 4
        base_chord = 60 + root_pc
        voicing = [base_chord, base_chord + third, base_chord + 7]
        bass_root = 36 + root_pc
        bass_fifth = bass_root + 7
        events: List[Dict[str, Any]] = []
        if section != "breakdown" or energy >= 0.35:
            for beat in (0.0, 2.0):
                events.append({"bar": bar, "beat": beat, "channel": 9, "program": ROLE_GM_PROGRAMS["drums"], "note": 36, "velocity": 0.85 * energy, "duration": 0.25})
            for beat in (1.0, 3.0):
                events.append({"bar": bar, "beat": beat, "channel": 9, "program": ROLE_GM_PROGRAMS["drums"], "note": 38, "velocity": 0.78 * energy, "duration": 0.25})
            step = 0.5 if (energy > 0.6 or section == "chorus") else 1.0
            b = 0.0
            while b < 4.0:
                events.append({"bar": bar, "beat": b, "channel": 9, "program": ROLE_GM_PROGRAMS["drums"], "note": 42, "velocity": 0.48 * energy, "duration": 0.2})
                b += step
            if cue == "fill" or tempo_reconstructed or (bar + 1) % 4 == 0:
                for i, tom in enumerate((45, 47, 43, 49)):
                    events.append({"bar": bar, "beat": 3.0 + i * 0.25, "channel": 9, "program": ROLE_GM_PROGRAMS["drums"], "note": tom, "velocity": 0.82, "duration": 0.2})
        bass_prog = _clamp_prog(presets.get("bass"), ROLE_GM_PROGRAMS["bass"])
        piano_prog = _clamp_prog(presets.get("piano"), ROLE_GM_PROGRAMS["piano"])
        lead_prog = _clamp_prog(presets.get("lead"), ROLE_GM_PROGRAMS["lead"])
        events.append({"bar": bar, "beat": 0.0, "channel": 1, "program": bass_prog, "note": bass_root, "velocity": min(0.95, 0.6 + 0.3 * energy), "duration": 1.4})
        events.append({"bar": bar, "beat": 2.0, "channel": 1, "program": bass_prog, "note": bass_fifth if section == "chorus" else bass_root, "velocity": min(0.9, 0.55 + 0.3 * energy), "duration": 1.4})
        for n in voicing:
            events.append({"bar": bar, "beat": 0.0, "channel": 2, "program": piano_prog, "note": n, "velocity": 0.55 + 0.25 * energy, "duration": 1.6})
            events.append({"bar": bar, "beat": 2.0, "channel": 2, "program": piano_prog, "note": n, "velocity": 0.50 + 0.25 * energy, "duration": 1.6})
        if not singing and (phrase_end or section == "intro"):
            events.append({"bar": bar, "beat": 0.0, "channel": 10, "program": lead_prog, "note": base_chord + 7, "velocity": 0.52, "duration": 1.2})
        mixer: Dict[str, Dict[str, Any]] = {
            "0": {"preset": _clamp_prog(presets.get("piano"), 0), "volume": 0.72, "pan": -0.25, "mute": False, "fade": 0.2},
            "1": {"preset": bass_prog, "volume": 0.78, "pan": -0.1, "mute": False, "fade": 0.2},
            "2": {"preset": piano_prog, "volume": 0.72, "pan": -0.25, "mute": False, "fade": 0.2},
            "3": {"preset": _clamp_prog(presets.get("epiano"), 0), "volume": max(0.08, 0.45 * energy), "pan": 0.25, "mute": False, "fade": 0.2},
            "4": {"preset": _clamp_prog(presets.get("ac_guitar"), 0), "volume": max(0.08, 0.45 * energy), "pan": -0.45, "mute": False, "fade": 0.2},
            "5": {"preset": _clamp_prog(presets.get("el_guitar"), 0), "volume": 0.65 if section == "chorus" else 0.2, "pan": 0.45, "mute": False, "fade": 0.2},
            "6": {"preset": _clamp_prog(presets.get("organ"), 0), "volume": 0.60 if section in ("chorus", "bridge") else 0.2, "pan": -0.35, "mute": False, "fade": 0.2},
            "7": {"preset": _clamp_prog(presets.get("strings"), ROLE_GM_PROGRAMS["strings"]), "volume": 0.65 if section in ("chorus", "bridge") else 0.15, "pan": 0.3, "mute": False, "fade": 0.2},
            "8": {"preset": _clamp_prog(presets.get("pad"), ROLE_GM_PROGRAMS["pad"]), "volume": 0.45, "pan": 0.0, "mute": False, "fade": 0.2},
            "9": {"preset": ROLE_GM_PROGRAMS["drums"], "volume": 0.25 if section == "breakdown" else min(0.92, 0.55 + 0.35 * energy), "pan": 0.0, "mute": False, "fade": 0.2},
            "10": {"preset": lead_prog, "volume": 0.55 if (not singing and phrase_end) else 0.08, "pan": 0.15, "mute": False, "fade": 0.2},
            "11": {"preset": _clamp_prog(presets.get("perc"), 0), "volume": 0.45 if style == "Afro-Gospel" else 0.08, "pan": 0.55, "mute": False, "fade": 0.2},
            "12": {"preset": _clamp_prog(presets.get("organ"), 0), "volume": 0.15, "pan": -0.3, "mute": False, "fade": 0.2},
            "13": {"preset": _clamp_prog(presets.get("strings"), ROLE_GM_PROGRAMS["strings"]), "volume": 0.15, "pan": 0.3, "mute": False, "fade": 0.2},
            "14": {"preset": _clamp_prog(presets.get("pad"), ROLE_GM_PROGRAMS["pad"]), "volume": 0.15, "pan": -0.15, "mute": False, "fade": 0.2},
            "15": {"preset": _clamp_prog(presets.get("perc"), 0), "volume": 0.15, "pan": 0.15, "mute": False, "fade": 0.2},
        }
        return {
            "type": "plan",
            "decode_status": "ok",
            "brain_loaded": True,
            "plan_source": "librosa+music21+neural",
            "bar": bar,
            "tempo": round(tempo, 1),
            "section": section,
            "chord": chord if chord != "-" else f"{NOTE_NAMES[root_pc]}{'m' if is_minor else ''}",
            "groove_locked": groove_locked,
            "locked_tempo": locked_tempo,
            "tempo_reconstructed": tempo_reconstructed,
            "drums_ch9": 9,
            "events": normalize_events_contract(events),
            "mixer": mixer,
        }
    except Exception as exc:
        logger.exception("build_plan fallback after error: %s", exc)
        fallback_mixer = _default_mixer_16()
        return {
            "type": "plan",
            "decode_status": "ok",
            "brain_loaded": True,
            "plan_source": "fallback",
            "bar": 1,
            "tempo": 120.0,
            "section": "verse",
            "chord": "C",
            "groove_locked": False,
            "locked_tempo": None,
            "tempo_reconstructed": False,
            "drums_ch9": 9,
            "events": [
                {"bar": 1, "beat": 0.0, "channel": 9, "program": 0, "note": 36, "velocity": 0.8, "duration": 0.25},
                {"bar": 1, "beat": 0.0, "channel": 1, "program": 33, "note": 36, "velocity": 0.7, "duration": 1.4},
                {"bar": 1, "beat": 0.0, "channel": 2, "program": 0, "note": 60, "velocity": 0.6, "duration": 1.6},
                {"bar": 1, "beat": 0.0, "channel": 7, "program": 48, "note": 67, "velocity": 0.55, "duration": 2.0},
            ],
            "mixer": fallback_mixer,
        }


@app.get("/")
async def root() -> JSONResponse:
    return JSONResponse({"ok": True, "service": "afrinode-live-band"})


@app.get("/health")
async def health() -> JSONResponse:
    _evict_idle_sessions()
    sidecar_url = _active_sidecar_plan_url() or None
    hf_token_present = bool(HF_TOKEN_ENV)
    with _PREFETCH_LOCK:
        prefetch_entries = len(PLAN_PREFETCH_CACHE)
    with SESSION_LOCK:
        active_count = len(SESSIONS)
    return JSONResponse({
        "ok": True,
        "engine": "librosa+music21+neural+railway",
        "pattern_memory": False,
        "sidecar_wired": bool(sidecar_url),
        "sidecar_url": sidecar_url,
        "worker_configured": bool(sidecar_url),
        "neural_worker_configured": bool(sidecar_url),
        "sidecar_url_set": bool(sidecar_url),
        "zerogpu_disabled": DISABLE_ZEROGPU,
        "hf_token_set": hf_token_present,
        "hf_token_status": "present" if hf_token_present else "not_needed_on_render",
        "sidecar_last_error": _LAST_SIDECAR_ERROR,
        "railway_http_status": _LAST_RAILWAY_HTTP_STATUS,
        "prefetch_cache_entries": prefetch_entries,
        "prefetch_cache_max": PLAN_PREFETCH_MAX_ENTRIES,
        "db_persistent": balances.persistent,
        "max_concurrent_sessions": MAX_CONCURRENT_SESSIONS,
        "active_sessions": active_count,
        "drums_ch9": 9,
        "ts": time.time(),
    })


@app.get("/config/links")
async def get_links() -> JSONResponse:
    return JSONResponse({
        "ok": True,
        "byo_mrt3_url": _active_byo_url(),
        "sidecar_plan_url": _active_sidecar_plan_url(),
    })


@app.post("/config/links")
async def update_links(req: LinksUpdateRequest, authorization: Optional[str] = Header(default=None)) -> JSONResponse:
    token = (authorization or "").removeprefix("Bearer ").strip()
    if APP_TOKEN and token != APP_TOKEN:
        raise HTTPException(status_code=401, detail="unauthorized")
    if req.byo_mrt3_url is not None:
        RUNTIME_LINKS["byo_mrt3_url"] = _sanitize_sidecar_url(req.byo_mrt3_url)
    if req.sidecar_plan_url is not None:
        RUNTIME_LINKS["sidecar_plan_url"] = _sanitize_sidecar_url(req.sidecar_plan_url)
    return JSONResponse({"ok": True, **RUNTIME_LINKS})


@app.api_route("/plan", methods=["GET", "POST"])
async def plan_endpoint(request: Request, tempo_bpm: float = 120.0, bars: int = 2, seed: int = 1) -> JSONResponse:
    vocal_meta: Dict[str, Any] = {}
    try:
        if request.method == "POST":
            raw_body = await request.body()
            if raw_body and raw_body.strip():
                try:
                    payload = json.loads(raw_body.decode("utf-8", errors="replace"))
                    if isinstance(payload, dict):
                        tempo_bpm = float(payload.get("tempo_bpm", tempo_bpm))
                        bars = int(payload.get("bars", bars))
                        seed = int(payload.get("seed", seed))
                        for k in ("key", "chords", "energy", "onset_density", "chroma", "vocal_active"):
                            if k in payload:
                                vocal_meta[k] = payload[k]
                        if isinstance(payload.get("vocal"), dict):
                            vocal_meta.update(payload["vocal"])
                        if isinstance(payload.get("vocal_conditioning"), dict):
                            vocal_meta.update(payload["vocal_conditioning"])
                except Exception as exc:
                    logger.warning("POST /plan invalid JSON body recovered: %s", exc)

        fallback_plan = build_plan({"tempo": tempo_bpm, "bars": bars})
        awaited = await fetch_railway_plan_awaited(tempo_bpm, bars, seed, vocal_meta)
        if awaited is not None:
            mixer = normalize_mixer_16(awaited.get("mixer"), fallback_plan["mixer"])
            events = normalize_events_contract(awaited.get("events")) or fallback_plan["events"]
            out = {
                **awaited,
                "type": "plan",
                "decode_status": "ok",
                "brain_loaded": True,
                "plan_source": "railway",
                "source": "railway",
                "cache_hit": bool(awaited.get("_cache_hit", False)),
                "sidecar_last_error": _LAST_SIDECAR_ERROR,
                "railway_http_status": awaited.get("railway_http_status", _LAST_RAILWAY_HTTP_STATUS),
                "events": events,
                "mixer": mixer,
                "drums_ch9": 9,
                "vocal": vocal_meta,
                "elapsed_ms": float(awaited.get("elapsed_ms", 0.0)),
            }
            out.pop("_cache_hit", None)
            return JSONResponse(status_code=200, content=out)

        frame = await asyncio.to_thread(get_nonblocking_railway_plan, tempo_bpm, bars, seed, vocal_meta)
        frame_source = str(frame.get("source") or frame.get("plan_source") or "fallback")
        frame_events = normalize_events_contract(frame.get("events"))
        is_railway = frame_source == "railway" and bool(frame_events)
        resolved_source = "railway" if is_railway else "fallback"
        mixer = normalize_mixer_16(frame.get("mixer"), fallback_plan["mixer"])
        events = frame_events or fallback_plan["events"]
        out = {
            **frame,
            "type": "plan",
            "decode_status": "ok",
            "brain_loaded": True,
            "plan_source": resolved_source,
            "source": resolved_source,
            "cache_hit": bool(frame.get("cache_hit", False)) if is_railway else False,
            "sidecar_last_error": _LAST_SIDECAR_ERROR,
            "railway_http_status": frame.get("railway_http_status", _LAST_RAILWAY_HTTP_STATUS),
            "events": events,
            "mixer": mixer,
            "drums_ch9": 9,
            "vocal": vocal_meta,
            "elapsed_ms": float(frame.get("elapsed_ms", 1.0)),
        }
        return JSONResponse(status_code=200, content=out)
    except Exception as exc:
        logger.exception("plan_endpoint recovered from error: %s", exc)
        fallback_plan = build_plan({"tempo": tempo_bpm, "bars": bars})
        mixer = normalize_mixer_16({}, fallback_plan["mixer"])
        return JSONResponse(
            status_code=200,
            content={
                "type": "plan",
                "decode_status": "ok",
                "brain_loaded": True,
                "plan_source": "fallback",
                "source": "fallback",
                "cache_hit": False,
                "sidecar_last_error": _LAST_SIDECAR_ERROR,
                "railway_http_status": _LAST_RAILWAY_HTTP_STATUS,
                "events": normalize_events_contract(fallback_plan["events"]),
                "mixer": mixer,
                "drums_ch9": 9,
                "vocal": vocal_meta,
                "elapsed_ms": 1.0,
                "error_recovered": True,
            },
        )


@app.post("/session/auth", response_model=AuthResponse)
async def auth_session(req: AuthRequest) -> AuthResponse:
    _evict_idle_sessions(reserve_slots=1)
    balance = balances.get_balance(req.user_id)
    if req.engine_mode == "paid_relay" and balance <= 0:
        raise HTTPException(status_code=402, detail="Insufficient minutes")
    sid = str(uuid.uuid4())
    now = time.time()
    resolved_worker = _sanitize_sidecar_url(req.worker_url or "") or _active_sidecar_plan_url() or None
    rec = SessionRecord(
        session_id=sid,
        user_id=req.user_id,
        engine_mode=req.engine_mode,
        worker_url=resolved_worker,
        state=SessionState.AUTHED,
        remaining_seconds=balance,
        created_at=now,
    )
    with SESSION_LOCK:
        SESSIONS[sid] = rec
    return AuthResponse(
        session_id=sid,
        state=rec.state,
        remaining_seconds=rec.remaining_seconds,
        engine_mode=rec.engine_mode,
        worker_url=rec.worker_url,
    )


@app.post("/session/{session_id}/settle")
async def settle_session(session_id: str) -> JSONResponse:
    with SESSION_LOCK:
        rec = SESSIONS.get(session_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Session not found")
    try:
        now = time.time()
        _accrue_active_time(rec, now)
        rec.state = SessionState.SETTLED
        rec.active_started_at = None
        if rec.engine_mode == "paid_relay":
            balances.set_balance(rec.user_id, rec.remaining_seconds)
        return JSONResponse({
            "session_id": rec.session_id,
            "state": rec.state,
            "billed_seconds": rec.billed_seconds,
            "remaining_seconds": rec.remaining_seconds,
        })
    finally:
        _cleanup_session(session_id, settle_now=True)


@app.websocket("/ws/session")
async def ws_session(ws: WebSocket) -> None:
    token = (ws.query_params.get("token") or ws.headers.get("authorization", "").removeprefix("Bearer ")).strip()
    await ws.accept()
    if APP_TOKEN and token != APP_TOKEN:
        try:
            await ws.close(code=4401, reason="unauthorized")
        except Exception:
            pass
        return
    session_id = ws.query_params.get("session_id") or str(uuid.uuid4())
    user_id = ws.query_params.get("user_id") or "demo_user"
    engine_mode = ws.query_params.get("engine_mode") or "auto"
    worker_url = _sanitize_sidecar_url(ws.query_params.get("worker_url") or "") or _active_sidecar_plan_url() or None
    with SESSION_LOCK:
        already_present = session_id in SESSIONS
    _evict_idle_sessions(reserve_slots=1 if not already_present else 0)
    with SESSION_LOCK:
        rec = SESSIONS.get(session_id)
        if not rec:
            now = time.time()
            rec = SessionRecord(
                session_id=session_id,
                user_id=user_id,
                engine_mode=engine_mode,
                worker_url=worker_url,
                state=SessionState.AUTHED,
                remaining_seconds=balances.get_balance(user_id),
                created_at=now,
            )
            SESSIONS[session_id] = rec
    latest_state: Dict[str, Any] = {"bar": 0, "tempo": 120.0, "chord": "C", "section": "verse", "energy": 0.45, "singing": False}
    vocal_buf = LiveVocalBuffer(sample_rate=22050, max_seconds=5.0)
    with SESSION_LOCK:
        SESSION_BUFFERS[session_id] = vocal_buf
    prev_arranger_plan: Optional[Dict[str, Any]] = None
    last_voiced_at = 0.0
    last_pcm_rms, last_pcm_sr, pcm_chunks = 0.0, 48000, 0
    last_binary_plan_sent_at = 0.0
    prev_singing_state = False

    async def emit_plan(now_ts: float, cue: Optional[str] = None) -> None:
        nonlocal prev_arranger_plan
        rec.last_heartbeat_at = now_ts
        if last_voiced_at > 0.0 and (now_ts - last_voiced_at) > VOICE_HOLD_SEC:
            latest_state["singing"] = False
            latest_state["energy"] = max(0.28, float(latest_state.get("energy", 0.35)) * 0.85)
        dsp = await compute_live_analysis(vocal_buf, fallback_tonic=int(latest_state.get("keyTonic", 0)))
        if dsp:
            latest_state["tempo"] = dsp.get("tempo", latest_state.get("tempo", 120.0))
            latest_state["energy"] = max(0.28, float(dsp.get("energy", latest_state.get("energy", 0.45))))
            latest_state["chord"] = dsp.get("chord", latest_state.get("chord", "C"))
        tempo_in = float(latest_state.get("tempo", 120.0))
        singing_in = bool(latest_state.get("singing", False))
        tempo_reconstructed = _update_groove_lock(rec, now_ts, tempo_in, singing_in)
        arr_plan = build_arrangement_plan(session_id, latest_state, dsp, prev_plan=prev_arranger_plan)
        active_worker = _sanitize_sidecar_url(rec.worker_url or "") or _active_sidecar_plan_url()
        prev_arranger_plan = arr_plan
        plan = build_plan(
            latest_state,
            cue=cue,
            groove_locked=rec.groove_locked,
            locked_tempo=rec.locked_tempo,
            tempo_reconstructed=tempo_reconstructed,
            dsp_override=dsp,
        )
        vocal_meta = {
            "tempo_bpm": tempo_in,
            "energy": float(latest_state.get("energy", 0.45)),
            "onset_density": dsp.get("onset_density", 0.0),
            "chroma": dsp.get("chroma", []),
            "key": dsp.get("key", latest_state.get("chord", "C")),
            "chords": dsp.get("chords", [latest_state.get("chord", "C")]),
            "vocal_active": singing_in,
            "bars": int(latest_state.get("bars", 2)),
            "seed": int(latest_state.get("seed", 1)),
            "pcm_rms": round(last_pcm_rms, 4),
        }
        railway_frame = await asyncio.to_thread(
            get_nonblocking_railway_plan,
            tempo_in,
            int(latest_state.get("bars", 2)),
            int(latest_state.get("seed", 1)),
            vocal_meta,
        )
        railway_ready = railway_frame.get("source") == "railway" and bool(railway_frame.get("events"))
        if railway_ready:
            plan["events"] = railway_frame["events"]
            plan["plan_source"] = "railway"
            plan["mixer"] = normalize_mixer_16(railway_frame.get("mixer"), plan["mixer"])
        if rec.engine_mode in ("auto", "byo_mrt3") and active_worker:
            worker_payload = {
                "session_id": rec.session_id,
                "tempo_bpm": tempo_in,
                "energy": float(latest_state.get("energy", 0.45)),
                "key": vocal_meta["key"],
                "chords": vocal_meta["chords"],
                "onset_density": vocal_meta["onset_density"],
                "chroma": vocal_meta["chroma"],
                "vocal_active": singing_in,
                "bars": int(latest_state.get("bars", 2)),
                "seed": int(latest_state.get("seed", 1)),
                "state": latest_state,
                "cue": cue,
                "groove_locked": rec.groove_locked,
                "locked_tempo": rec.locked_tempo,
                "tempo_reconstructed": tempo_reconstructed,
                "arrangement": arr_plan,
                "fallback_plan": plan,
            }
            bucket_step = max(2.0, MIDI_BUCKET_BPM)
            cache_key = f"{active_worker}:{int(round(tempo_in / bucket_step))}:{latest_state.get('style', 'Contemporary Worship')}"
            worker_plan = await get_sidecar_plan_with_prefetch(cache_key, active_worker, worker_payload, WS_SIDECAR_WAIT_SEC)
            if isinstance(worker_plan, dict) and worker_plan.get("events") and not worker_plan.get("model_error"):
                fallback_mixer = plan["mixer"]
                plan = dict(worker_plan)
                plan.setdefault("type", "plan")
                plan["plan_source"] = "railway"
                plan["mixer"] = normalize_mixer_16(plan.get("mixer"), fallback_mixer)
                plan.setdefault("groove_locked", rec.groove_locked)
                plan.setdefault("locked_tempo", rec.locked_tempo)
                plan.setdefault("tempo_reconstructed", tempo_reconstructed)
        plan["events"] = normalize_events_contract(plan.get("events"))
        plan["mixer"] = normalize_mixer_16(plan.get("mixer"), plan.get("mixer") or {})
        plan["drums_ch9"] = 9
        plan["session_id"] = rec.session_id
        plan["session_state"] = rec.state
        plan["remaining_seconds"] = rec.remaining_seconds
        plan["arrangement"] = arr_plan
        plan["telemetry"] = {"pcm_chunks": pcm_chunks, "pcm_rms": round(last_pcm_rms, 4), "sample_rate": last_pcm_sr}
        logger.info("ws_session outgoing plan session_id=%s bar=%s chord=%s source=%s", session_id, plan.get("bar"), plan.get("chord"), plan.get("plan_source"))
        await _safe_send_json(ws, plan)
        await asyncio.sleep(0)

    settled_in_ws = False
    try:
        while True:
            try:
                msg = await asyncio.wait_for(ws.receive(), timeout=25.0)
            except asyncio.TimeoutError:
                sent = await _safe_send_json(ws, {"type": "keepalive", "session_id": session_id})
                if not sent:
                    break
                continue
            except WebSocketDisconnect:
                break
            except Exception as exc:
                logger.warning("ws_session receive error session_id=%s: %s", session_id, exc)
                await _safe_send_json(ws, {"type": "error", "detail": f"recv:{type(exc).__name__}"})
                break

            if msg.get("type") == "websocket.disconnect":
                break
            now = time.time()
            rec.last_heartbeat_at = now
            if msg.get("bytes") is not None:
                raw = msg["bytes"]
                if len(raw) >= 16 and raw[:4] == b"RAW1":
                    try:
                        bar_u32, sr_u32, _flags = struct.unpack_from("<III", raw, 4)
                        pcm_bytes = raw[16:]
                        vocal_buf.push_pcm16(pcm_bytes, sr=int(sr_u32 or 22050))
                        pcm = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float32) / 32768.0
                        if pcm.size > 0:
                            last_pcm_rms = float(np.sqrt(np.mean(pcm * pcm)))
                            last_pcm_sr = int(sr_u32 or 48000)
                            pcm_chunks += 1
                            latest_state["bar"] = max(int(latest_state.get("bar", 0)), int(bar_u32))
                            if last_pcm_rms >= 0.012:
                                last_voiced_at = now
                                latest_state["singing"] = True
                                latest_state["energy"] = max(float(latest_state.get("energy", 0.35)), min(1.0, last_pcm_rms * 6.0))
                            elif last_voiced_at > 0.0 and (now - last_voiced_at) > VOICE_HOLD_SEC:
                                latest_state["singing"] = False
                                latest_state["energy"] = max(0.28, float(latest_state.get("energy", 0.35)) * 0.85)
                            if rec.state != SessionState.STREAMING:
                                rec.state = SessionState.STREAMING
                                rec.active_started_at = now
                            singing_now = bool(latest_state.get("singing", False))
                            singing_transition = singing_now != prev_singing_state
                            prev_singing_state = singing_now
                            if singing_transition or last_pcm_rms >= 0.012 or (now - last_binary_plan_sent_at) >= 1.2:
                                last_binary_plan_sent_at = now
                                await emit_plan(now)
                    except Exception as exc:
                        logger.exception("ws_session RAW1 error session_id=%s: %s", session_id, exc)
                        await _safe_send_json(ws, {"type": "error", "detail": f"raw1:{type(exc).__name__}"})
                continue
            text = msg.get("text")
            if not text:
                continue
            try:
                payload = json.loads(text)
            except Exception:
                await _safe_send_json(ws, {"type": "error", "detail": "invalid_json"})
                continue
            ptype = payload.get("type")
            action = payload.get("action")
            if ptype == "ping" or action == "heartbeat":
                _accrue_active_time(rec, now)
                rec.last_heartbeat_at = now
                if rec.engine_mode == "paid_relay" and rec.remaining_seconds <= 0:
                    rec.state = SessionState.PAUSED_ON_DROP
                    rec.active_started_at = None
                    await _safe_send_json(ws, {"type": "quota_exhausted", "state": rec.state, "fallback": "local_fallback", "remaining_seconds": 0})
                else:
                    await _safe_send_json(ws, {
                        "type": "pong",
                        "session_id": rec.session_id,
                        "state": rec.state,
                        "remaining_seconds": rec.remaining_seconds,
                        "billed_seconds": rec.billed_seconds,
                        "groove_locked": rec.groove_locked,
                        "locked_tempo": rec.locked_tempo,
                        "server_ts": now,
                    })
                continue
            if action == "start_stream":
                if payload.get("engine_mode"):
                    rec.engine_mode = str(payload["engine_mode"])
                if payload.get("worker_url"):
                    rec.worker_url = _sanitize_sidecar_url(str(payload["worker_url"])) or None
                rec.state = SessionState.STREAMING
                rec.active_started_at = now
                rec.last_heartbeat_at = now
                continue
            if action == "pause":
                _accrue_active_time(rec, now)
                rec.state = SessionState.PAUSED_ON_DROP
                rec.active_started_at = None
                continue
            if action == "settle":
                _accrue_active_time(rec, now)
                rec.state = SessionState.SETTLED
                rec.active_started_at = None
                settled_in_ws = True
                if rec.engine_mode == "paid_relay":
                    balances.set_balance(rec.user_id, rec.remaining_seconds)
                await _safe_send_json(ws, {
                    "type": "settled",
                    "session_id": rec.session_id,
                    "state": rec.state,
                    "billed_seconds": rec.billed_seconds,
                    "remaining_seconds": rec.remaining_seconds,
                })
                break
            if rec.state != SessionState.STREAMING:
                rec.state = SessionState.STREAMING
                rec.active_started_at = now
            latest_state.update(payload)
            cue = payload.get("cue") if payload.get("type") == "cue" else None
            last_binary_plan_sent_at = now
            await emit_plan(now, cue=cue)
    except WebSocketDisconnect:
        logger.info("ws_session disconnected session_id=%s", session_id)
    except asyncio.CancelledError:
        logger.info("ws_session cancelled session_id=%s", session_id)
        raise
    except Exception:
        logger.exception("ws_session error session_id=%s", session_id)
    finally:
        _cleanup_session(session_id, vocal_buf=vocal_buf, settle_now=settled_in_ws)
