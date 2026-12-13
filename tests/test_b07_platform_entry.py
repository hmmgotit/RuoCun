"""59/62 ordinary entry boundaries; synthetic commands and wake processes only."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import ruocun


def _environment(tmp_path):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT")
           if key in os.environ}
    env.update(HOME=str(home), USERPROFILE=str(home), APPDATA=str(home), LOCALAPPDATA=str(home),
               ProgramData=str(home / "program-data"), TEMP=str(tmp_path), TMP=str(tmp_path), RUOCUN_LANG="zh")
    return env


@pytest.mark.skipif(sys.platform != "win32", reason="approved Windows unsupported boundary")
def test_schedule_cli_without_account_explicitly_rejects_windows(tmp_path):
    package = Path(ruocun.__file__).resolve().parent.parent
    loader = f"import runpy,sys;sys.path.insert(0,{str(package)!r});runpy.run_module('ruocun',run_name='__main__')"
    result = subprocess.run([sys.executable, "-I", "-X", "utf8", "-c", loader, "Schedule", "list"],
                            cwd=tmp_path, env=_environment(tmp_path), stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, encoding="utf-8", timeout=10)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Windows" in result.stdout and "不支持" in result.stdout
    assert not (tmp_path / "home" / ".ruocun" / "config.json").exists()


def test_ordinary_registry_exports_four_schedule_tools():
    from ruocun.agent.runtime import _registry

    registry = _registry(web=False)
    assert [registry.get(name).name for name in ("Schedule", "CronCreate", "CronDelete", "CronList")] == [
        "Schedule", "CronCreate", "CronDelete", "CronList"]


def _exercise_turn_locks(tmp_path, patch, sandbox_option):
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from ruocun.agent import runtime
    from ruocun.agent.input_broker import InputBroker
    from ruocun.agent.loop import TurnResult
    from ruocun.tui import wakelock

    home, workspace = tmp_path / "home", tmp_path / "workspace"
    workspace.mkdir()
    for variable, value in _environment(tmp_path).items():
        patch.setenv(variable, value)
    patch.setenv("RUOCUN_THEME", "dark")
    sandbox_enabled = bool(sandbox_option)
    sandbox_status = "开启" if sandbox_enabled else "关闭"
    legacy_value = "0" if sandbox_option else "1"
    if sandbox_option:
        patch.setenv("RUOCUN_SANDBOX", legacy_value)
    else:
        patch.delenv("RUOCUN_SANDBOX", raising=False)
        (workspace / ".env").write_text(f"RUOCUN_SANDBOX={legacy_value}\n", encoding="utf-8")
    config = home / "config.json"
    config.write_text(json.dumps({"version": 2, "activeProfile": "synthetic", "profiles": {"synthetic": {
        "provider": "deepseek", "model": "synthetic-power-model", "key": "synthetic-power-key",
        "baseUrl": "http://127.0.0.1:1/v1"}}}), encoding="utf-8")
    locks, entered = [], []
    patch.setattr(runtime, "checkSandbox", lambda: ("synthetic-isolation-check", 1))

    class Lock:
        status = "requested"
        reason = "synthetic wake lock"

        def __init__(self):
            self.releases = 0

        def __call__(self):
            self.releases += 1
            self.status = "released"

    def acquire(**_):
        lock = Lock()
        locks.append(lock)
        return lock

    async def run_turn(session, _options, _registry, ctx, **_):
        index = len(entered)
        entered.append((ctx.sandboxEnabled, ctx.notificationEnv.get("RUOCUN_SANDBOX"),
                        f"受管 Shell 系统沙箱：{'开启' if ctx.sandboxEnabled else '关闭'}。" in session.messages[0]["content"]))
        assert len(locks) == index + 1 and locks[index].releases == 0
        assert all(lock.releases == 1 for lock in locks[:index])
        if index == 1:
            while not ctx.signal.is_set():
                await asyncio.sleep(.01)
            return TurnResult("cancelled")
        if index == 2:
            raise RuntimeError("synthetic turn exception")
        return TurnResult("complete")

    patch.setattr(wakelock, "acquireWakeLock", acquire)
    patch.setattr(runtime, "run_turn", run_turn)
    argv = ["--config", str(config), "--cwd", str(workspace), "--no-memory", "--no-skills", "--no-mcp", "--no-hooks"]
    if sandbox_option:
        argv.append(sandbox_option)
    args = runtime._parse_cli(argv)
    literal = runtime._parse_cli([*argv, "--", "--sandbox"])
    assert args.sandbox is literal.sandbox is sandbox_enabled
    assert args.prompt == []
    assert literal.prompt == ["--sandbox"]

    class Output(DummyOutput):
        def __init__(self):
            self.parts = []

        def write(self, text):
            self.parts.append(text)

    async def scenario():
        output, owners = Output(), []
        with create_pipe_input() as pipe:
            def factory(pause):
                broker = InputBroker(on_pause=pause, input=pipe, output=output)
                owners.append(broker)
                return broker

            task = asyncio.create_task(runtime._run(args, broker_factory=factory))

            async def until(condition):
                async with asyncio.timeout(12):
                    while not condition():
                        if task.done():
                            raise AssertionError(f"entry exited early: {task.result()}")
                        await asyncio.sleep(.01)

            try:
                await until(lambda: "RuoCun ·" in "".join(output.parts))
                pipe.send_text("/doctor\r")
                await until(lambda: f"受管 Shell 系统沙箱：{sandbox_status}" in "".join(output.parts))
                pipe.send_text("/sandbox check\r")
                await until(lambda: "synthetic-isolation-check" in "".join(output.parts))
                assert not locks  # Idle REPL must not acquire a session-long lock.
                for index in range(3):
                    if index == 1:
                        offset = len(output.parts)
                        pipe.send_text("/sandbox off\r" if sandbox_enabled else "/sandbox on\r")
                        switched = "关闭" if sandbox_enabled else "开启"
                        await until(lambda: f"受管 Shell 系统沙箱：{switched}" in "".join(output.parts[offset:]))
                    pipe.send_text(f"synthetic-turn-{index}\r")
                    await until(lambda: len(entered) == index + 1)
                    assert entered[index] == (sandbox_enabled if index == 0 else not sandbox_enabled, legacy_value, True)
                    if index == 1:
                        if sandbox_option:
                            await owners[0]._pause()
                        else:
                            await owners[0]._on_pause()
                    await until(lambda: locks[index].releases == 1 and owners[0]._state != "running")
                    assert len(locks) == index + 1
                    if index in (0, 1):
                        assert not list(home.rglob("task-permissions.json"))
                await until(lambda: "会话已暂停" in "".join(output.parts))
            finally:
                pipe.send_text("/exit\r")
                assert await asyncio.wait_for(task, 12) == 0
            assert [lock.releases for lock in locks] == [1, 1, 1]
            print(json.dumps({"outcomes": ["complete", "cancelled", "exception"],
                              "acquired": len(locks), "released": [lock.releases for lock in locks]}))

    asyncio.run(scenario())


@pytest.mark.parametrize("sandbox_option", ("", "--sandbox"), ids=("sandbox-default", "sandbox-opt-in"))
def test_turn_wake_lock_released_after_complete_cancel_and_exception(tmp_path, sandbox_option):
    package = Path(ruocun.__file__).resolve().parent.parent
    loader = """
