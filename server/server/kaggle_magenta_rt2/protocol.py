import math
import struct
from dataclasses import dataclass
import numpy as np

RAW1_MAGIC = b"RAW1"
# Header layout: 4s magic, I sample_rate, H channels, H sample_width_bytes, I payload_bytes
RAW1_HEADER_STRUCT = struct.Struct("<4sIHHI")


@dataclass
class Raw1Frame:
    sample_rate: int
    channels: int
    pcm_int16: np.ndarray  # shape: (samples, channels) or (samples,)


def parse_raw1_chunk(data: bytes, default_sr: int = 16000) -> list[Raw1Frame]:
    """Parse one or more RAW1 frames.

    If `data` starts with RAW1_MAGIC and has a valid header, parses framed PCM16.
    Otherwise falls back to treating `data` as raw mono int16 PCM at `default_sr`
    until the exact repo header struct is confirmed.
    """
    frames: list[Raw1Frame] = []
    offset = 0
    n = len(data)

    while offset + RAW1_HEADER_STRUCT.size <= n and data[offset : offset + 4] == RAW1_MAGIC:
        magic, sr, channels, width, payload_len = RAW1_HEADER_STRUCT.unpack_from(data, offset)
        start = offset + RAW1_HEADER_STRUCT.size
        end = start + payload_len
        if width != 2 or channels < 1 or end > n:
            break
        pcm = np.frombuffer(data[start:end], dtype="<i2")
        if channels > 1:
            pcm = pcm.reshape(-1, channels)
        frames.append(Raw1Frame(sample_rate=sr, channels=channels, pcm_int16=pcm))
        offset = end

    if frames:
        return frames

    usable = (n // 2) * 2
    if usable > 0:
        pcm = np.frombuffer(data[:usable], dtype="<i2")
        frames.append(Raw1Frame(sample_rate=default_sr, channels=1, pcm_int16=pcm))
    return frames


def hz_to_midi(freq_hz: float) -> int:
    if freq_hz <= 0.0 or not math.isfinite(freq_hz):
        return -1
    midi = int(round(69.0 + 12.0 * math.log2(freq_hz / 440.0)))
    return midi if 0 <= midi < 128 else -1
