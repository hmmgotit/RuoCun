import asyncio
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ruocun.config.compat import DEFAULT_COMPATIBILITY
from ruocun.memory.command import memoryCommand
from ruocun.memory.hash import contentHash
from ruocun.memory.project_projection import mark_derived, mark_memory, workspace_view
from ruocun.memory.project_search import buildProjectRecall, rebuildProjectIndex
from ruocun.memory.project_store import ProjectMemory
from ruocun.memory.project_vectors import configureVectors
from ruocun.memory.remote_checks import RemoteSource, fingerprint_status
from ruocun.memory.store import MemoryStore
from ruocun.tools.memory_read import makeMemoryReadTool
from ruocun.tools.types import ToolContext

REMOTE_TEXT = "UNAVAILABLE_REMOTE_PRECISION"
LOCAL_TEXT = "CURRENT_LOCAL_PRECISION"


@pytest.fixture
def project_records(tmp_path):
    class Checks:
        file = tmp_path / "backend-source"
        reads = 0

        def current_fingerprint(self, origin):
            self.reads += 1
            return hashlib.sha256(self.file.read_bytes()).hexdigest()

        def status(self, origin, version):
            return fingerprint_status(version, self.current_fingerprint(origin))

    cwd = tmp_path / "project"
    cwd.mkdir()
    account = tmp_path / "account"
    checks = Checks()
    checks.file.write_bytes(b"version A")
    bound = ProjectMemory(account, cwd, remote_checks=checks)
    bound.enable()
    origin = RemoteSource("docker", "fixture", "a" * 64, "/fixture", "rates.py")
    remote = bound.capture(REMOTE_TEXT, source_id="fixture/remote", kind="verified", source=origin.path,
                           source_hash=checks.current_fingerprint(origin), remote_source=origin)
    (cwd / origin.path).write_bytes(b"sample\n")
    local = bound.capture(LOCAL_TEXT, source_id="fixture/local", kind="verified",
                          source=origin.path, source_hash=contentHash("sample\n"))
    assert remote and local
    return MemoryStore(cwd, account, DEFAULT_COMPATIBILITY), bound, ProjectMemory(account, cwd), remote, local


def test_unavailable_remote_body_and_derived_tool_call_stay_out_of_memory_views(project_records):
    store, bound, unavailable, remote, local = project_records
    listed = asyncio.run(memoryCommand("/memory project list", store, unavailable))
    shown = asyncio.run(memoryCommand(f"/memory project show {remote}", store, unavailable))
    read = makeMemoryReadTool(store, unavailable)
    receipt = asyncio.run(read.handler({"query": remote}, ToolContext(str(unavailable.cwd))))
    for result in (listed, shown, receipt):
        assert "远端来源无法核实" in result and REMOTE_TEXT not in result
    assert LOCAL_TEXT in listed

    refs = [[remote, "1"]]
    prior = [
        {"role": "system", "content": mark_derived(REMOTE_TEXT, [(remote, "1")])},
        {"role": "assistant", "content": REMOTE_TEXT, "ruocun_history_refs": refs,
         "tool_calls": [{"id": "check", "function": {"name": "Read", "arguments": REMOTE_TEXT}}]},
        {"role": "tool", "tool_call_id": "check", "content": REMOTE_TEXT},
    ]
    projected = workspace_view(store, unavailable, prior)
    assert REMOTE_TEXT not in json.dumps(projected)
    assert projected[1]["tool_calls"][0]["id"] == projected[2]["tool_call_id"]
    old_local = [{"role": "system", "content": mark_memory(local, "1", LOCAL_TEXT + "\n来源状态：来源一致")}]
    assert "仅核对本机工作区文件" in workspace_view(store, bound, old_local)[0]["content"]
    assert "仅核对本机工作区文件" not in workspace_view(store, unavailable, old_local)[0]["content"]


def test_response_to_a_displayed_change_survives_only_while_its_source_state_matches(project_records):
    store, bound, unavailable, remote, _ = project_records
    excerpt = {"role": "system", "content": mark_memory(remote, "1", REMOTE_TEXT)}
    previously_current = {"role": "assistant", "content": "old advice", "ruocun_history_refs": [[remote, "1"]]}
    checks = bound.remote_checks
    row = bound.get(remote)
    other = bound.capture("prior failure", kind="failure", source_id="fixture/failure", source=row.source,
                          source_hash=row.source_hash, remote_source=row.remote_source)
    other_excerpt = {"role": "system", "content": mark_memory(other, "1", "prior failure")}
    checks.file.write_bytes(b"version B")
    sha_b = hashlib.sha256(b"version B").hexdigest()
    observed = []
    hidden = workspace_view(store, bound, [previously_current], observed_history=observed.extend)
    assert "old advice" not in hidden[0]["content"] and not observed
    reads = checks.reads
    displayed = workspace_view(store, bound, [excerpt, other_excerpt], observed_history=observed.extend)
    assert checks.reads == reads + 1
    assert all("来源已变" in msg["content"] for msg in displayed)
    assert observed == [[remote, f"1:sha256-{sha_b}"], [other, f"1:sha256-{sha_b}"]]
    receipt = {"role": "tool", "tool_call_id": "verify", "content": "real exit code", "ruocun_history_refs": observed}
    assert workspace_view(store, bound, [receipt])[0]["content"] == "real exit code"
    assert "real exit code" not in workspace_view(store, unavailable, [receipt])[0]["content"]
    checks.file.write_bytes(b"version C")
    after = []
    changed_again = workspace_view(store, bound, [excerpt, receipt], observed_history=after.extend)
    sha_c = hashlib.sha256(b"version C").hexdigest()
    assert "来源已变" in changed_again[0]["content"] and after == [[remote, f"1:sha256-{sha_c}"]]
    assert "real exit code" not in changed_again[1]["content"]
    checks.file.write_bytes(b"version A")
    assert "real exit code" not in workspace_view(store, bound, [receipt])[0]["content"]


@pytest.mark.parametrize("rebuild", [True, False], ids=["rebuild", "on-demand"])
def test_remote_embeddings_omit_an_unverifiable_source(project_records, rebuild):
    store, _, project, _, _ = project_records
    sent = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            texts = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["input"]
            sent.extend(texts)
            body = json.dumps({"data": [{"index": i, "embedding": [1.0, 0.0]} for i in range(len(texts))]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            configureVectors(project, "remote", model="fixture", endpoint=f"http://127.0.0.1:{server.server_port}/v1")
            if rebuild:
                asyncio.run(rebuildProjectIndex(store, project))
            else:
                asyncio.run(buildProjectRecall(store, project, "precision"))
        finally:
            server.shutdown()
            thread.join()
    assert any(LOCAL_TEXT in text for text in sent)
    assert all(REMOTE_TEXT not in text for text in sent)
