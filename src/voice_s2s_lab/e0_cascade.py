"""E0 级联基线：流式 ASR → DeepSeek（流式 + 工具调用）→ 流式 TTS。

时间线（都相对 t0 = 用户说完）：
  asr_ms              ASR 给出最终文本
  llm_first_token_ms  每一轮模型调用的首个流式 chunk
  ttfa_ms             TTS 吐出第一包音频（首音时延）
  audio_done_ms       TTS 吐出最后一包音频（不含播放时长）
ASR 和 TTS 的连接都在 t0 之前建好，LLM 客户端跨用例复用——对应生产里的连接预热，E1 同理。
"""

from __future__ import annotations

import copy
import threading
import time
from typing import Any

from openai import OpenAI

from voice_s2s_lab.audio import SAMPLE_RATE, ms_after, read_pcm16k, send_paced
from voice_s2s_lab.cases import Case, Turn
from voice_s2s_lab.config import DashScopeConfig, DeepSeekConfig
from voice_s2s_lab.room import SYSTEM_PROMPT, TOOLS, Room, parse_args

OUTPUT_RATE = 24000
MAX_ROUNDS = 5  # 与 E1 同一上限。触顶后不再请求下一轮




class CascadeRunner:
    def __init__(self, ds_client, ds_cfg: DashScopeConfig, llm_cfg: DeepSeekConfig) -> None:
        self.ds = ds_client
        self.ds_cfg = ds_cfg
        self.llm_cfg = llm_cfg
        self.llm = OpenAI(api_key=llm_cfg.api_key, base_url=llm_cfg.base_url)

    def run(self, case: Case) -> list[tuple[dict[str, Any], bytes]]:
        """逐轮运行；多轮时共用同一个 Room 和消息历史（模型带着前几轮的真实历史往下走）。"""
        room = Room(case.initial)
        messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}]
        outputs = []
        for turn in case.turns:
            before = copy.deepcopy(room.state)
            result, audio = self._run_turn(turn, room, messages)
            outputs.append(({**result, "state_before": before, "state_after": copy.deepcopy(room.state)}, audio))
        return outputs

    def _run_turn(self, turn: Turn, room: Room, messages: list[dict[str, Any]]) -> tuple[dict[str, Any], bytes]:
        pcm = read_pcm16k(turn.audio_path)
        cfg = self.ds_cfg
        with (
            self.ds.audio.asr.recognize(model=cfg.asr_model, format="pcm", sample_rate=SAMPLE_RATE) as asr,
            self.ds.audio.tts.connect(
                model=cfg.tts_model, voice=cfg.tts_voice, format="pcm", sample_rate=OUTPUT_RATE
            ) as tts,
        ):
            # ── ASR：一边按真实节奏发音频，一边在另一个线程收结果 ──
            sentences: list[str] = []
            asr_done: list[float] = []

            def read_asr() -> None:
                for result in asr.results():
                    if result.is_sentence_end():
                        sentences.append(result.get_sentence()["text"])
                asr_done.append(time.monotonic())

            asr_reader = threading.Thread(target=read_asr, daemon=True)
            asr_reader.start()
            t0 = send_paced(pcm, asr.send_audio_frame)
            asr.stop()
            asr_reader.join()
            transcript = "".join(sentences)

            # ── TTS：收音频的线程先跑起来，LLM 的文本一到就送进去 ──
            audio: list[bytes] = []
            audio_times: list[float] = []

            def read_tts() -> None:
                for chunk in tts.audio_chunks():
                    audio_times.append(time.monotonic())
                    audio.append(chunk)

            tts_reader = threading.Thread(target=read_tts, daemon=True)
            tts_reader.start()
            llm_result = self._llm_rounds(transcript, tts.send_text, t0, room, messages)
            tts.stop()
            tts_reader.join()

        result = {
            "transcript": transcript,
            "asr_ms": ms_after(asr_done[0], t0),
            "asr_audio_s": round(len(pcm) / (SAMPLE_RATE * 2), 2),  # ASR 按音频时长计费
            "tts_chars": len(llm_result["reply_text"]),  # TTS 按字符计费
            "ttfa_ms": ms_after(audio_times[0], t0) if audio_times else None,
            "audio_done_ms": ms_after(audio_times[-1], t0) if audio_times else None,
            **llm_result,
        }
        return result, b"".join(audio)

    def _llm_rounds(
        self, transcript: str, speak, t0: float, room: Room, messages: list[dict[str, Any]]
    ) -> dict[str, Any]:
        messages.append({"role": "user", "content": transcript})
        calls: list[dict[str, Any]] = []
        first_token_ms: list[int | None] = []
        reply: list[str] = []
        usage: list[dict[str, Any]] = []
        hit_max_rounds = False
        for round_i in range(MAX_ROUNDS):
            stream = self.llm.chat.completions.create(
                model=self.llm_cfg.model,
                messages=messages,
                tools=TOOLS,
                stream=True,
                stream_options={"include_usage": True},
                extra_body={"thinking": {"type": "disabled"}},
            )
            first: float | None = None
            content: list[str] = []
            pending: dict[int, dict[str, str]] = {}
            for chunk in stream:
                if first is None:
                    first = time.monotonic()
                if chunk.usage:  # include_usage 时最后一包只带用量、没有 choices
                    usage.append(chunk.usage.model_dump(exclude_none=True))
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                if delta.content:
                    content.append(delta.content)
                    speak(delta.content)  # 直接把增量文本送给流式 TTS，由 TTS 服务端断句
                for tc in delta.tool_calls or []:
                    slot = pending.setdefault(tc.index, {"id": "", "name": "", "arguments": ""})
                    if tc.id:
                        slot["id"] = tc.id
                    if tc.function and tc.function.name:
                        slot["name"] = tc.function.name
                    if tc.function and tc.function.arguments:
                        slot["arguments"] += tc.function.arguments
            first_token_ms.append(ms_after(first, t0))
            reply.extend(content)
            if not pending:
                messages.append({"role": "assistant", "content": "".join(content)})
                break
            ordered = [pending[i] for i in sorted(pending)]
            messages.append({
                "role": "assistant",
                "content": "".join(content) or None,
                "tool_calls": [
                    {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}}
                    for c in ordered
                ],
            })
            for c in ordered:
                calls.append({"name": c["name"], "args": parse_args(c["arguments"])})
                messages.append({
                    "role": "tool",
                    "tool_call_id": c["id"],
                    "content": room.execute_json(c["name"], c["arguments"]),
                })
            if round_i + 1 == MAX_ROUNDS:
                hit_max_rounds = True  # 工具结果已写入历史，不再请求下一轮
                break
        return {
            "calls": calls,
            "reply_text": "".join(reply),
            "llm_rounds": len(first_token_ms),
            "llm_first_token_ms": first_token_ms,
            "hit_max_rounds": hit_max_rounds,
        }
