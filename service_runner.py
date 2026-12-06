"""
service_runner.py

小电脑服务器的一次性控制入口：
1. 同步远程仓库；
2. 运行 service_main.py 或指定的维护脚本；
3. 提交源码/配置/缓存变化；
4. 再同步并推送。

未来接入邮件、HTTP/Webhook 或其他消息触发器时，直接调用
run_service_once(...) 即可，不需要重复实现 Git 和运行流程。
"""
from __future__ import annotations

import argparse
import errno
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator, Sequence


PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_SERVICE_PYTHON = r"D:\anaconda\envs\py310\python.exe"
DEFAULT_PRIMARY_REMOTE = os.environ.get("AHNS_SERVICE_PRIMARY_REMOTE", "gitee")
DEFAULT_FALLBACK_REMOTE = os.environ.get("AHNS_SERVICE_FALLBACK_REMOTE", "").strip() or None
SERVICE_LOCK_PATH = PROJECT_ROOT / "logs" / "service_workspace.lock"
SERVICE_BUSY_EXIT_CODE = 75
SCHEDULED_LOCK_WAIT_SECONDS = 15 * 60
LOCAL_CHANGE_COMMIT_MESSAGE = "Update service local changes [skip ci]"
RUNTIME_CHANGE_COMMIT_MESSAGE = "Update service runtime changes [skip ci]"
FUND_CACHE_REFRESH_COMMIT_MESSAGE = "Refresh service fund caches [skip ci]"
SERVICE_GIT_USER_NAME = "ahns-service[bot]"
SERVICE_GIT_USER_EMAIL = "ahns-service@local"


class ServiceRunnerError(RuntimeError):
    """服务端 runner 的可读错误。"""


@dataclass
class ServiceRunResult:
    service_exit_code: int
    git_commits_created: bool


@dataclass
class FundCacheRefreshResult:
    """限购与持仓缓存强刷任务的执行结果。"""

    refresh_exit_code: int
    git_commits_created: bool


def log(message: str) -> None:
    print(f"[AHNS-SERVICE] {message}", flush=True)


@contextmanager
def service_workspace_lock(wait_seconds: float = 0) -> Iterator[bool]:
    """锁住同一检出的 Git 和业务缓存；进程退出后由操作系统释放。"""
    SERVICE_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + wait_seconds
    with SERVICE_LOCK_PATH.open("a+b", buffering=0) as handle:
        waiting = False
        while not waiting or time.monotonic() < deadline:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
            else:
                yield True
                return

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if not waiting:
                log(f"已有 AHNS 任务在运行，最多等待 {wait_seconds:g} 秒。")
                waiting = True
            time.sleep(min(1, remaining))
    yield False


def format_command(args: Sequence[str | os.PathLike[str]]) -> str:
    return " ".join(str(arg) for arg in args)


