"""按明细里记录的用量估算每轮成本（元）。

单价是 2026-12-08 查到的北京地域原价，不含免费额度和折扣，实际以账单为准。来源见 docs/cost.md。
没有单价的模型返回 None，不猜。
"""

from __future__ import annotations

from typing import Any

USD_TO_CNY = 7.1

# 实时语音模型，元/百万 token：文本输入、音频输入、文本输出、音频输出，以及输出语音时伴随的文字是否另外计费
REALTIME_PRICES: dict[str, tuple[float, float, float, float, bool]] = {
    "qwen3.8-omni-flash-realtime": (1.5, 6, 4.5, 12, True),
    "qwen-audio-3.1-realtime-flash": (1.5, 6, 4.5, 12, False),
    "qwen-audio-3.1-realtime-plus": (5, 40, 40, 150, False),
}

# DeepSeek，美元/百万 token：缓存未命中输入、缓存命中输入、输出（高峰价，2026-12-09 在官方价格页核实）
DEEPSEEK_PRICES: dict[str, tuple[float, float, float]] = {
    "deepseek-flash": (0.30, 0.006, 1.20),
    "deepseek-v4-pro": (1.32, 0.044, 3.96),
}

ASR_PRICES = {"paraformer-realtime-v2": 0.00024}  # 元/秒（按输入音频时长）
TTS_PRICES = {"qwen-audio-3.0-tts-flash": 1 / 10000}  # 元/字符


def realtime_cost(model: str, usage: list[dict[str, Any]]) -> float | None:
    if model not in REALTIME_PRICES:
        return None
    text_in, audio_in, text_out, audio_out, bill_text_with_audio = REALTIME_PRICES[model]
    total = 0.0
    for u in usage:  # 一轮里每次 response 都把整段上下文重新计费
        i = u.get("input_tokens_details", {})
        o = u.get("output_tokens_details", {})
        total += i.get("text_tokens", 0) * text_in + i.get("audio_tokens", 0) * audio_in
        total += o.get("audio_tokens", 0) * audio_out
        if bill_text_with_audio or not o.get("audio_tokens"):
            total += o.get("text_tokens", 0) * text_out
    return total / 1e6


def cascade_cost(llm_model: str, asr_model: str, tts_model: str, row: dict[str, Any]) -> float | None:
    if llm_model not in DEEPSEEK_PRICES or asr_model not in ASR_PRICES or tts_model not in TTS_PRICES:
        return None
    miss, hit, out = DEEPSEEK_PRICES[llm_model]
    llm = sum(
        u.get("prompt_cache_miss_tokens", 0) * miss + u.get("prompt_cache_hit_tokens", 0) * hit
        + u.get("completion_tokens", 0) * out
        for u in row["llm_usage"]
    ) / 1e6 * USD_TO_CNY
    return llm + row["asr_audio_s"] * ASR_PRICES[asr_model] + row["tts_chars"] * TTS_PRICES[tts_model]
