"""Windows 计划任务入口：后台运行 Service 并写入 UTF-8 日志。"""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Sequence

from service_runner import PROJECT_ROOT, SERVICE_BUSY_EXIT_CODE, service_env


LOG_PATH = PROJECT_ROOT / "logs" / "service_scheduled.log"
MAX_LOG_BYTES = 20 * 1024 * 1024
BJ_TZ = timezone(timedelta(hours=8))


def run_logged(command: Sequence[str], log_path: Path) -> int:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    rotation_error = None
    try:
        if log_path.is_file() and log_path.stat().st_size >= MAX_LOG_BYTES:
            # 只轮换这一份定时日志；正在查看时可能无法改名，继续追加即可。
            log_path.replace(log_path.with_suffix(".previous.log"))
    except OSError as exc:
        rotation_error = exc

    with log_path.open("a", encoding="utf-8", buffering=1) as log:
        def record(message: str) -> None:
            now = datetime.now(BJ_TZ).isoformat(sep=" ", timespec="seconds")
            log.write(f"[{now}] {message}\n")

        record("启动 AHNS Service 定时任务。")
        if rotation_error is not None:
            record(f"日志无法轮换，本轮继续追加：{rotation_error}")
        env = service_env()
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GCM_INTERACTIVE"] = "Never"
        try:
            # 直接合并子进程的标准输出和错误流，避免 PowerShell 重定向导致乱码。
            with subprocess.Popen(
                command,
                cwd=PROJECT_ROOT,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding="utf-8",
                errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ) as process:
                assert process.stdout is not None
                for line in process.stdout:
                    log.write(line)
                code = process.wait()
        except OSError as exc:
            record(f"运行出错：{exc}")
            code = 1
        if code == SERVICE_BUSY_EXIT_CODE:
            record(f"等待其他 AHNS 任务超时，本轮跳过；退出码={code}。")
        else:
            record(f"AHNS Service 定时任务结束；退出码={code}。")
        return code


def main() -> int:
    # pythonw 隐藏启动器窗口；子进程用同一环境的 python.exe 运行并捕获输出。
    python = Path(sys.executable)
    if os.name == "nt":
        python = python.with_name("python.exe")
    return run_logged([
        str(python), "-u", str(PROJECT_ROOT / "service_runner.py"),
        "--python-exe", str(python), "--scheduled",
    ], LOG_PATH)


if __name__ == "__main__":
    raise SystemExit(main())