def run_command(
    args: Sequence[str | os.PathLike[str]],
    *,
    cwd: Path = PROJECT_ROOT,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    log(format_command(args))
    result = subprocess.run(
        [str(arg) for arg in args],
        cwd=str(cwd),
        env=env,
        check=False,
    )
    if check and result.returncode != 0:
        raise ServiceRunnerError(
            f"{format_command(args)} failed with exit code {result.returncode}"
        )
    return result


def git_output(
    args: Sequence[str],
    *,
    check: bool = True,
    allow_exit_codes: set[int] | None = None,
) -> tuple[int, str]:
    full_args = ["git", *args]
    result = subprocess.run(
        full_args,
        cwd=str(PROJECT_ROOT),
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    allowed = allow_exit_codes or set()
    if check and result.returncode != 0 and result.returncode not in allowed:
        message = (result.stderr or result.stdout or "").strip()
        raise ServiceRunnerError(
            f"{format_command(full_args)} failed with exit code {result.returncode}: {message}"
        )
    return result.returncode, (result.stdout or "").strip()


def run_git(args: Sequence[str]) -> None:
    run_command(["git", *args])


def get_git_config_value(key: str) -> str:
    code, output = git_output(["config", "--get", key], allow_exit_codes={1})
    if code == 1:
        return ""
    return output.strip()


def ensure_git_identity() -> None:
    if not get_git_config_value("user.name"):
        run_git(["config", "user.name", SERVICE_GIT_USER_NAME])
    if not get_git_config_value("user.email"):
        run_git(["config", "user.email", SERVICE_GIT_USER_EMAIL])


def current_branch() -> str:
    _, branch = git_output(["branch", "--show-current"])
    branch = branch.strip()
    if not branch:
        raise ServiceRunnerError("Current HEAD is detached; service runner requires a branch.")
    return branch


def remote_candidates(primary_remote: str, fallback_remote: str | None = None) -> list[str]:
    candidates: list[str] = []
    for remote in (primary_remote, fallback_remote):
        remote = str(remote or "").strip()
        if remote and remote not in candidates:
            candidates.append(remote)
    available: list[str] = []
    unavailable: list[str] = []
    for remote in candidates:
        code, _ = git_output(["remote", "get-url", remote], check=False)
        if code == 0:
            available.append(remote)
        else:
            unavailable.append(remote)
    if unavailable:
        log("Configured git remote is not available locally: " + ", ".join(unavailable))
    if not available:
        raise ServiceRunnerError("At least one configured git remote must exist locally.")
    return available


def remote_url(remote: str) -> str:
    remote = str(remote or "").strip()
    if not remote:
        raise ServiceRunnerError("Git remote name is empty.")
    _, url = git_output(["remote", "get-url", remote])
    url = url.strip()
    if not url:
        raise ServiceRunnerError(f"Git remote '{remote}' is not configured.")
    return url


def origin_url() -> str:
    return remote_url("origin")


def pull_with_fallback(branch: str, remotes: Sequence[str]) -> str:
    failures: list[str] = []
    for remote in remotes:
        log(f"Pull from {remote}/{branch}.")
        result = run_command(["git", "pull", "--rebase", remote, branch], check=False)
        if result.returncode == 0:
            return remote
        failures.append(f"{remote}: exit code {result.returncode}")
    raise ServiceRunnerError(
        "git pull failed for all configured remotes: " + "; ".join(failures)
    )


def staged_files() -> list[str]:
    _, output = git_output(["diff", "--cached", "--name-only"])
    return [line.strip() for line in output.splitlines() if line.strip()]


def is_blocked_path(path: str) -> bool:
    normalized = path.replace("\\", "/").strip()
    lower = normalized.lower()
    return (
        lower.startswith("cache/market_breadth_local/")
        or (lower.startswith("cache/market_breadth/") and lower.endswith(".tmp"))
        or lower == ".env"
        or lower.startswith(".env.")
        or lower == "tools/email_local_config.py"
        or lower == "sent_email_log.json"
        or lower.startswith("output/")
        or lower.startswith("logs/")
        or lower.startswith("__pycache__/")
        or "/__pycache__/" in lower
        or lower.startswith(".vscode/")
        or lower.startswith(".idea/")
        or lower.endswith(".log")
        or lower.endswith(".pyc")
        or lower.endswith(".pyo")
        or lower.endswith(".pyd")
    )


def assert_staged_files_are_safe(files: Iterable[str]) -> None:
    blocked = [path for path in files if is_blocked_path(path)]
    if blocked:
        run_git(["reset", "--quiet"])
        raise ServiceRunnerError(
            "Refusing to commit sensitive or ignored-style paths: " + ", ".join(blocked)
        )


def save_repo_changes(message: str, *, cache_only: bool = False) -> bool:
    if cache_only:
        run_git(["add", "-A", "--", "cache/"])
    else:
        run_git(["add", "-A"])
    files = staged_files()
    if not files:
        log("No repository changes to commit.")
        return False

    if cache_only:
        if any(not path.startswith("cache/") or is_blocked_path(path) for path in files):
            raise ServiceRunnerError("暂存区含非运行缓存或敏感文件，定时任务不会提交。")
    else:
        assert_staged_files_are_safe(files)
    ensure_git_identity()
    run_git(["commit", "-m", message])
    return True


def assert_outgoing_commits_are_cache_only(remote: str, branch: str) -> bool:
    """检查每个待推送提交，避免把未同步的源码或 Gitee 指令一并发布。"""
    _, paths = git_output([
        "log", "--format=", "--name-only", "-z", "-m", "--no-renames",
        f"refs/remotes/{remote}/{branch}..HEAD", "--",
    ])
    changed = [path for path in paths.split("\0") if path]
    if any(not path.startswith("cache/") or is_blocked_path(path) for path in changed):
        raise ServiceRunnerError("本地有尚未同步的非缓存提交，定时任务不会推送，请检查 Git 提交。")
    return bool(changed)


def push_with_retry(branch: str, remote: str = "origin", *, cache_only: bool = False) -> None:
    for attempt in range(1, 3):
        if cache_only:
            assert_outgoing_commits_are_cache_only(remote, branch)
        log(f"Push attempt {attempt} to {remote}.")
        result = run_command(["git", "push", remote, f"HEAD:{branch}"], check=False)
        if result.returncode == 0:
            log("Runtime changes pushed.")
            return

        log(f"Push failed on attempt {attempt}; rebasing before retry.")
        run_git(["pull", "--rebase", remote, branch])

    raise ServiceRunnerError("git push failed after retry")


def build_service_args(
    *,
    python_exe: str,
    no_send: bool,
    receiver: str | None,
) -> list[str]:
    args = [python_exe, str(PROJECT_ROOT / "service_main.py")]
    if no_send:
        args.append("--no-send")
    if receiver:
        args.extend(["--receiver", receiver])
    return args


def service_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    return env


def _run_synced_python_task(
    *,
    command: Sequence[str | os.PathLike[str]],
    task_name: str,
    runtime_commit_message: str,
    skip_git: bool,
    primary_remote: str,
    fallback_remote: str | None,
    env: dict[str, str],
    scheduled: bool = False,
) -> tuple[int, bool]:
    """统一处理小电脑任务的同步、执行、提交与推送。

    `service_main.py` 和独立缓存维护脚本都可能修改运行缓存，因此必须共用
    同一条 Git 流程，避免 GUI 新功能只更新本地而造成后续三方冲突。
    """
    log(f"Repository root: {PROJECT_ROOT}")
    commits_created = False
    pending_cache_commits = False

    if not skip_git:
        remotes = remote_candidates(primary_remote, fallback_remote)
        run_git(["--version"])
        branch = current_branch()
        log(f"Current branch: {branch}")
        for remote in remotes:
            log(f"Remote {remote}: {remote_url(remote)}")

        if scheduled:
            if branch != "main":
                raise ServiceRunnerError("定时任务只能在 main 分支运行。")
            # 定时任务不代提交已有变更，尤其不能提前消费或推送指令文件。
            _, dirty = git_output(["status", "--porcelain"])
            if dirty:
                raise ServiceRunnerError("工作区有未提交变更，定时任务不自动提交。请检查 git status。")
        else:
            commits_created = save_repo_changes(LOCAL_CHANGE_COMMIT_MESSAGE) or commits_created
        active_remote = pull_with_fallback(branch, remotes)
        if scheduled:
            pending_cache_commits = assert_outgoing_commits_are_cache_only(active_remote, branch)
    else:
        branch = ""
        active_remote = ""
        log("Git synchronization is skipped for this run.")

    log(f"Running {task_name}.")
    task_result = run_command(command, check=False, env=env)
    task_exit_code = int(task_result.returncode)
    log(f"{task_name} exited with code {task_exit_code}")

    # 即使部分基金刷新失败，也把本轮成功写入的缓存同步回 Gitee。
    if not skip_git:
        commits_created = save_repo_changes(runtime_commit_message, cache_only=scheduled) or commits_created
        if commits_created or pending_cache_commits:
            run_git(["pull", "--rebase", active_remote, branch])
            push_with_retry(branch, active_remote, cache_only=scheduled)
        else:
            log("No local commits were created; push skipped.")

    return task_exit_code, commits_created


def run_service_once(
    *,
    python_exe: str = DEFAULT_SERVICE_PYTHON,
    no_send: bool = False,
    receiver: str | None = None,
    holding_change_fund_code: str | None = None,
    skip_git: bool = False,
    primary_remote: str = DEFAULT_PRIMARY_REMOTE,
    fallback_remote: str | None = DEFAULT_FALLBACK_REMOTE,
    scheduled: bool = False,
) -> ServiceRunResult:
    python_path = Path(python_exe)
    if not python_path.exists() or not python_path.is_file():
        raise ServiceRunnerError(f"Python executable not found: {python_exe}")

    service_args = build_service_args(
        python_exe=str(python_path),
        no_send=no_send,
        receiver=receiver,
    )
    env = service_env()
    if holding_change_fund_code:
        env["AHNS_HOLDING_CHANGE_FUND_CODE"] = str(holding_change_fund_code).strip()
        log(f"Manual holding change fund code: {env['AHNS_HOLDING_CHANGE_FUND_CODE']}")
    service_exit_code, commits_created = _run_synced_python_task(
        command=service_args,
        task_name="service_main.py",
        runtime_commit_message=RUNTIME_CHANGE_COMMIT_MESSAGE,
        skip_git=skip_git,
        primary_remote=primary_remote,
        fallback_remote=fallback_remote,
        env=env,
        scheduled=scheduled,
    )

    return ServiceRunResult(
        service_exit_code=int(service_exit_code),
        git_commits_created=commits_created,
    )


def run_fund_limit_cache_refresh_once(
    *,
    python_exe: str = DEFAULT_SERVICE_PYTHON,
    skip_git: bool = False,
    primary_remote: str = DEFAULT_PRIMARY_REMOTE,
    fallback_remote: str | None = DEFAULT_FALLBACK_REMOTE,
) -> FundCacheRefreshResult:
    """强制刷新全基金池限购与前十大持仓缓存，并同步运行结果。"""
    python_path = Path(python_exe)
    if not python_path.exists() or not python_path.is_file():
        raise ServiceRunnerError(f"Python executable not found: {python_exe}")

    refresh_args = [str(python_path), str(PROJECT_ROOT / "refresh_fund_limit_cache.py")]
    refresh_exit_code, commits_created = _run_synced_python_task(
        command=refresh_args,
        task_name="refresh_fund_limit_cache.py",
        runtime_commit_message=FUND_CACHE_REFRESH_COMMIT_MESSAGE,
        skip_git=skip_git,
        primary_remote=primary_remote,
        fallback_remote=fallback_remote,
        env=service_env(),
    )
    return FundCacheRefreshResult(
        refresh_exit_code=int(refresh_exit_code),
        git_commits_created=commits_created,
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="同步仓库并运行 AHNS 小电脑服务流程")
    parser.add_argument(
        "--python-exe",
        default=DEFAULT_SERVICE_PYTHON,
        help=f"运行服务或缓存刷新脚本的 Python 解释器，默认 {DEFAULT_SERVICE_PYTHON}",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--refresh-fund-limit-cache",
        action="store_true",
        help="强制刷新全基金池限购和前十大持仓缓存，不运行 service_main.py、不发邮件",
    )
    mode.add_argument(
        "--scheduled",
        action="store_true",
        help="本机定时运行：固定同步 gitee/main，最多等待其他任务 15 分钟",
    )
    parser.add_argument(
        "--no-send",
        action="store_true",
        help="透传给 service_main.py：只运行流程，不发送邮件",
    )
    parser.add_argument(
        "--receiver",
        default=None,
        help="透传给 service_main.py：临时指定收件邮箱",
    )
    parser.add_argument(
        "--holding-change-fund-code",
        default=None,
        help="本轮强制生成指定基金的持仓变化图；留空则自动检测",
    )
    parser.add_argument(
        "--skip-git",
        action="store_true",
        help="跳过 pull/commit/push，仅运行当前指定任务，便于本地调试",
    )
    parser.add_argument(
        "--primary-remote",
        default=DEFAULT_PRIMARY_REMOTE,
        help=f"优先同步的 Git remote，默认 {DEFAULT_PRIMARY_REMOTE}",
    )
    parser.add_argument(
        "--fallback-remote",
        default=DEFAULT_FALLBACK_REMOTE,
        help="主 remote 不可用时兜底同步的 Git remote，例如 origin",
    )
    args = parser.parse_args(argv)
    if args.scheduled and args.skip_git:
        parser.error("--scheduled 不支持 --skip-git")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        wait_seconds = SCHEDULED_LOCK_WAIT_SECONDS if args.scheduled else 0
        with service_workspace_lock(wait_seconds) as acquired:
            if not acquired:
                log("其他 AHNS 任务仍在运行，本轮跳过。")
                return SERVICE_BUSY_EXIT_CODE
            if args.refresh_fund_limit_cache:
                result = run_fund_limit_cache_refresh_once(
                    python_exe=args.python_exe,
                    skip_git=bool(args.skip_git),
                    primary_remote=args.primary_remote,
                    fallback_remote=args.fallback_remote,
                )
                return int(result.refresh_exit_code)

            result = run_service_once(
                python_exe=args.python_exe,
                no_send=bool(args.no_send),
                receiver=args.receiver,
                holding_change_fund_code=args.holding_change_fund_code,
                skip_git=bool(args.skip_git),
                primary_remote="gitee" if args.scheduled else args.primary_remote,
                fallback_remote=None if args.scheduled else args.fallback_remote,
                scheduled=args.scheduled,
            )
    except Exception as exc:
        log(f"[ERROR] {exc}")
        return 1
    return int(result.service_exit_code)


if __name__ == "__main__":
    from tools.windows_service_job import service_entrypoint

    raise SystemExit(service_entrypoint(main, sys.argv[1:]))
