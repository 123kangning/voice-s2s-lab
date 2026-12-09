"""用 TTS 把用例文本合成为输入音频 data/audio/<id>.wav（多轮用例为 <id>-<轮次>.wav，16kHz 单声道）。

合成音是干净的普通话，比真人录音容易识别；想测真实效果，可以用自己录的同名 WAV 覆盖。
用法：uv run python -m voice_s2s_lab.synth [--force]
"""

from __future__ import annotations

import argparse
from xml.sax.saxutils import escape

from voice_s2s_lab.audio import SAMPLE_RATE, write_wav
from voice_s2s_lab.cases import load_cases
from voice_s2s_lab.config import dashscope_client, dashscope_config

PAD = b"\x00\x00" * (SAMPLE_RATE * 300 // 1000)  # 前后各 300ms 静音，模拟真实说话

# 需要逐个字母连读的词。用例文本保持原样，合成时用 SSML 的 say-as 标记：
# 「HDMI」原样合成会被读成「HD MI」，用逗号隔开又停顿太大（都经人耳确认），say-as 能连着读四个字母。
SPELL_OUT = ("HDMI",)


def tts_input(text: str) -> tuple[str, bool]:
    """返回 (送给 TTS 的文本, 是否 SSML)；不含 SPELL_OUT 的句子原样合成。"""
    if not any(term in text for term in SPELL_OUT):
        return text, False
    marked = escape(text)
    for term in SPELL_OUT:
        marked = marked.replace(term, f'<say-as interpret-as="characters">{term}</say-as>')
    return f"<speak>{marked}</speak>", True


def synthesize(client, cfg, text: str) -> bytes:
    text, ssml = tts_input(text)
    with client.audio.tts.connect(
        model=cfg.tts_model, voice=cfg.input_voice, format="pcm", sample_rate=SAMPLE_RATE,
        enable_ssml=True if ssml else None,
    ) as session:
        session.send_text(text)
        session.stop()
        return b"".join(session.audio_chunks())


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--force", action="store_true", help="覆盖已有音频")
    args = parser.parse_args()
    cfg = dashscope_config()
    client = dashscope_client(cfg)
    for turn in [t for case in load_cases() for t in case.turns]:
        if turn.audio_path.exists() and not args.force:
            print(f"skip {turn.audio_path.stem}（已存在）")
            continue
        pcm = synthesize(client, cfg, turn.text)
        write_wav(turn.audio_path, PAD + pcm + PAD, SAMPLE_RATE)
        print(f"ok   {turn.audio_path.stem} {len(pcm) / (SAMPLE_RATE * 2):.1f}s {turn.text}")

if __name__ == "__main__":
    main()
