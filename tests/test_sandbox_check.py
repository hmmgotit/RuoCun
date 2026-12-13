"""沙箱自检仅执行固定的隔离命令，绝不猜测或重放用户工作。"""

import os
from pathlib import Path

import pytest

from ruocun.platform import process_tree, sandbox, sandbox_policy


def test_incomplete_private_scan_never_becomes_permission(tmp_path, monkeypatch):
    (tmp_path / "service").mkdir()
    (tmp_path / "service/.env").touch()
    original = os.scandir

    def scan(path):
        if Path(path).name == "service":
            raise PermissionError("synthetic")
        return original(path)

    monkeypatch.setattr(os, "scandir", scan)
    with pytest.raises(OSError):
        sandbox_policy.privateWorkspaceInputs(tmp_path)


def test_check_only_runs_a_fixed_isolated_command(monkeypatch):
    pending = []
    monkeypatch.setenv("COMSPEC", "untrusted")
    monkeypatch.setenv("EXAMPLE_KEY", "synthetic")

    def wrap(plan):
        assert plan.command == "echo ruocun_sandbox_ok"
        assert plan.timeoutMs and not list(Path(plan.cwd).iterdir())
        assert "EXAMPLE_KEY" not in dict(plan.environment)
        pending.append(plan)
        return plan

    def run(plan, signal):
        assert pending.pop() is plan
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(sandbox, "sandboxExecutionPlan", wrap)
    monkeypatch.setattr(process_tree, "run_foreground_plan", run)
    for stdout, code, aborted, expected in [
        ("ruocun_sandbox_ok\r\n", 0, False, 0), ("", 0, False, 1),
        ("ruocun_sandbox_ok\n", 1, False, 1), ("ruocun_sandbox_ok\n", 0, True, 1),
    ]:
        result = process_tree.ForegroundResult(stdout, "synthetic", code, aborted, 1)
        message, status = sandbox.checkSandbox()
        assert "synthetic" not in message and status == expected and not pending

    result = process_tree.ShellLaunchUnconfirmed("synthetic")

    message, status = sandbox.checkSandbox()
    assert "未确认" in message and "synthetic" not in message and status == 1 and not pending


def test_check_with_extra_arguments_never_enters_chat(monkeypatch):
    from ruocun.cli import main

    monkeypatch.setattr(sandbox, "checkSandbox", lambda: ("synthetic", 0))
    assert main(["--sandbox-check"]) == 0
    assert main(["--sandbox-check", "ignored"]) == 2
    assert main(["--cwd", ".", "--sandbox-check"]) == 2
