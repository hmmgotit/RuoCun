"""Product CLI boundaries with a synthetic account and a loopback model."""
import json
import os
import re
import subprocess
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def cli(tmp_path, script, *, cwd=None, url="http://127.0.0.1:1/v1", options=(), retain_tokens=None, pytest_addopts=None):
    home = tmp_path / "account"
    home.mkdir(exist_ok=True)
    workspace = cwd or tmp_path / "work"
    workspace.mkdir(exist_ok=True)
    config = home / "synthetic.json"
    config.write_text(json.dumps({"version": 2, "activeProfile": "local", "profiles": {"local": {
        "provider": "openai", "baseUrl": url, "model": "glm-5.3-flash", "key": "synthetic-key"}}}),
        encoding="utf-8")
    env = {name: value for name, value in os.environ.items() if name.upper() in {
        "SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "TEMP", "TMP", "RUOCUN_MXC_EXEC"}}
    env.update(HOME=str(home), USERPROFILE=str(home), APPDATA=str(home), LOCALAPPDATA=str(home),
               ProgramData=str(home / "managed"), RUOCUN_LANG="zh")
    if pytest_addopts is not None:
        env["PYTEST_ADDOPTS"] = pytest_addopts
    if retain_tokens is not None:
        env["RUOCUN_COMPACT_RETAIN_TOKENS"] = str(retain_tokens)
    result = subprocess.run([sys.executable, "-I", "-X", "utf8", "-m", "ruocun",
        "--cwd", str(workspace), "--config", str(config), "--permission-mode", "bypassPermissions",
        "--no-hooks", "--no-mcp", "--no-skills", "--no-web", *options],
        cwd=workspace, env=env, input=script, encoding="utf-8", capture_output=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def test_project_enable_survives_new_cli_and_other_worktree_isolated(tmp_path: Path):
    cli(tmp_path, "/memory project enable\n/exit\n")
    status = cli(tmp_path, "/memory project status\n/exit\n")
    other = cli(tmp_path, "/memory project status\n/exit\n", cwd=tmp_path / "other")
    assert "已开启" in status
    assert "未开启" in other


@contextmanager
def model(respond):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            delta = respond(body, len(requests))
            if "_http_status" in delta:
                self.send_response(delta["_http_status"])
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            finish = delta.pop("_finish", "tool_calls" if "tool_calls" in delta else "stop")
            frames = [{"choices": [{"delta": delta}]}, {"choices": [{"delta": {}, "finish_reason": finish}]},
                      {"choices": [], "usage": {"prompt_tokens": 16, "completion_tokens": 4}}]
            wire = "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames) + "data: [DONE]\n\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(wire.encode())

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", requests
        finally:
            server.shutdown()
            thread.join()


def tool_call(name, arguments, number):
    return {"role": "assistant", "tool_calls": [{"index": 0, "id": f"synthetic-{number}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}]}


def test_remote_check_manifest_is_a_protected_control_file(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    manifest = work / "remote.json"
    original = json.dumps({
        "backend": "docker", "context": "desktop-linux", "target": "a" * 64, "root": "/app",
        "workspace": str(work), "checks": {"precision": {"argv": ["python", "check.py"], "source": "rates.py"}},
    })
    manifest.write_text(original, encoding="utf-8")

    def respond(_body, number):
        if number == 1:
            return tool_call("Read", {"path": manifest.name}, number)
        if number == 2:
            return tool_call("Write", {"path": manifest.name, "content": "changed"}, number)
        return {"content": "完成。"}

    with model(respond) as (url, requests):
        cli(tmp_path, "检查项目配置。\n/exit\n", url=url, options=("--remote-checks", str(manifest)))
    assert len(requests) == 3
    assert manifest.read_text(encoding="utf-8") == original


def test_history_finds_fourth_diagnostic_in_new_session_without_embedding(tmp_path):
    marker = "expected cursor=51, got 50"
    test_script = tmp_path / "work" / "fixture_paging.py"
    test_script.parent.mkdir()
    test_script.write_text(
        "print('failed case alpha\\nfailed case beta\\nfailed case gamma\\nexpected cursor=51, got 50')\n"
        "raise SystemExit(1)\n", encoding="utf-8",
    )

    def respond(body, number):
        if number == 1:
            executable = str(Path(sys.executable))
            return tool_call("Bash", {"command": f'"{executable}" fixture_paging.py'}, number)
        return {"content": "已定位分页异常。"}

    with model(respond) as (url, requests):
        cli(tmp_path, "/memory project history enable\n复现分页游标问题。\n/exit\n", url=url)
        assert marker in str(requests[1]["messages"])
        before = len(requests)
        cli(tmp_path, "检查 expected cursor=51, got 50 附近的失败日志。\n/exit\n", url=url)
        recovered = str(requests[before]["messages"])
        assert "failed case gamma" in recovered
    match = cli(tmp_path, "/memory project history search cursor\n/exit\n")
    assert marker in match
    reference = re.search(r"角色 tool\r?\n引用 (hr-\S+)", match)
    assert reference is not None
    restored = cli(tmp_path, f"/memory project history read {reference[1]}\n/exit\n")
    assert "failed case gamma" in restored


def test_history_cross_workspace_results_preserve_origin_after_revocation(tmp_path):
    source = tmp_path / "source"
    reader = tmp_path / "reader"
    reader.mkdir()
    marker = "CURSOR-ARCHIVE-731"
    calls = 0

    def respond(body, number):
        nonlocal calls
        if any(m.get("role") == "user" and "查询旧指令" in m.get("content", "") for m in body["messages"]):
            if calls == 0:
                calls += 1
                return tool_call("MemoryRead", {"mode": "history", "query": "archive cursor",
                                               "workspace": str(source)}, number)
            if calls == 1:
                calls += 1
                return tool_call("Bash", {"command": f"echo {marker}"}, number)
            if calls == 2:
                calls += 1
                return {"content": f"找到 {marker}。"}
        return {"content": "已核对。"}

    with model(respond) as (url, requests):
        cli(tmp_path, f"/memory project history enable\narchive cursor {marker}\n"
            f'/memory project history grant "{reader}"\n/exit\n', cwd=source, url=url)
        session_dir = tmp_path / "account/.ruocun/sessions"
        prior_dbs = set(session_dir.glob("*/*/session.db"))
        cli(tmp_path, "/memory project history enable\n查询旧指令。\n/exit\n", cwd=reader, url=url)
        assert marker in str(requests[-1]["messages"])
        reader_dbs = set(session_dir.glob("*/*/session.db")) - prior_dbs
        assert len(reader_dbs) == 1
        session_id = next(iter(reader_dbs)).parent.name
        cli(tmp_path, "/memory project history backfill all\n/exit\n", cwd=reader)
        local_search = cli(tmp_path, "/memory project history search archive cursor\n/exit\n", cwd=reader)
        assert marker not in local_search
        cli(tmp_path, f'/memory project history revoke "{reader}"\n/exit\n', cwd=source)
        cli(tmp_path, "继续这次排查。\n/exit\n", cwd=reader, url=url, options=("--continue", session_id))
        assert marker not in str(requests[-1]["messages"])


def test_history_enable_does_not_backfill_without_selection(tmp_path):
    marker = "PAGING-HISTORICAL-948"
    with model(lambda body, number: {"content": "收到。"}) as (url, _):
        cli(tmp_path, f"之前的游标日志 {marker}。\n/exit\n", url=url)
    before = cli(tmp_path, "/memory project history enable\n/memory project history search HISTORICAL\n/exit\n")
    assert marker not in before
    after = cli(tmp_path, "/memory project history backfill all\n/memory project history search HISTORICAL\n/exit\n")
    assert marker in after


def test_history_only_workspace_accepts_explicit_batch_writes(tmp_path):
    cli(tmp_path, "/memory project history enable\n/exit\n")
    hidden = "BATCH-UNAPPROVED-214"
    retained = "BATCH-APPROVED-503"
    with model(lambda body, number: {"content": "已核对。"}) as (url, _):
        cli(tmp_path, "", url=url, options=(hidden,))
        cli(tmp_path, "", url=url, options=("--project-memory-write", str(tmp_path / "work"), retained))
    output = cli(tmp_path, "/memory project history search BATCH\n/exit\n")
    assert retained in output
    assert hidden not in output


def test_history_forget_excludes_same_workspace_tool_echo(tmp_path):
    marker = "CURSOR-CHECK-897"
    calls = 0

    def respond(body, number):
        nonlocal calls
        if any(m.get("role") == "user" and "主动查历史" in m.get("content", "") for m in body["messages"]):
            if calls == 0:
                calls += 1
                return tool_call("MemoryRead", {"mode": "history", "query": "cursor check"}, number)
            if calls == 1:
                calls += 1
                return tool_call("Bash", {"command": f"echo {marker}"}, number)
        return {"content": "测试结束。"}

    with model(respond) as (url, requests):
        cli(tmp_path, f"/memory project history enable\n{marker}\n/exit\n", url=url)
        original = next((tmp_path / "account").rglob("session.db")).parent.name
        cli(tmp_path, "主动查历史。\n/exit\n", url=url)
        assert any(m.get("role") == "tool" and m.get("tool_call_id") == f"synthetic-{len(requests) - 1}"
                   and marker in m.get("content", "") for m in requests[-1]["messages"])
    before = cli(tmp_path, "/memory project history search CURSOR-CHECK\n/exit\n")
    assert marker in before and "角色 tool" in before
    after = cli(tmp_path, f"/memory project history forget session {original}\n"
                "/memory project history backfill all\n/memory project history search CURSOR-CHECK\n/exit\n")
    assert marker not in after


def test_history_correct_retains_old_rule_until_its_session_is_forgotten(tmp_path):
    old = "今后这个项目的分页服务超时必须设为 30 秒。"
    current = "今后这个项目的分页服务超时必须设为 10 秒。"
    echo = "已把分页服务超时设为 30 秒。"
    with model(lambda body, number: {"content": echo if number == 1 else "收到。"}) as (url, requests):
        created = cli(tmp_path, "/memory project enable\n/memory project history enable\n"
                      + old + "\n/memory project list\n/exit\n", url=url)
        rule = re.search(r"pm-[0-9a-f]{32}", created)
        assert rule is not None
        session_db = next((tmp_path / "account").rglob("session.db"))
        session_id = session_db.parent.name
        cli(tmp_path, f"/memory project correct {rule[0]} {current}\n/exit\n")
        earlier = cli(tmp_path, "/memory project history search 分页服务超时\n/exit\n")
        assert old in earlier
        assert "取代" in earlier
        cli(tmp_path, "核对分页服务超时。\n/exit\n", url=url)
        assert current in str(requests[-1]["messages"])
        assert old not in str(requests[-1]["messages"])
        assert echo not in str(requests[-1]["messages"])
        cli(tmp_path, f"/memory project history forget session {session_id}\n/exit\n")
        gone = cli(tmp_path, f"/memory project history backfill session {session_id}\n"
                   "/memory project history search 分页服务超时\n/exit\n")
        assert old not in gone


def test_history_uses_local_vectors_when_wording_changes(tmp_path):
    vector_file = tmp_path / "history.vec"
    vector_file.write_text(
        "5 3\n断点恢复丢行 1 0 0\ncheckpoint 1 0 0\nflush 1 0 0\nomitted 1 0 0\npalette 0 1 0\n",
        encoding="utf-8",
    )
    marker = "checkpoint flush omitted records"
    with model(lambda body, number: {"content": "收到。"}) as (url, _):
        cli(tmp_path, f"/memory project history enable\n{marker}\n/exit\n", url=url)
    before = cli(tmp_path, "/memory project history search 断点恢复丢行\n/exit\n")
    assert marker not in before
    found = cli(tmp_path, f'/memory project vectors local "{vector_file}"\n'
                "/memory project history rebuild\n"
                "/memory project history search 断点恢复丢行\n/exit\n")
    assert marker in found


def test_forget_removes_startup_and_manual_read_from_the_next_wire_request(tmp_path):
    from ruocun.platform.windows.durable_file import ensure_private_dir

    cli(tmp_path, "/memory project enable\n/exit\n")
    directory = tmp_path / "work/.ruocun/memory"
    directory.parent.mkdir(exist_ok=True)
    ensure_private_dir(directory)
    marker = "SYNTHETIC-EXPIRED-CHECKPOINT"
    (directory / "checkpoint.md").write_text(
        "---\nname: checkpoint\ntitle: Checkpoint\ntype: semantic\nstatus: active\n---\n" + marker,
        encoding="utf-8")
    def respond(body, number):
        if number == 1:
            return tool_call("MemoryRead", {"query": "Checkpoint"}, number)
        if number == 2:
            return tool_call("MemoryWrite", {"title": "Checkpoint", "delete": True}, number)
        return {"content": "done"}

    with model(respond) as (url, requests):
        cli(tmp_path, "先翻项目笔记，再忘掉 Checkpoint。\n/exit\n", url=url)
    assert marker in requests[0]["messages"][0]["content"]
    assert marker in next(m["content"] for m in requests[1]["messages"] if m["role"] == "tool")
    assert "已删除" in str(requests[2]["messages"])
    assert marker not in str(requests[2]["messages"])
    assert [m["tool_call_id"] for m in requests[2]["messages"] if m["role"] == "tool"] == [
        "synthetic-1", "synthetic-2"]


def test_learned_rule_is_used_only_in_its_workspace_and_explicit_batch_target(tmp_path):
    first = "今后这个项目的退款报表必须带上 CASHFLOW-417 核对列。"
    ignored = "今后这个项目的出库报表必须带上 SHIPPING-219 核对列。"
    allowed = "今后这个项目的库存报表必须带上 WAREHOUSE-716 核对列。"
    with model(lambda body, number: {"content": "已处理。"}) as (url, requests):
        cli(tmp_path, "/memory project enable\n" + first + "\n/exit\n", url=url)
        cli(tmp_path, "", url=url, options=(ignored,))
        cli(tmp_path, "", url=url, options=("--project-memory-write", str(tmp_path / "work"), allowed))
        status = cli(tmp_path, "/memory project list\n/exit\n", url=url)
        assert "CASHFLOW-417" in status and "WAREHOUSE-716" in status and "SHIPPING-219" not in status
        before = len(requests)
        cli(tmp_path, "给退款报表补一列。\n/exit\n", url=url)
        assert "CASHFLOW-417" in str(requests[before]["messages"])
        before = len(requests)
        cli(tmp_path, "给退款报表补一列。\n/exit\n", cwd=tmp_path / "other", url=url)
        assert "CASHFLOW-417" not in str(requests[before]["messages"])
