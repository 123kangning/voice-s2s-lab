"""从 .env / 环境变量读取配置。缺必填 key 时直接报错，不静默跳过。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env")


def _require(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise SystemExit(f"缺少环境变量 {name}，请在 .env 中配置（参考 .env.example）")
    return value


@dataclass(frozen=True)
class DashScopeConfig:
    api_key: str
    workspace: str | None
    asr_model: str
    tts_model: str
    tts_voice: str
    input_voice: str
    omni_model: str
    omni_voice: str


@dataclass(frozen=True)
class DeepSeekConfig:
    api_key: str
    base_url: str
    model: str


def dashscope_config() -> DashScopeConfig:
    return DashScopeConfig(
        api_key=_require("DASHSCOPE_API_KEY"),
        # 可选：不填时 SDK 回退到共享网关 dashscope.aliyuncs.com（会打一条 warning）
        workspace=os.getenv("DASHSCOPE_WORKSPACE_ID", "").strip() or None,
        asr_model=os.getenv("ASR_MODEL", "paraformer-realtime-v2"),
        tts_model=os.getenv("TTS_MODEL", "qwen-audio-3.0-tts-flash"),
        tts_voice=os.getenv("TTS_VOICE", "longanhuan_v3.6"),
        input_voice=os.getenv("INPUT_VOICE", os.getenv("TTS_VOICE", "longanhuan_v3.6")),
        omni_model=os.getenv("OMNI_MODEL", "qwen-audio-3.1-realtime-flash"),
        omni_voice=os.getenv("OMNI_VOICE", "longanqian_v3.1"),
    )


def deepseek_config(model: str | None = None) -> DeepSeekConfig:
    return DeepSeekConfig(
        api_key=_require("DEEPSEEK_API_KEY"),
        base_url=os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
        model=model or os.getenv("DEEPSEEK_MODEL", "deepseek-v4-pro"),
    )


def dashscope_client(cfg: DashScopeConfig):
    import dashscope

    return dashscope.Client(api_key=cfg.api_key, workspace=cfg.workspace, region="cn-beijing")
