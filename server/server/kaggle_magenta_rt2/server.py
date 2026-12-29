import asyncio
import inspect
import os
import time
from typing import Any, Callable, Iterator, Optional

import numpy as np
import torch
import torchaudio
import torchcrepe
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, status
from protocol import hz_to_midi, parse_raw1_chunk

AUTH_TOKEN_ENV = "MAGENTA_WS_TOKEN"
CHUNK_FRAMES = 10
CHUNK_DURATION_S = 0.40  # Proven 0.4 s chunk for chunk_frames=10
OUT_SR = 48000
CREPE_SR = 16000


def _authorized(ws: WebSocket) -> bool:
    expected = os.environ.get(AUTH_TOKEN_ENV, "").strip()
    if not expected:
        return False
    auth = ws.headers.get("authorization", "")
    if auth.startswith("Bearer ") and auth[7:].strip() == expected:
        return True
    qp = ws.query_params.get("token", "")
    return qp == expected


def _noop_sleep(_seconds: float) -> None:
    return None


class MagentaStreamSession:
    def __init__(self, processor: Any, device: str = "cuda") -> None:
        self.processor = processor
        self.device = device
        self.notes: list[int] = [-1] * 128
        self._last_note: int = -1
        self._cfg_toggle: bool = False
        self._mic_buf_16k = np.zeros(0, dtype=np.float32)
        self._resamplers: dict[int, torchaudio.transforms.Resample] = {}

    def _to_mono_16k(self, pcm_int16: np.ndarray, src_sr: int) -> np.ndarray:
        audio = pcm_int16.astype(np.float32) / 32768.0
        if audio.ndim > 1:
            audio = audio.mean(axis=1)
        if src_sr != CREPE_SR and audio.size > 0:
            if src_sr not in self._resamplers:
                self._resamplers[src_sr] = torchaudio.transforms.Resample(
                    orig_freq=src_sr, new_freq=CREPE_SR
                ).to(self.device)
            t = torch.from_numpy(audio).to(self.device).unsqueeze(0)
            with torch.no_grad():
                audio = self._resamplers[src_sr](t).squeeze(0).cpu().numpy()
        return audio

    def ingest_raw1(self, raw_bytes: bytes) -> Optional[int]:
        frames = parse_raw1_chunk(raw_bytes, default_sr=CREPE_SR)
        if not frames:
            return None

        parts = [self._to_mono_16k(f.pcm_int16, f.sample_rate) for f in frames if f.pcm_int16.size > 0]
        if not parts:
            return None

        self._mic_buf_16k = np.concatenate([self._mic_buf_16k, *parts])
        window = CREPE_SR // 5  # 200 ms window for tiny CREPE
        if self._mic_buf_16k.size < window:
            return None

        seg = self._mic_buf_16k[-window:]
        self._mic_buf_16k = self._mic_buf_16k[-window:]

        audio_t = torch.from_numpy(seg).unsqueeze(0).to(self.device)
        with torch.no_grad():
            pitch, periodicity = torchcrepe.predict(
                audio_t,
                CREPE_SR,
                hop_length=160,
                fmin=50.0,
                fmax=1000.0,
                model="tiny",
                batch_size=1,
                device=self.device,
                return_periodicity=True,
            )
        conf = float(periodicity.median().item())
        f0 = float(pitch.median().item())
        midi_note = hz_to_midi(f0) if conf >= 0.5 else -1
        self._apply_live_note(midi_note)
        return midi_note

    def _apply_live_note(self, midi_note: int) -> None:
        # Mutate the SAME list instance passed to stream()
        for i in range(128):
            self.notes[i] = -1
        if 0 <= midi_note < 128:
            self.notes[midi_note] = 3

        if midi_note != self._last_note:
            self._last_note = midi_note
            self._cfg_toggle = not self._cfg_toggle
            cfg_notes_val = 3.001 if self._cfg_toggle else 3.0
            if hasattr(self.processor, "control"):
                self.processor.control(cfg_notes=cfg_notes_val)

    def iter_stream(self) -> Iterator[bytes]:
        stream_fn: Callable[..., Any] = self.processor.stream
        kwargs: dict[str, Any] = {
            "cudagraph": True,
            "guidance": False,
            "chunk_frames": CHUNK_FRAMES,
        }
        sig = inspect.signature(stream_fn)
        if "notes" in sig.parameters:
            kwargs["notes"] = self.notes
        if "sleep_fn" in sig.parameters:
            kwargs["sleep_fn"] = _noop_sleep

        gen = stream_fn(**kwargs)
        next_deadline = time.monotonic()

        for chunk in gen:
            now = time.monotonic()
            if next_deadline > now:
                time.sleep(next_deadline - now)
            next_deadline = max(now, next_deadline) + CHUNK_DURATION_S

            arr = np.asarray(chunk)
            if arr.dtype != np.int16:
                arr = np.clip(arr, -1.0, 1.0)
                arr = (arr * 32767.0).astype(np.int16)
            if arr.ndim == 1:
                arr = np.stack([arr, arr], axis=-1)
            yield arr.tobytes()


def create_app(processor: Any) -> FastAPI:
    app = FastAPI(title="AILiveBand Magenta RT2 Kaggle Server")

    @app.websocket("/ws/raw1")
    async def ws_raw1(ws: WebSocket) -> None:
        if not _authorized(ws):
            await ws.close(code=status.WS_1008_POLICY_VIOLATION)
            return

        await ws.accept()
        session = MagentaStreamSession(
            processor=processor,
            device="cuda" if torch.cuda.is_available() else "cpu",
        )
        out_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=8)
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()

        async def rx_mic() -> None:
            try:
                while not stop_event.is_set():
                    msg = await ws.receive()
                    if msg["type"] == "websocket.disconnect":
                        break
                    data = msg.get("bytes")
                    if data:
                        midi_note = await loop.run_in_executor(None, session.ingest_raw1, data)
                        if midi_note is not None:
                            await ws.send_json(
                                {"type": "pitch", "midi": midi_note, "ts": time.monotonic()}
                            )
            except WebSocketDisconnect:
                pass
            finally:
                stop_event.set()

        def producer_thread() -> None:
            try:
                for pcm_bytes in session.iter_stream():
                    if stop_event.is_set():
                        break
                    fut = asyncio.run_coroutine_threadsafe(out_queue.put(pcm_bytes), loop)
                    fut.result(timeout=5.0)
            except Exception:
                stop_event.set()

        async def tx_audio() -> None:
            try:
                while not stop_event.is_set():
                    try:
                        chunk = await asyncio.wait_for(out_queue.get(), timeout=0.5)
                    except asyncio.TimeoutError:
                        continue
                    await ws.send_bytes(chunk)
            except WebSocketDisconnect:
                pass
            finally:
                stop_event.set()

        rx_task = asyncio.create_task(rx_mic())
        tx_task = asyncio.create_task(tx_audio())
        loop.run_in_executor(None, producer_thread)

        await stop_event.wait()
        for t in (rx_task, tx_task):
            t.cancel()
        await asyncio.gather(rx_task, tx_task, return_exceptions=True)

    return app


def load_magenta_processor():
    # Replace with your exact import path from magenta-realtime-2-small revision
    # 7037d99551c84ac5c6afb7f1a5e58c65e7233dbb (bfloat16).
    from magenta_rt import load_processor  # type: ignore

    return load_processor()


if __name__ == "__main__":
    import uvicorn

    if not os.environ.get(AUTH_TOKEN_ENV):
        raise RuntimeError(f"Set {AUTH_TOKEN_ENV} before starting the server.")

    processor = load_magenta_processor()
    app = create_app(processor)
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8765")))
