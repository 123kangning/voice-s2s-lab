"""音频读写与按真实时间节奏发送。

两个实验都用同一份 16kHz/16bit/单声道 PCM 输入，并按真实说话速度每 100ms 发一包，
最后一包发出的时刻记为 t0（用户说完）。所有时延都从 t0 算起。
"""

from __future__ import annotations

import time
import wave
from pathlib import Path
from typing import Callable

SAMPLE_RATE = 16000
CHUNK_MS = 100
CHUNK_BYTES = SAMPLE_RATE * 2 * CHUNK_MS // 1000  # 3200


def read_pcm16k(path: Path) -> bytes:
    with wave.open(str(path), "rb") as w:
        if (w.getframerate(), w.getsampwidth(), w.getnchannels()) != (SAMPLE_RATE, 2, 1):
            raise ValueError(
                f"{path} 需要 16kHz/16bit/单声道 WAV，实际 "
                f"{w.getframerate()}Hz/{w.getsampwidth() * 8}bit/{w.getnchannels()}ch"
            )
        return w.readframes(w.getnframes())


def write_wav(path: Path, pcm: bytes, sample_rate: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)


def chunks(pcm: bytes) -> list[bytes]:
    return [pcm[i : i + CHUNK_BYTES] for i in range(0, len(pcm), CHUNK_BYTES)]


def send_paced(pcm: bytes, send: Callable[[bytes], None]) -> float:
    """按真实时间节奏发送；返回这段音频真实播完的 time.monotonic()（t0）。

    每包在它的起始时刻发出，所以最后一包发完后还要等到它的结束时刻，t0 才是「用户说完」。
    """
    start = time.monotonic()
    for i, chunk in enumerate(chunks(pcm)):
        delay = start + i * CHUNK_MS / 1000 - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        send(chunk)
    end = start + len(pcm) / (SAMPLE_RATE * 2)
    delay = end - time.monotonic()
    if delay > 0:
        time.sleep(delay)
    return time.monotonic()


def ms_after(t: float | None, t0: float) -> int | None:
    """t 相对 t0 的毫秒数；没发生的事件记 None。"""
    return None if t is None else int((t - t0) * 1000)
