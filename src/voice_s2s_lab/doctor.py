"""环境自检：快速开始的每一步做对了没有。人和 AI 助手都可以跑。

  uv run python -m voice_s2s_lab.doctor

逐项打印 [通过] / [失败] / [提示]，全部必需项通过时退出码为 0。不会打印任何 Key 的内容。
"""

from __future__ import annotations

import os
import socket
import sys

from dotenv import dotenv_values

from voice_s2s_lab.config import ROOT

ENV_FILE = ROOT / ".env"
DEMO_PORT = 8765


def _report(ok: bool | None, item: str, detail: str = "") -> bool:
    mark = {True: "通过", False: "失败", None: "提示"}[ok]
    print(f"[{mark}] {item}" + (f"：{detail}" if detail else ""))
    return ok is not False


def _env_value(name: str, in_file: dict[str, str | None]) -> tuple[str | None, bool]:
    """返回 (实际生效的值, 是否被终端里同名的空变量挡住了 .env 的值)。"""
    file_value = (in_file.get(name) or "").strip()
    if name in os.environ and not os.environ[name].strip() and file_value:
        return None, True
    return os.environ.get(name, "").strip() or file_value or None, False


def _shadowed_hint(name: str) -> str:
    return f".env 里填了，但终端里有一个同名的空环境变量把它挡住了。先运行 unset {name} 再试"


def _dashscope_works(key: str) -> tuple[bool, str]:
    os.environ["DASHSCOPE_API_KEY"] = key
    from voice_s2s_lab.config import dashscope_client, dashscope_config

    cfg = dashscope_config()
    try:
        with dashscope_client(cfg).audio.realtime.connect(model=cfg.omni_model) as session:
            for event in session.events():
                if event.get("type") == "session.created":
                    return True, f"能连上实时模型 {cfg.omni_model}"
                if event.get("type") == "error":
                    return False, str(event.get("error"))[:150]
    except Exception as exc:
        if "401" in str(exc):
            return False, "Key 无效或没有权限（401），或百炼服务没开通、地域不是北京"
        return False, f"{type(exc).__name__}: {str(exc)[:150]}"
    return False, "连接后没有收到会话事件"


def _deepseek_works(key: str) -> tuple[bool, str]:
    from openai import OpenAI

    try:
        models = [m.id for m in OpenAI(api_key=key, base_url="https://api.deepseek.com").models.list().data]
    except Exception as exc:
        return False, "Key 无效（401）" if "401" in str(exc) else f"{type(exc).__name__}: {str(exc)[:150]}"
    return True, f"可用模型 {', '.join(models)}"


def _port_free(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("localhost", port)) != 0


def main() -> None:
    ok = _report(sys.version_info >= (3, 11), "Python 3.11+", sys.version.split()[0])
    if not ENV_FILE.exists():
        _report(False, ".env 文件", "不存在，先运行 cp .env.example .env，再把百炼 Key 填到第一行")
        sys.exit(1)
    _report(True, ".env 文件", str(ENV_FILE))
    in_file = dotenv_values(ENV_FILE)

    key, shadowed = _env_value("DASHSCOPE_API_KEY", in_file)
    if shadowed:
        _report(False, "百炼 Key（DASHSCOPE_API_KEY）", _shadowed_hint("DASHSCOPE_API_KEY"))
        ok = False
    elif key is None:
        _report(False, "百炼 Key（DASHSCOPE_API_KEY）", "没填。申请地址 https://bailian.console.aliyun.com/cn-beijing/model/settings/api-key")
        ok = False
    else:
        works, detail = _dashscope_works(key)
        ok = _report(works, "百炼 Key（DASHSCOPE_API_KEY）", detail) and ok

    ds_key, ds_shadowed = _env_value("DEEPSEEK_API_KEY", in_file)
    if ds_shadowed:
        _report(None, "DeepSeek Key（DEEPSEEK_API_KEY）", _shadowed_hint("DEEPSEEK_API_KEY") + "；只影响评测")
    elif ds_key is None:
        _report(None, "DeepSeek Key（DEEPSEEK_API_KEY）", "没填；只体验 Demo 不需要，跑评测才需要")
    else:
        works, detail = _deepseek_works(ds_key)
        _report(works or None, "DeepSeek Key（DEEPSEEK_API_KEY）", detail if works else detail + "；只影响评测，不影响 Demo")

    if _port_free(DEMO_PORT):
        _report(True, f"Demo 端口 {DEMO_PORT}", "空闲")
    else:
        _report(None, f"Demo 端口 {DEMO_PORT}", "已被占用：可能 Demo 已经在运行，直接打开 http://localhost:8765；否则先关掉占用它的程序")

    print()
    if ok:
        print("必需项全部通过。启动 Demo：uv run python -m voice_s2s_lab.demo")
    else:
        print("有必需项没通过，按上面的提示处理后再运行本命令。")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
