"""跑对照实验并汇总。

  uv run python -m voice_s2s_lab.bench --exp e0 e1
  uv run python -m voice_s2s_lab.bench --exp e0 --model deepseek-v4-pro --cases c01,c12

输出到 results/<时间戳>/：每个实验一个 jsonl（逐条明细）、回复音频 audio/<实验>/<用例>.wav、summary.md。
"""

from __future__ import annotations

import argparse
import json
import math
import time
import traceback
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from voice_s2s_lab.audio import write_wav
from voice_s2s_lab.cases import load_cases, score_turn
from voice_s2s_lab.config import ROOT, dashscope_client, dashscope_config, deepseek_config
from voice_s2s_lab.pricing import cascade_cost, realtime_cost


def percentile(values: list[int], p: float) -> int | None:
    """最近秩法分位数；空列表返回 None。"""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(p / 100 * len(ordered)) - 1)]


def build_runner(exp: str, model: str | None):
    ds_cfg = dashscope_config()
    client = dashscope_client(ds_cfg)
    if exp == "e0":
        from voice_s2s_lab.e0_cascade import OUTPUT_RATE, CascadeRunner

        llm_cfg = deepseek_config(model)
        cost = lambda row: cascade_cost(llm_cfg.model, ds_cfg.asr_model, ds_cfg.tts_model, row)  # noqa: E731
        return f"e0-{llm_cfg.model}", CascadeRunner(client, ds_cfg, llm_cfg), OUTPUT_RATE, cost
    from voice_s2s_lab.e1_omni import OUTPUT_RATE, OmniRunner

    cost = lambda row: realtime_cost(ds_cfg.omni_model, row["usage"])  # noqa: E731
    return f"e1-{ds_cfg.omni_model}", OmniRunner(client, ds_cfg), OUTPUT_RATE, cost


def summarize(label: str, rows: list[dict[str, Any]]) -> str:
    done = [r for r in rows if not r.get("error")]
    correct = sum(r["correct"] for r in done)
    mild_fail = sum(not r["correct"] and r.get("severity") == 0 for r in done)
    acceptable = correct + mild_fail
    failed = [r for r in done if not r["correct"]]
    by_sev = {level: sum(r.get("severity") == level for r in failed) for level in (2, 1, 0)}
    ttfa = [r["ttfa_ms"] for r in done if r.get("ttfa_ms") is not None]
    finish = [r["audio_done_ms"] for r in done if r.get("audio_done_ms") is not None]
    costs = [r["cost_yuan"] for r in done if r.get("cost_yuan") is not None]
    cost = f"{sum(costs) / len(costs) * 100:.3f}" if costs else "-"  # 分/轮
    by_cat: dict[str, list[bool]] = defaultdict(list)
    for r in done:
        by_cat[r["category"]].append(r["correct"])
    cats = "，".join(f"{c} {sum(v)}/{len(v)}" for c, v in sorted(by_cat.items()))
    # 多轮用例另算「整段对话每轮都对」的数量（任一轮出错或判错都不算）
    dialogs: dict[tuple[str, int], list[bool]] = defaultdict(list)
    for r in rows:
        if r["turns"] > 1:
            dialogs[(r["case"], r["repeat"])].append(not r.get("error") and r["correct"])
    if dialogs:
        cats += f"；多轮整段对话全对 {sum(all(v) for v in dialogs.values())}/{len(dialogs)}"
    if done:
        cats += (
            f"；可接受 {acceptable}/{len(done)}（轻度失败不计）"
            f"；失败 严重 {by_sev[2]} 一般 {by_sev[1]} 轻度 {by_sev[0]}"
        )
    acc = f"{correct}/{len(done)}" if done else "-"
    return (
        f"| {label} | {len(rows)} | {len(rows) - len(done)} | {acc} | "
        f"{percentile(ttfa, 50)} | {percentile(ttfa, 95)} | {percentile(finish, 50)} | {cost} | {cats} |"
    )


SUMMARY_HEADER = (
    "| 实验 | 条数 | 出错 | 工具调用正确 | TTFA P50(ms) | TTFA P95(ms) | 音频生成完 P50(ms) | 每轮成本(分) | 分类正确数 |\n"
    "|---|---|---|---|---|---|---|---|---|"
)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--exp", nargs="+", choices=["e0", "e1"], required=True)
    parser.add_argument("--model", help="E0 使用的 DeepSeek 模型，默认读 DEEPSEEK_MODEL")
    parser.add_argument("--cases", help="逗号分隔的用例 id，默认全部")
    parser.add_argument("--repeat", type=int, default=1, help="每条用例重复次数（看时延波动）")
    args = parser.parse_args()

    cases = load_cases()
    if args.cases:
        wanted = set(args.cases.split(","))
        cases = [c for c in cases if c.id in wanted]
    missing = [t.audio_path.name for c in cases for t in c.turns if not t.audio_path.exists()]
    if missing:
        raise SystemExit(f"缺少输入音频 {missing}，先运行 uv run python -m voice_s2s_lab.synth")

    out_dir = ROOT / "results" / datetime.now().strftime("%Y%m%d-%H%M%S")
    lines = [SUMMARY_HEADER]
    for exp in args.exp:
        label, runner, output_rate, cost_of = build_runner(exp, args.model)
        rows: list[dict[str, Any]] = []
        jsonl = out_dir / f"{label}.jsonl"
        jsonl.parent.mkdir(parents=True, exist_ok=True)
        for rep in range(args.repeat):
            for case in cases:
                started = time.monotonic()
                try:
                    outputs = runner.run(case)
                    error = None
                except Exception as exc:  # 单条失败不影响其他用例，错误写进明细
                    outputs, error = [], f"{type(exc).__name__}: {exc}"
                    traceback.print_exc()
                wall_s = round(time.monotonic() - started, 2)
                for i, turn in enumerate(case.turns):
                    row: dict[str, Any] = {
                        "exp": label, "case": case.id, "category": case.category, "turn": i + 1,
                        "turns": len(case.turns), "text": turn.text, "repeat": rep, "severity": turn.severity,
                    }
                    if i < len(outputs):
                        result, audio = outputs[i]
                        row.update(result, correct=score_turn(turn, result["calls"], result["state_before"], result["state_after"]))
                        row["cost_yuan"] = cost_of(row)
                        if audio:
                            suffix = f"-{i + 1}" if len(case.turns) > 1 else ""
                            write_wav(out_dir / "audio" / label / f"{case.id}{suffix}-{rep}.wav", audio, output_rate)
                    else:
                        row["error"] = error
                    row["wall_s"] = wall_s
                    rows.append(row)
                    with jsonl.open("a", encoding="utf-8") as f:
                        f.write(json.dumps(row, ensure_ascii=False) + "\n")
                    mark = "ERR" if row.get("error") else ("✓" if row["correct"] else "✗")
                    print(f"[{label}] {case.id}#{i + 1} {mark} ttfa={row.get('ttfa_ms')}ms calls={row.get('calls')} reply={row.get('reply_text', '')[:40]!r}")
        lines.append(summarize(label, rows))

    summary = "\n".join(lines)
    (out_dir / "summary.md").write_text(summary + "\n", encoding="utf-8")
    print("\n" + summary + f"\n\n明细：{out_dir}")


if __name__ == "__main__":
    main()
