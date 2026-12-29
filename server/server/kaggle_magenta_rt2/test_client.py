import argparse
import asyncio
import json
import struct
import time
import numpy as np
import soundfile as sf
import websockets

RAW1_HEADER_STRUCT = struct.Struct("<4sIHHI")


def pack_raw1(pcm_int16: np.ndarray, sample_rate: int) -> bytes:
    payload = pcm_int16.astype("<i2").tobytes()
    header = RAW1_HEADER_STRUCT.pack(b"RAW1", sample_rate, 1, 2, len(payload))
    return header + payload


async def run_test(uri: str, wav_path: str, token: str, frame_ms: int = 40) -> None:
    audio, sr = sf.read(wav_path, dtype="float32")
    if audio.ndim > 1:
        audio = audio.mean(axis=1)
    pcm = np.clip(audio * 32767.0, -32768, 32767).astype(np.int16)

    samples_per_frame = max(1, int(sr * frame_ms / 1000))
    headers = {"Authorization": f"Bearer {token}"}
    sep = "&" if "?" in uri else "?"
    ws_uri = f"{uri}{sep}token={token}"

    last_pitch_ts: float | None = None
    last_midi: int = -1
    first_audio_reported = False

    async with websockets.connect(ws_uri, additional_headers=headers, max_size=None) as ws:
        async def send_loop() -> None:
            for i in range(0, len(pcm), samples_per_frame):
                frame = pcm[i : i + samples_per_frame]
                await ws.send(pack_raw1(frame, sr))
                await asyncio.sleep(frame_ms / 1000.0)

        async def recv_loop() -> None:
            nonlocal last_pitch_ts, last_midi, first_audio_reported
            async for msg in ws:
                now = time.monotonic()
                if isinstance(msg, str):
                    ev = json.loads(msg)
                    if ev.get("type") == "pitch":
                        midi = ev.get("midi", -1)
                        if midi >= 0 and midi != last_midi:
                            last_midi = midi
                            last_pitch_ts = now
                            first_audio_reported = False
                            print(f"[pitch] midi={midi} at t={now:.3f}")
                elif isinstance(msg, bytes):
                    if last_pitch_ts is not None and not first_audio_reported:
                        delay_s = now - last_pitch_ts
                        first_audio_reported = True
                        print(f"[delay] note-to-sound={delay_s:.3f}s (midi={last_midi})")

        await asyncio.gather(send_loop(), recv_loop())


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--uri", required=True, help="ws://... or wss://.../ws/raw1")
    p.add_argument("--wav", required=True)
    p.add_argument("--token", required=True)
    args = p.parse_args()
    asyncio.run(run_test(args.uri, args.wav, args.token))
