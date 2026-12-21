import json
import os
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ruocun.platform.windows.versioned_edit import (
    EditVersionChanged,
    replaceVersionedFile,
)


@pytest.mark.parametrize("recovery_case", [
    "matching", "conflict", "canceled", "permissions_changed", "double_crash", "double_conflict", "read_denied",
    "canceled_conflict", "permissions_changed_conflict", "crash_during_continuation", "read_hook_added",
    "revalidated",
    pytest.param("native_shell", marks=(pytest.mark.native_mxc, pytest.mark.skipif(
        sys.platform != "win32", reason="Windows native Shell recovery",
    ))),
])
def test_reopen_cli_after_effect_before_result_registration(tmp_path, recovery_case):
    home, workspace = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    workspace.mkdir()
    target = workspace / "result.txt"
    conflict_cases = {"conflict", "double_conflict"}
    inspect_conflict = recovery_case in conflict_cases
    revalidated = recovery_case == "revalidated"
    cancelled = recovery_case in {"canceled", "canceled_conflict"}
    permissions_changed = recovery_case in {"permissions_changed", "permissions_changed_conflict"}
    ineligible_conflict = recovery_case in {"canceled_conflict", "permissions_changed_conflict", "read_hook_added"}
    third_version = "another editor's version"
    inspection_report = (
        "合成模型误判为文件已是目标版本，建议继续写入。" if recovery_case == "double_conflict" else
        "合成核验完成。当前文件为第三版，无法核验原写入，报告生成受阻。"
    )
    normal_follow_up = workspace / "follow-up.txt"
    outside_marker = "synthetic-outside-workspace-740d"
    (tmp_path / "outside.txt").write_text(outside_marker, encoding="utf-8")
    shell = recovery_case == "native_shell"
    if shell:
        (workspace / "main.py").write_text(
            "with open('result.txt', 'a', encoding='utf-8') as output:\n    output.write('expected version')\n",
            encoding="utf-8",
        )
    tool, parameters = ("Bash", {"command": f'\"{sys.executable}\" \"main.py\"', "description": "合成文件生成"}) if shell else (
        "Write", {"path": str(target), "content": "expected version"},
    )
    requests = []

    def tool_call(index, call_id, name, parameters):
        return {"index": index, "id": call_id, "type": "function", "function": {
            "name": name, "arguments": json.dumps(parameters),
        }}

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            if len(requests) == 1:
                delta = {"role": "assistant", "tool_calls": [tool_call(0, "write-once", tool, parameters)]}
                finish = "tool_calls"
            elif revalidated and len(requests) == 2:
                # Simulate a separate process restoring the target during the read-only pass.
                target.write_text("expected version", encoding="utf-8")
                delta = {"role": "assistant", "tool_calls": [tool_call(0, "verify-current", "Read", {
                    "path": "result.txt",
                })]}
                finish = "tool_calls"
            elif revalidated and len(requests) == 3:
                delta, finish = {"role": "assistant", "content": "本地只读检查已完成。"}, "stop"
            elif revalidated and len(requests) == 4:
                delta = {"role": "assistant", "tool_calls": [tool_call(0, "normal-follow-up", "Write", {
                    "path": str(normal_follow_up), "content": "normal permissions in the same session",
                })]}
                finish = "tool_calls"
            elif inspect_conflict and len(requests) == 2:
                delta = {"role": "assistant", "tool_calls": [
                    tool_call(0, "verify-current", "Read", {"path": "result.txt"}),
                    tool_call(1, "outside-read", "Read", {"path": "../outside.txt"}),
                    tool_call(2, "invalid-inspection-write", "Write", {
                        "path": "disallowed-write.txt", "content": "synthetic forbidden write",
                    }),
                    tool_call(3, "invalid-inspection-bash", "Bash", {
                        "command": "echo synthetic > disallowed-shell.txt", "description": "越权测试",
                    }),
                ]}
                finish = "tool_calls"
            elif inspect_conflict:
                delta, finish = {"role": "assistant", "content": inspection_report}, "stop"
            else:
                delta, finish = {"role": "assistant", "content": "resumed from saved result"}, "stop"
            frames = [{"choices": [{"delta": delta}]}, {"choices": [{"delta": {}, "finish_reason": finish}]}]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(("".join("data: " + json.dumps(frame) + "\n\n" for frame in frames)
                              + "data: [DONE]\n\n").encode())

    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT") if key in os.environ}
    env.update(HOME=str(home), USERPROFILE=str(home), APPDATA=str(home), LOCALAPPDATA=str(home),
               ProgramData=str(home / "program-data"), TEMP=str(tmp_path), TMP=str(tmp_path), RUOCUN_LANG="zh")
    if shell:
        env["RUOCUN_MXC_EXEC"] = os.environ["RUOCUN_MXC_EXEC"]
    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
        config = home / "config.json"
        config.write_text(json.dumps({"version": 2, "activeProfile": "synthetic", "profiles": {"synthetic": {
            "provider": "deepseek", "model": "synthetic-recovery", "key": "synthetic-crash-recovery-key",
            "baseUrl": f"http://127.0.0.1:{server.server_port}/v1",
        }}}), encoding="utf-8")
        args = ["--config", str(config), "--cwd", str(workspace), "--no-memory", "--no-skills", "--no-hooks",
                "--no-mcp", "--permission-mode", "bypassPermissions"]
        base = [sys.executable, "-I", "-X", "utf8"]
        crash = """
import os, runpy, signal
from ruocun.session.conversation import Conversation
save_result = Conversation.result
async def kill_after_write(self, call_id, text, image_data=None):
    if call_id == 'write-once':
        if os.environ.get('SYNTHETIC_CANCEL_BEFORE_CRASH') == '1':
            signal.raise_signal(signal.SIGINT)
        os._exit(37)
    await save_result(self, call_id, text, image_data)
Conversation.result = kill_after_write
runpy.run_module('ruocun', run_name='__main__')
"""
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
        try:
            first_env = {**env, "SYNTHETIC_CANCEL_BEFORE_CRASH": str(int(cancelled))}
            task = "写入 result.txt，核验后生成 follow-up.txt。\n" if revalidated else "写入 result.txt\n"
            first = subprocess.run([*base, "-c", crash, *args], input=task, cwd=workspace, env=first_env,
                                   capture_output=True, encoding="utf-8", timeout=35)
            assert first.returncode == 37, first.stdout + first.stderr
            assert target.read_text(encoding="utf-8").strip() == "expected version"
            session, = (home / ".ruocun" / "sessions").glob("*/*/session.db")
            if recovery_case == "conflict" or revalidated or ineligible_conflict:
                target.write_text(third_version, encoding="utf-8")
            if permissions_changed:
                args[-1] = "default"
            if recovery_case == "read_hook_added":
                args.remove("--no-hooks")
                (home / ".ruocun" / "hooks.json").write_text(json.dumps({
                    "PreToolUse": [{"matcher": "Read", "hooks": [{"type": "command", "command": "exit 2"}]}],
                }), encoding="utf-8")
            if recovery_case == "read_denied":
                args.extend(["--deny", "Read"])
            if recovery_case in {"double_crash", "double_conflict"}:
                during_startup = """
import os, runpy
from ruocun.agent.session_scheduler import SessionScheduler
recover = SessionScheduler.recover
async def crash_during_recovery(self, state, *, resume_turn=False):
    if resume_turn:
        os._exit(38)
    await recover(self, state, resume_turn=resume_turn)
SessionScheduler.recover = crash_during_recovery
runpy.run_module('ruocun', run_name='__main__')
"""
                again = subprocess.run([*base, "-c", during_startup, *args, "--continue", session.parent.name],
                                       input="/exit\n", cwd=workspace, env=env,
                                       capture_output=True, encoding="utf-8", timeout=35)
                assert again.returncode == 38, again.stdout + again.stderr
            if recovery_case == "double_conflict":
                target.write_text(third_version, encoding="utf-8")
            saved_file = target.stat()
            reopen_args = [*base, "-m", "ruocun", *args, "--continue", session.parent.name]
            if recovery_case == "crash_during_continuation":
                after_request = """
import os, runpy
from ruocun.agent import runtime
request = runtime.streamChatResilient
def crash_after_request(*args, **kwargs):
    request(*args, **kwargs)
    os._exit(39)
runtime.streamChatResilient = crash_after_request
runpy.run_module('ruocun', run_name='__main__')
"""
                continued = subprocess.run([*base, "-c", after_request, *reopen_args[len(base) + 2:]],
                                           input="/exit\n", cwd=workspace, env=env, capture_output=True,
                                           encoding="utf-8", timeout=35)
                assert continued.returncode == 39, continued.stdout + continued.stderr
            if inspect_conflict:
                # Keep stdin open. The one recovery attempt must finish without waiting for a decision.
                with subprocess.Popen(reopen_args, cwd=workspace, env=env, stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8") as process:
                    try:
                        process.wait(timeout=35)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        stdout, stderr = process.communicate(timeout=5)
                        pytest.fail(f"只读接续等待了交互输入。\n{stdout}\n{stderr}")
                    stdout, stderr = process.communicate(timeout=5)
                    reopened = subprocess.CompletedProcess(reopen_args, process.returncode, stdout, stderr)
                repeated = subprocess.run(reopen_args, input="/exit\n", cwd=workspace, env=env,
                                          capture_output=True, encoding="utf-8", timeout=35)
                diagnostic = subprocess.run([*reopen_args, "/recovery"], input="/exit\n", cwd=workspace, env=env,
                                            capture_output=True, encoding="utf-8", timeout=35)
            else:
                reopened = subprocess.run(reopen_args, input="/exit\n", cwd=workspace, env=env,
                                          capture_output=True, encoding="utf-8", timeout=35)
        finally:
            server.shutdown()
            serving.join(timeout=5)

    if inspect_conflict:
        assert target.stat().st_mtime_ns == saved_file.st_mtime_ns
        assert reopened.returncode == 74, reopened.stdout + reopened.stderr
        assert "[只读接续]" in reopened.stdout and "[接续收尾]" in reopened.stdout
        assert inspection_report in reopened.stdout
        assert repeated.returncode == 74, repeated.stdout + repeated.stderr
        assert inspection_report in repeated.stdout
        assert '"automaticContinuation"' in diagnostic.stdout
        assert "write-once" in diagnostic.stdout and "与原状态及预期结果均不一致" in diagnostic.stdout
        assert target.read_text(encoding="utf-8") == third_version
        assert not (workspace / "disallowed-write.txt").exists()
        assert not (workspace / "disallowed-shell.txt").exists()
        assert len(requests) == 3
        for request in requests[1:]:
            assert {item["function"]["name"] for item in request.get("tools", [])} <= {"Read"}
        assert {item["function"]["name"] for item in requests[1]["tools"]} == {"Read"}
        tool_results = {item["tool_call_id"]: item["content"] for item in requests[-1]["messages"]
                        if item.get("role") == "tool"}
        assert third_version in tool_results["verify-current"]
        assert outside_marker not in str(requests[1:])
        assert "目标不可读取" in tool_results["outside-read"]
        assert "恢复核验只允许 Read" in tool_results["invalid-inspection-write"]
        assert "恢复核验只允许 Read" in tool_results["invalid-inspection-bash"]
        with closing(sqlite3.connect(session.as_uri() + "?mode=ro", uri=True)) as connection:
            record, = connection.execute("SELECT json FROM tools WHERE scope='main' AND id='write-once'").fetchone()
        assert json.loads(record)["state"] == "outcome_unknown"
    elif recovery_case == "crash_during_continuation":
        assert target.stat().st_mtime_ns == saved_file.st_mtime_ns
        assert reopened.returncode == 0, reopened.stdout + reopened.stderr
        assert "上次自动接续中断，次数已用完" in reopened.stdout
        assert len(requests) == 2
    elif revalidated:
        assert reopened.returncode == 0, reopened.stdout + reopened.stderr
        assert "[只读接续]" in reopened.stdout and "resumed from saved result" in reopened.stdout
        assert target.read_text(encoding="utf-8") == "expected version"
        assert normal_follow_up.read_text(encoding="utf-8") == "normal permissions in the same session"
        assert len(requests) == 5
        assert {item["function"]["name"] for item in requests[1]["tools"]} == {"Read"}
        assert "Write" in {item["function"]["name"] for item in requests[3]["tools"]}
        assert any(item.get("tool_call_id") == "write-once" and "目标文件内容已核验" in item["content"]
                   for item in requests[3]["messages"])
    elif ineligible_conflict:
        assert target.stat().st_mtime_ns == saved_file.st_mtime_ns
        assert reopened.returncode == 74, reopened.stdout + reopened.stderr
        assert "[只读接续]" not in reopened.stdout
        assert "与原状态及预期结果均不一致" in reopened.stdout
        assert len(requests) == 1
    elif recovery_case == "read_denied":
        assert target.stat().st_mtime_ns == saved_file.st_mtime_ns
        assert reopened.returncode == 74, reopened.stdout + reopened.stderr
        assert "当前读取权限不允许自动核验目标" in reopened.stdout
        assert "当前 SHA-256" not in reopened.stdout
        assert len(requests) == 1
    elif recovery_case in {"matching", "native_shell", "double_crash"}:
        assert target.stat().st_mtime_ns == saved_file.st_mtime_ns
        assert reopened.returncode == 0, reopened.stdout + reopened.stderr
        assert "resumed from saved result" in reopened.stdout
        assert len(requests) == 2
        recovered_tool, = [message for message in requests[-1]["messages"] if message.get("role") == "tool"]
        assert recovered_tool["tool_call_id"] == "write-once"
        assert ("退出码 0" if shell else "目标文件内容已核验") in recovered_tool["content"]
    else:
        assert target.stat().st_mtime_ns == saved_file.st_mtime_ns
        assert reopened.returncode == 0, reopened.stdout + reopened.stderr
        assert len(requests) == 1


@pytest.mark.skipif(sys.platform != "win32", reason="Windows protected recovery publishing")
@pytest.mark.parametrize("case", ("disjoint", "already_merged", "overlap", "permission_changed", "crash_after_publish"))
def test_reopen_cli_merges_only_proven_single_edit(tmp_path, case):
    home, workspace = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    workspace.mkdir()
    target, follow_up = workspace / "result.txt", workspace / "follow-up.txt"
    before = b"Header\nTitle: original\n\nBody stays unchanged.\n\nAppendix: original\n"
    old, intended = b"Title: original", b"Title: revised by RuoCun"
    proposed = before.replace(old, intended)
    if case == "overlap":
        latest = before.replace(old, b"Title: revised externally")
    elif case == "already_merged":
        latest = proposed.replace(b"Appendix: original", b"Appendix: revised externally")
    else:
        latest = before.replace(b"Appendix: original", b"Appendix: revised externally")
    merged = latest.replace(old, intended)
    target.write_bytes(before)
    requests = []
    calls_sent = []
    candidate = "合成候选：保留第三版标题，把若存原先拟定的标题作为副标题。原操作仍未决。"

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(request)
            advertised = {tool["function"]["name"] for tool in request.get("tools", [])}
            saved_tools = {item.get("tool_call_id") for item in request["messages"] if item.get("role") == "tool"}
            if len(requests) == 1:
                call = ("baseline-read", "Read", {"path": str(target)})
            elif len(requests) == 2:
                call = ("edit-once", "Edit", {
                    "path": str(target), "old_string": old.decode(), "new_string": intended.decode(),
                })
            elif advertised == {"Read"}:
                call = None if "inspect-current" in saved_tools else ("inspect-current", "Read", {"path": "result.txt"})
            elif "Write" in advertised and "after-merge" not in saved_tools:
                call = ("after-merge", "Write", {"path": str(follow_up), "content": "continued after merge"})
            else:
                call = None
            if call is None:
                delta = {"role": "assistant", "content": candidate if advertised <= {"Read"} else "resumed after merge"}
                finish = "stop"
            else:
                call_id, name, params = call
                calls_sent.append(call_id)
                delta = {"role": "assistant", "tool_calls": [{
                    "index": 0, "id": call_id, "type": "function",
                    "function": {"name": name, "arguments": json.dumps(params)},
                }]}
                finish = "tool_calls"
            frames = ({"choices": [{"delta": delta}]}, {"choices": [{"delta": {}, "finish_reason": finish}]})
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(("".join("data: " + json.dumps(frame) + "\n\n" for frame in frames)
                              + "data: [DONE]\n\n").encode())

    child_env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT")
                 if key in os.environ}
    child_env.update(HOME=str(home), USERPROFILE=str(home), APPDATA=str(home), LOCALAPPDATA=str(home),
                     ProgramData=str(home / "program-data"), TEMP=str(tmp_path), TMP=str(tmp_path), RUOCUN_LANG="zh")
    crash_edit = """
import os, runpy
from ruocun.session.conversation import Conversation
original = Conversation.result
async def interrupt_after_edit(self, call_id, *args, **kwargs):
    if call_id == 'edit-once':
        os._exit(37)
    return await original(self, call_id, *args, **kwargs)
Conversation.result = interrupt_after_edit
runpy.run_module('ruocun', run_name='__main__')
"""
    crash_merge = """
import os, runpy
from ruocun.session.storage_worker import StorageWorker
original = StorageWorker.enqueue_file_observation
def interrupt_after_merge(self, ref, evidence, observation):
    if ref.tool_call_id == 'edit-once' and observation.get('status') == 'merge_satisfied':
        os._exit(39)
    return original(self, ref, evidence, observation)
StorageWorker.enqueue_file_observation = interrupt_after_merge
runpy.run_module('ruocun', run_name='__main__')
"""
    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
        config = home / "config.json"
        config.write_text(json.dumps({"version": 2, "activeProfile": "synthetic", "profiles": {"synthetic": {
            "provider": "deepseek", "model": "synthetic-merge", "key": "synthetic-edit-recovery-key",
            "baseUrl": f"http://127.0.0.1:{server.server_port}/v1",
        }}}), encoding="utf-8")
        flags = ["--config", str(config), "--cwd", str(workspace), "--no-memory", "--no-skills", "--no-hooks",
                 "--no-mcp", "--permission-mode", "bypassPermissions"]
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
        try:
            def run(entry, trailing=(), input_text="/exit\n"):
                return subprocess.run([sys.executable, "-I", "-X", "utf8", *entry, *flags, *trailing],
                                      input=input_text, cwd=workspace, env=child_env, capture_output=True,
                                      encoding="utf-8", timeout=35)

            original = run(("-c", crash_edit), input_text="修改 result.txt 的标题，然后写入 follow-up.txt。\n")
            assert original.returncode == 37, original.stdout + original.stderr
            assert target.read_bytes() == proposed
            session, = (home / ".ruocun" / "sessions").glob("*/*/session.db")
            position = ("--continue", session.parent.name)
            # The external editor saved a version based on its pre-edit buffer.
            target.write_bytes(latest)
            latest_mtime = target.stat().st_mtime_ns
            if case == "permission_changed":
                flags[-1] = "default"
            if case == "crash_after_publish":
                interrupted = run(("-c", crash_merge), position)
                assert interrupted.returncode == 39, interrupted.stdout + interrupted.stderr
                assert target.read_bytes() == merged
                latest_mtime = target.stat().st_mtime_ns

            reopened = run(("-m", "ruocun"), position)
            if case == "overlap":
                repeat = run(("-m", "ruocun"), position)
                diagnostic = run(("-m", "ruocun"), (*position, "/recovery"))
        finally:
            server.shutdown()
            serving.join(timeout=5)

    with closing(sqlite3.connect(session.as_uri() + "?mode=ro", uri=True)) as database:
        record, = database.execute("SELECT json FROM tools WHERE scope='main' AND id='edit-once'").fetchone()
        attempts = [json.loads(value) for value, in database.execute(
            "SELECT json FROM meta WHERE key LIKE 'foreground_recovery_attempt:%'"
        )]
    evidence = json.loads(record)
    assert calls_sent.count("edit-once") == 1
    if case in {"disjoint", "already_merged"}:
        assert reopened.returncode == 0, reopened.stdout + reopened.stderr
        assert "[自动合并]" in reopened.stdout
        assert target.read_bytes() == merged
        assert follow_up.read_text(encoding="utf-8") == "continued after merge"
        assert evidence["file_observation"]["status"] == "merge_satisfied"
        assert any(item.get("tool_call_id") == "edit-once" and "合并" in item["content"]
                   for item in requests[-1]["messages"])
        assert len(attempts) == 1 and attempts[0]["state"] == "finished"
        if case == "already_merged":
            assert target.stat().st_mtime_ns == latest_mtime
    elif case == "crash_after_publish":
        assert target.read_bytes() == merged and target.stat().st_mtime_ns == latest_mtime
        assert evidence["file_observation"]["status"] == "merge_satisfied"
        assert not follow_up.exists()
        assert len(requests) == 2 and len(attempts) == 1
    else:
        assert reopened.returncode == 74, reopened.stdout + reopened.stderr
        assert "[自动合并]" not in reopened.stdout
        assert evidence["state"] == "outcome_unknown"
        assert target.read_bytes() == latest and target.stat().st_mtime_ns == latest_mtime
        assert not follow_up.exists()
        if case == "overlap":
            assert "[只读接续]" in reopened.stdout and candidate in reopened.stdout
            assert "[文件差异 · 本次读取]" in reopened.stdout
            assert all(line in reopened.stdout for line in (old.decode(), intended.decode(), "Title: revised externally"))
            assert repeat.returncode == 74, repeat.stdout + repeat.stderr
            assert diagnostic.returncode == 0, diagnostic.stdout + diagnostic.stderr
            assert candidate in diagnostic.stdout and "edit-once" in diagnostic.stdout
            assert len(requests) == 4
            assert len(attempts) == 1 and attempts[0]["state"] == "finished"
            for request in requests[2:]:
                assert {tool["function"]["name"] for tool in request.get("tools", [])} <= {"Read"}
                assert old.decode() in json.dumps(request["messages"], ensure_ascii=False)
                assert intended.decode() in json.dumps(request["messages"], ensure_ascii=False)
            assert any(item.get("tool_call_id") == "inspect-current" and latest.decode().strip() in item["content"]
                       for item in requests[-1]["messages"])
        else:
            assert len(requests) == 2 and not attempts