import runpy,sys
from pathlib import Path
from pytest import MonkeyPatch
sys.path.insert(0,sys.argv[1])
exercise=runpy.run_path(sys.argv[2])["_exercise_turn_locks"]
with MonkeyPatch.context() as patch:
    exercise(Path(sys.argv[3]),patch,sys.argv[4])
"""
    result = subprocess.run([sys.executable, "-I", "-X", "utf8", "-c", loader, str(package),
                             str(Path(__file__).resolve()), str(tmp_path), sandbox_option], cwd=tmp_path,
                            env=_environment(tmp_path), stdin=subprocess.DEVNULL, capture_output=True,
                            text=True, encoding="utf-8", timeout=45)
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"acquired": 3, "released": [1, 1, 1]' in result.stdout


def _exercise_stdout_reply_boundary(workspace, first_ending):
    from ruocun.agent import runtime
    from ruocun.client.resilient import ResilientResult

    (workspace / "fixture.txt").write_text("read-boundary-evidence", encoding="utf-8")
    config = Path.home() / "config.json"
    config.write_text(json.dumps({"version": 2, "activeProfile": "fixture", "profiles": {"fixture": {
        "provider": "openai", "model": "synthetic-line-model", "key": "synthetic-line-key",
        "baseUrl": "http://127.0.0.1:1/v1"}}}), encoding="utf-8")
    request_count = 0
    receipts = []

    def stream(opts, *, env, context):
        nonlocal request_count
        request_count += 1
        if request_count == 1:
            chunks = ("first-", "reply" + first_ending)
            calls = [
                {"id": "plan-fixture", "type": "function", "function": {
                    "name": "TodoWrite", "arguments": json.dumps({"todos": [
                        {"content": "Read the fixture", "status": "in_progress"}]})}},
                {"id": "read-fixture", "type": "function", "function": {
                    "name": "Read", "arguments": json.dumps({"path": "fixture.txt"})}},
            ]
        else:
            receipts.extend(message["content"] for message in opts["messages"]
                            if message.get("role") == "tool" and message.get("tool_call_id") == "read-fixture")
            chunks = ("second-", "reply")
            calls = []
        for chunk in chunks:
            context.on_delta({"kind": "content", "text": chunk})
        message = {"role": "assistant", "content": "".join(chunks)}
        if calls:
            message["tool_calls"] = calls
        return ResilientResult(status="complete", deltas=[], message=message, usage=None,
                               finish_reason="tool_calls" if calls else "stop", attempts=[], request_body={})

    runtime.streamChatResilient = stream
    args = runtime._parse_cli(["--config", str(config), "--cwd", str(workspace), "--no-hooks", "--no-mcp",
                               "--no-skills", "--no-web", "--no-memory", "检查合成文件"])
    assert asyncio.run(runtime._run(args)) == 0
    assert request_count == 2
    assert len(receipts) == 1 and "1\tread-boundary-evidence" in receipts[0], receipts


@pytest.mark.skipif(sys.platform != "win32", reason="product CLI requires the controlled Windows SQLite runtime")
@pytest.mark.parametrize("first_ending", ("", "\n"), ids=("without-newline", "already-terminated"))
def test_pipe_separates_streamed_replies_across_read(tmp_path, first_ending):
    package = Path(ruocun.__file__).resolve().parent.parent
    loader = ('import runpy, sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); '
              'runpy.run_path(sys.argv[2])["_exercise_stdout_reply_boundary"](Path.cwd(), sys.argv[3])')
    result = subprocess.run([sys.executable, "-I", "-X", "utf8", "-c", loader, str(package), str(Path(__file__).resolve()),
                             first_ending], cwd=tmp_path, env=_environment(tmp_path), stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, encoding="utf-8", timeout=40)
    assert result.returncode == 0, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    assert lines.count("first-reply") == lines.count("second-reply") == 1, result.stdout
    assert lines.index("second-reply") == lines.index("first-reply") + 1, result.stdout
