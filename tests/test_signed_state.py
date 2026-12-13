"""读取签名运行状态时，Windows 可能仍持有刚替换完成的文件。"""

import errno
import sys
from pathlib import Path
from typing import Any

import pytest


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 私有目录与共享冲突")
def test_signed_state_open_rechecks_only_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ruocun.platform.windows.durable_file import (
        ensure_private_dir,
        verify_private_file,
    )
    from ruocun.tools import shell_runner as runner

    directory = tmp_path / "run"
    ensure_private_dir(directory)
    state = directory / "runner-state.json"
    key = b"synthetic"
    runner.write_signed(state, {"phase": "ready"}, key)
    original = Path.open
    calls: list[str] = []
    persistent = False

    def verify(path: Path) -> str:
        calls.append("verify")
        return verify_private_file(path)

    def locked(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path == state:
            calls.append("open")
            if persistent or calls.count("open") == 1:
                raise PermissionError(errno.EACCES, "sharing conflict")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(runner, "verify_private_file", verify)
    monkeypatch.setattr(Path, "open", locked)
    assert runner.read_signed(state, key) == {"phase": "ready"}
    assert calls == ["verify", "open", "verify", "open"]
    calls.clear()
    with pytest.raises(ValueError, match="认证失败"):
        runner.read_signed(state, b"wrong")
    assert calls == ["verify", "open", "verify", "open"]
    calls.clear()
    persistent = True
    with pytest.raises(PermissionError):
        runner.read_signed(state, key)
    assert calls == ["verify", "open", "verify", "open"]


@pytest.mark.skipif(sys.platform != "win32", reason="私有运行目录和受管 Shell 回执")
def test_terminal_poll_only_delivers_authenticated_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    from unittest.mock import AsyncMock

    from ruocun.platform.windows.durable_file import ensure_private_dir
    from ruocun.session.contract import RunRecord, RunRef
    from ruocun.tools import managed_shell, shell_runner

    directory = tmp_path / "run"
    ensure_private_dir(directory)
    key = b"synthetic"
    for name in shell_runner.LOGS:
        (directory / name).write_bytes(b"hello")
    owner = {"host": "test", "boot": "boot", "pid": 12, "start": "1"}
    record = RunRecord(RunRef("job", "run"), "shell", "running", False,
                       {"run_dir": str(directory), "runner_identity": owner, "control_epoch": 1})
    manifest = {"session_id": "session", "run_id": "run", "task_id": "job", "launch_id": "one",
                "version": 1, "plan_digest": "0" * 64}
    receipt = dict(manifest, phase="terminal", status="completed", code=0, started=True, closed=True,
                   logs=shell_runner.log_facts(directory), runner_identity=owner)
    path = directory / "terminal.json"
    shell_runner.write_signed(path, receipt, key)
    shell_runner.write_signed(directory / "runner-state.json", receipt, key)
    original = path.read_bytes()
    store = AsyncMock()
    manager = managed_shell.ManagedShellManager(tmp_path, "session", store)
    manager._runs["run"] = managed_shell._Run(record, manifest, key)

    def changed_after_check(*args: Any) -> None:
        shell_runner.validate_terminal(*args)
        path.write_bytes(original + b"\n")

    async def check() -> None:
        with monkeypatch.context() as patch:
            patch.setattr(managed_shell, "validate_terminal", changed_after_check)
            with pytest.raises(ValueError, match="收据"):
                await manager.poll("run")
        store.commit.assert_not_awaited()
        path.write_bytes(original)
        stderr = directory / "stderr.txt"
        await manager._refresh(manager._runs["run"])
        stderr.write_bytes(b"other")
        with pytest.raises(ValueError, match="日志"):
            await manager.poll("run")
        stderr.write_bytes(b"hello")
        view = await manager.poll("run")
        assert view["stdout"] == view["stderr"] == "hello"
        path.write_bytes(original + b"\n")
        with pytest.raises(ValueError, match="收据"):
            await manager.poll("run")

    asyncio.run(check())