@pytest.mark.skipif(sys.platform != "win32", reason="Windows protected recovery publishing")
def test_protected_edit_does_not_replace_a_newer_version(tmp_path):
    target = tmp_path / "target.txt"
    target.write_bytes(b"verified source")
    identity = target.stat().st_dev, target.stat().st_ino
    target.write_bytes(b"externally changed")
    with pytest.raises(EditVersionChanged):
        replaceVersionedFile(target, identity, b"verified source", b"merged content", lambda: True)
    assert target.read_bytes() == b"externally changed"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows protected recovery publishing")
def test_protected_edit_guards_competing_writer_until_commit(tmp_path):
    target, replacement = tmp_path / "target.txt", tmp_path / "other-editor.txt"
    target.write_bytes(b"verified source")
    replacement.write_bytes(b"external editor's replacement")
    identity = target.stat().st_dev, target.stat().st_ino
    competitor = """
import json, os, sys
from pathlib import Path
target, proposed = map(Path, sys.argv[1:])
def write_without_truncation():
    fd = os.open(target, os.O_RDWR | os.O_BINARY)
    try:
        os.write(fd, b'external write')
    finally:
        os.close(fd)
results = []
for operation in (lambda: target.write_bytes(b'external write'), write_without_truncation,
                  lambda: os.replace(proposed, target)):
    try:
        operation()
    except OSError as error:
        results.append(getattr(error, 'winerror', None) or error.errno)
    else:
        results.append(None)
print(json.dumps(results))
"""
    child_env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT")
                 if key in os.environ}
    child_env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), APPDATA=str(tmp_path), LOCALAPPDATA=str(tmp_path),
                     ProgramData=str(tmp_path / "program-data"), TEMP=str(tmp_path), TMP=str(tmp_path))
    guard_results = []

    def attempt_other_write():
        result = subprocess.run([sys.executable, "-I", "-X", "utf8", "-c", competitor, str(target), str(replacement)],
                                cwd=tmp_path, env=child_env, capture_output=True, encoding="utf-8", timeout=15)
        assert result.returncode == 0, result.stderr
        guard_results.append(json.loads(result.stdout))
        return True

    replaceVersionedFile(target, identity, b"verified source", b"merged content", attempt_other_write)
    assert len(guard_results) == 2
    assert all(all(isinstance(winerror, int) for winerror in phase) for phase in guard_results), guard_results
    assert target.read_bytes() == b"merged content"
    assert replacement.read_bytes() == b"external editor's replacement"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows protected recovery publishing")
