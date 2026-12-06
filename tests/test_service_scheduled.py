import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import service_command_watcher as watcher
import service_runner as runner


class ScheduledServiceTests(unittest.TestCase):
    outgoing_paths = ("log", "--format=", "--name-only", "-z", "-m", "--no-renames", "refs/remotes/gitee/main..HEAD", "--")

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix="ahns-scheduled-test-"))
        self.addCleanup(self.directory.rmdir)
        self.lock_path = self.temp_path("service.lock")
        lock_patch = patch.object(runner, "SERVICE_LOCK_PATH", self.lock_path, create=True)
        lock_patch.start()
        self.addCleanup(lock_patch.stop)

    def temp_path(self, name):
        path = self.directory / name
        self.addCleanup(path.unlink, missing_ok=True)
        return path

    def test_scheduled_waits_until_other_process_releases_lock(self):
        code = (
            "import sys, service_runner as r; from pathlib import Path\n"
            "r.SERVICE_LOCK_PATH = Path(sys.argv[1])\n"
            "with r.service_workspace_lock() as held:\n"
            "    print(held, flush=True)\n"
            "    sys.stdin.readline()\n"
        )
        with subprocess.Popen(
            [sys.executable, "-B", "-c", code, str(self.lock_path)],
            cwd=runner.PROJECT_ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        ) as holder, ThreadPoolExecutor(max_workers=1) as pool:
            self.assertEqual("True", holder.stdout.readline().strip())
            waiting = threading.Event()
            with (
                patch.object(runner, "log", side_effect=lambda text: waiting.set() if "等待" in text else None),
                patch.object(runner, "SCHEDULED_LOCK_WAIT_SECONDS", 5),
                patch.object(runner, "run_service_once", return_value=runner.ServiceRunResult(0, False)) as run,
            ):
                result = pool.submit(runner.main, ["--scheduled"])
                try:
                    self.assertTrue(waiting.wait(3), "定时任务应等待现有进程释放锁")
                    run.assert_not_called()
                finally:
                    holder.stdin.close()
                self.assertEqual(0, result.result(timeout=7))
                run.assert_called_once()

    def test_scheduled_times_out_without_running(self):
        elapsed = 0.0

        def sleep(seconds):
            nonlocal elapsed
            elapsed += seconds

        clock = SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep)
        output = io.StringIO()
        with (
            runner.service_workspace_lock() as acquired,
            patch.object(runner, "time", clock),
            patch.object(runner, "run_service_once") as run,
            redirect_stdout(output),
        ):
            self.assertTrue(acquired)
            self.assertEqual(75, runner.main(["--scheduled"]))
        self.assertEqual(900, elapsed)
        self.assertIn("跳过", output.getvalue())
        run.assert_not_called()

    def test_busy_watcher_leaves_pending_command_for_next_poll(self):
        command_file = self.temp_path("service_command.json")
        pending = '{"run_flag": 1, "status": "pending"}\n'
        command_file.write_text(pending, encoding="utf-8")
        poll = dict(command_file=command_file, branch="main", remotes=["gitee"], python_exe=sys.executable)

        with (
            patch.object(watcher, "pull_latest", return_value="gitee") as pull,
            patch.object(runner, "run_service_once", return_value=runner.ServiceRunResult(0, False)) as run,
            patch.object(watcher, "commit_and_push_command_status"),
        ):
            with runner.service_workspace_lock() as acquired:
                self.assertTrue(acquired)
                self.assertIsNone(watcher.check_once(**poll))
                self.assertEqual(pending, command_file.read_text(encoding="utf-8"))
                pull.assert_not_called()
                run.assert_not_called()
            self.assertEqual(0, watcher.check_once(**poll))
        self.assertEqual(0, json.loads(command_file.read_text(encoding="utf-8"))["run_flag"])

    def test_gui_runner_and_cache_refresh_refuse_to_run_concurrently(self):
        with (
            runner.service_workspace_lock() as acquired,
            patch.object(runner, "run_service_once") as run,
            patch.object(runner, "run_fund_limit_cache_refresh_once") as refresh,
        ):
            self.assertTrue(acquired)
            self.assertEqual(75, runner.main([]))
            self.assertEqual(75, runner.main(["--refresh-fund-limit-cache"]))
        run.assert_not_called()
        refresh.assert_not_called()

    def test_scheduled_runs_with_gitee_and_only_stages_runtime_data(self):
        commands = []

        def git_output(args, **kwargs):
            replies = {
                ("remote", "get-url", "gitee"): "https://gitee.com/example/AHNS.git",
                ("branch", "--show-current"): "main",
                ("status", "--porcelain"): "",
                self.outgoing_paths: "cache/fund.json\0" if stage in commands else "",
                ("diff", "--cached", "--name-only"): "cache/fund.json" if stage in commands else "",
                ("config", "--get", "user.name"): "AHNS test",
                ("config", "--get", "user.email"): "ahns@example.invalid",
            }
            return 0, replies[tuple(args)]

        def run_command(args, **kwargs):
            commands.append(list(args))
            return subprocess.CompletedProcess(args, 0)

        stage = ["git", "add", "-A", "--", "cache/"]
        with (
            patch.object(runner, "git_output", side_effect=git_output),
            patch.object(runner, "run_command", side_effect=run_command),
        ):
            result = runner.main([
                "--scheduled", "--python-exe", sys.executable,
                "--primary-remote", "origin", "--fallback-remote", "origin",
            ])
        self.assertEqual(0, result)
        pull = ["git", "pull", "--rebase", "gitee", "main"]
        service = [sys.executable, str(runner.PROJECT_ROOT / "service_main.py")]
        push = ["git", "push", "gitee", "HEAD:main"]
        self.assertEqual([
            ["git", "--version"], pull, service, stage,
            ["git", "commit", "-m", runner.RUNTIME_CHANGE_COMMIT_MESSAGE], pull, push,
        ], commands)

    def test_does_not_run_or_push_if_clean_main_has_unpushed_command_commit(self):
        replies = {
            ("remote", "get-url", "gitee"): "https://gitee.com/example/AHNS.git",
            ("branch", "--show-current"): "main",
            ("status", "--porcelain"): "",
            self.outgoing_paths: "cache/fund.json\0service_command.json\0",
        }
        with (
            patch.object(runner, "git_output", side_effect=lambda args, **kwargs: (0, replies[tuple(args)])),
            patch.object(runner, "run_command", return_value=subprocess.CompletedProcess([], 0)) as command,
        ):
            self.assertEqual(1, runner.main(["--scheduled", "--python-exe", sys.executable]))
        self.assertEqual([
            ["git", "--version"], ["git", "pull", "--rebase", "gitee", "main"],
        ], [call.args[0] for call in command.call_args_list])

    def test_dirty_command_file_prevents_scheduled_git_writes(self):
        def git_output(args, **kwargs):
            replies = {
                ("remote", "get-url", "gitee"): "https://gitee.com/example/AHNS.git",
                ("branch", "--show-current"): "main",
                ("status", "--porcelain"): " M service_command.json",
            }
            return 0, replies[tuple(args)]

        with (
            patch.object(runner, "git_output", side_effect=git_output),
            patch.object(runner, "run_command", return_value=subprocess.CompletedProcess([], 0)) as command,
        ):
            self.assertEqual(1, runner.main(["--scheduled", "--python-exe", sys.executable]))
        command.assert_called_once_with(["git", "--version"])

    def test_schedule_leaves_externally_staged_command_untouched(self):
        with (
            patch.object(runner, "staged_files", return_value=["service_command.json"]),
            patch.object(runner, "run_git") as git,
        ):
            with self.assertRaises(runner.ServiceRunnerError):
                runner.save_repo_changes(runner.RUNTIME_CHANGE_COMMIT_MESSAGE, cache_only=True)
        git.assert_called_once_with(["add", "-A", "--", "cache/"])

    def test_launcher_records_utf8_and_propagates_exit_code(self):
        from start_service_scheduled import run_logged

        log_path = self.temp_path("service_scheduled.log")
        code = "import sys; print('模拟运行输出'); print('模拟错误输出', file=sys.stderr); sys.exit(7)"
        self.assertEqual(7, run_logged([sys.executable, "-c", code], log_path))
        log = log_path.read_text(encoding="utf-8")
        for expected in ("启动", "模拟运行输出", "模拟错误输出", "退出码=7"):
            self.assertIn(expected, log)

    def test_launcher_rotates_large_log_and_records_skip(self):
        import start_service_scheduled as launcher

        log_path = self.temp_path("service_scheduled.log")
        previous = self.temp_path("service_scheduled.previous.log")
        log_path.write_text("较早一轮", encoding="utf-8")
        with patch.object(launcher, "MAX_LOG_BYTES", 1):
            self.assertEqual(75, launcher.run_logged([sys.executable, "-c", "import sys; sys.exit(75)"], log_path))
        self.assertEqual("较早一轮", previous.read_text(encoding="utf-8"))
        self.assertIn("跳过", log_path.read_text(encoding="utf-8"))

    def test_launcher_appends_when_active_log_reader_blocks_rotation(self):
        import start_service_scheduled as launcher

        log_path = self.temp_path("service_scheduled.log")
        log_path.write_text("较早一轮\n", encoding="utf-8")
        with (
            patch.object(launcher, "MAX_LOG_BYTES", 1),
            patch.object(Path, "replace", side_effect=PermissionError("log is open")),
        ):
            self.assertEqual(0, launcher.run_logged([sys.executable, "-c", "print('new run')"], log_path))
        log = log_path.read_text(encoding="utf-8")
        for expected in ("较早一轮", "轮换", "new run", "退出码=0"):
            self.assertIn(expected, log)

    @unittest.skipUnless(os.name == "nt", "Windows Job Object")
    def test_stopping_lock_owner_also_stops_its_child(self):
        import _winapi

        code = (
            "import subprocess, sys, time\n"
            "from tools.windows_service_job import keep_children_with_parent\n"
            "keep_children_with_parent()\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
            "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "print(child.pid, flush=True)\n"
            "time.sleep(60)\n"
        )
        with subprocess.Popen(
            [sys.executable, "-B", "-c", code], cwd=runner.PROJECT_ROOT,
            stdout=subprocess.PIPE, text=True,
        ) as parent:
            pid = parent.stdout.readline().strip()
            self.assertTrue(pid.isdecimal(), "模拟父进程应成功启动子进程")
            handle = _winapi.OpenProcess(0x00100001, False, int(pid))  # SYNCHRONIZE | PROCESS_TERMINATE
            try:
                parent.terminate()
                self.assertEqual(_winapi.WAIT_OBJECT_0, _winapi.WaitForSingleObject(handle, 5000))
            finally:
                if _winapi.WaitForSingleObject(handle, 0) != _winapi.WAIT_OBJECT_0:
                    _winapi.TerminateProcess(handle, 1)
                _winapi.CloseHandle(handle)


if __name__ == "__main__":
    unittest.main()