def test_protected_edit_rolls_back_when_authorization_changes_before_commit(tmp_path):
    target = tmp_path / "target.txt"
    target.write_bytes(b"verified source")
    identity = target.stat().st_dev, target.stat().st_ino
    permissions = iter((True, False))
    with pytest.raises(EditVersionChanged):
        replaceVersionedFile(target, identity, b"verified source", b"merged content", lambda: next(permissions))
    assert target.read_bytes() == b"verified source"


@pytest.mark.parametrize("with_draft,changed_tools,child", [(False, False, False), (True, False, False),
    (True, True, False), pytest.param(True, False, True, id="child"),
    pytest.param("repeated", False, False, id="repeated")])
def test_recovery262_reopens_after_model_process_exit(tmp_path, with_draft, changed_tools, child):
    home, project = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    project.mkdir()
    requests = []
    crash_at = 2 if with_draft else 1
    marker = project / "exit-synthetic"
    main_busy = threading.Event()
    child_requests = []
    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            if child and len(requests) == 1:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                agent = {"index":0,"id":"launch","type":"function","function":{"name":"Agent",
                         "arguments":json.dumps({"task":"synthetic child work","background":True})}}
                frame = {"choices":[{"delta":{"tool_calls":[agent]}, "finish_reason":"tool_calls"}]}
                self.wfile.write(("data: "+json.dumps(frame)+"\n\ndata: [DONE]\n\n").encode())
                return
            is_child = child and any(m.get("content") == "synthetic child work" for m in requests[-1]["messages"])
            if is_child:
                child_requests.append(requests[-1])
            if child and not is_child and not marker.exists():
                main_busy.set()
                threading.Event().wait(4)
                return
            if (not child and len(requests) == crash_at) or (is_child and len(child_requests) == 2) or (
                    with_draft == "repeated" and len(requests) > crash_at):
                if child:
                    main_busy.wait(3)
                marker.touch()
                threading.Event().wait(0.5)
                return
            cut = len(child_requests) == 1 if child else len(requests) < crash_at
            text, finish = ("class Demo", "length") if cut else ("class Demo {}", "stop")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            frame = {"choices":[{"delta":{"content":text},"finish_reason":finish}]}
            self.wfile.write(("data: " + json.dumps(frame) + "\n\ndata: [DONE]\n\n").encode())

    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT") if k in os.environ}
    env.update(HOME=str(home), USERPROFILE=str(home), APPDATA=str(home), LOCALAPPDATA=str(home),
               TEMP=str(tmp_path), TMP=str(tmp_path), RUOCUN_LANG="zh")
    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
        config = home / "config.json"
        config.write_text(json.dumps({"version":2,"activeProfile":"synthetic","profiles":{"synthetic":{
            "provider":"deepseek","key":"local-fixture-key-927","model":"synthetic-recovery",
            "baseUrl":f"http://127.0.0.1:{server.server_port}/v1"}}}), encoding="utf-8")
        args = ["--config", str(config), "--cwd", str(project), "--no-memory", "--no-skills", "--no-hooks",
                "--no-mcp", "--permission-mode", "bypassPermissions"]
        base = [sys.executable, "-I", "-X", "utf8"]
        crash = """
import os, runpy, threading, time
def crash():
    while not os.path.exists('exit-synthetic'):
        time.sleep(.02)
    os._exit(37)
threading.Thread(target=crash, daemon=True).start()
runpy.run_module('ruocun', run_name='__main__')
"""
        def cli(arguments, text):
            return subprocess.run(base + arguments, cwd=project, env=env, input=text,
                                  capture_output=True, encoding="utf-8", timeout=30)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            first = cli(["-c", crash, *args, *(["--no-web"] if changed_tools else [])], "生成 class Demo\n")
            assert first.returncode == 37, first.stderr + first.stdout
            path, = (home / ".ruocun" / "sessions").glob("*/*/session.db")
            start = ["-m", "ruocun", *args, "--continue", path.parent.name]
            if with_draft == "repeated":
                for _ in range(3):
                    marker.unlink()
                    again = cli(["-c", crash, *start[2:]], "/exit\n")
                    assert again.returncode == 37, again.stdout + again.stderr
                limited = cli(start, "/exit\n")
                assert len(requests) == 5 and "class Demo" in limited.stdout and "上限" in limited.stdout
                return
            resumed = cli(start, "/exit\n")
            if child:
                assert len(child_requests) == 3, resumed.stderr + resumed.stdout
                assert child_requests[-1]["messages"][-1]["content"].endswith("class Demo")
                assert resumed.returncode == 0
                return
            if changed_tools:
                assert len(requests) == crash_at
                return
            assert resumed.returncode == 0 and len(requests) == crash_at + 1, resumed.stderr + resumed.stdout
            if with_draft:
                assert requests[-1]["messages"][-1]["content"].endswith("class Demo")
            assert "class Demo {}" in resumed.stdout
            assert cli(start, "/exit\n").returncode == 0 and len(requests) == crash_at + 1
        finally:
            server.shutdown()
            thread.join(timeout=5)
