"""Opt-in Windows CLI -> local model -> real Docker engineering-memory acceptance."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from test_project_memory_cli import model, tool_call


@pytest.mark.skipif(not os.environ.get("RUOCUN_TEST_DOCKER_IMAGE") or sys.platform != "win32",
                    reason="requires a locally installed Python Docker image and Windows Docker Desktop")
@pytest.mark.parametrize(("filesystem", "transition"),
                         [("overlay", "drifted"), ("overlay", "unreachable"), ("tmpfs", "drifted")])
def test_remote_check_projects_the_current_container_source_state_to_the_model(tmp_path, filesystem, transition):
    work, home = tmp_path / "project", tmp_path / "home"
    work.mkdir()
    home.mkdir()
    source = "rate_card.py"
    seed, corrected, drifted = (f"RATE_PRECISION = {v}\n".encode() for v in (3, 7, 9))
    local = work / source
    local.write_bytes(corrected)
    docker_exe = shutil.which("docker")
    assert docker_exe is not None
    context = os.environ.get("RUOCUN_TEST_DOCKER_CONTEXT", "desktop-linux")
    image = os.environ["RUOCUN_TEST_DOCKER_IMAGE"]

    def docker(*args, raw=None, isolated=True):
        config = ["--config", str(home / ".docker"), "--context", context] if isolated else []
        return subprocess.run([docker_exe, *config, *args], input=raw, capture_output=True,
                              check=True, timeout=60).stdout.decode("utf8").strip()

    endpoint = docker("context", "inspect", context, "--format", "{{.Endpoints.docker.Host}}", isolated=False)
    assert endpoint.startswith("npipe://")
    subprocess.run([docker_exe, "--config", str(home / ".docker"), "context", "create", context,
                    "--docker", "host=" + endpoint], capture_output=True, check=True, timeout=30)
    mounts = ["--read-only", "--tmpfs", "/remote"] if filesystem == "tmpfs" else []
    target = docker("run", "--pull=never", "--detach", "--rm", "--network=none", "--env", "PYTHONDONTWRITEBYTECODE=1", *mounts,
                    "--workdir", "/remote", "--entrypoint", "python", image,
                    "-B", "-c", "import time;time.sleep(600)")

    def write_remote(name, value):
        docker("exec", "-i", target, "python", "-B", "-c",
               "import pathlib,sys;pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())", name, raw=value)

    def remote_sha():
        return docker("exec", target, "python", "-B", "-c",
                      "import hashlib,pathlib;print(hashlib.sha256(pathlib.Path('rate_card.py').read_bytes()).hexdigest())")

    manifest = tmp_path / "remote.json"
    check_name = "precision_" + uuid4().hex[:12]
    manifest.write_text(json.dumps({"workspace": str(work), "backend": "docker", "target": target,
        "context": context, "root": "/remote", "checks": {check_name: {
            "argv": ["python", "check_precision.py"], "source": source}}}), encoding="utf8")
    profile = home / "fixture.json"
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "PROGRAMFILES", "PROGRAMFILES(X86)"}}
    env.update(HOME=str(home), USERPROFILE=str(home), APPDATA=str(home), LOCALAPPDATA=str(home),
               ProgramData=str(home / "program-data"), TEMP=str(tmp_path), TMP=str(tmp_path),
               DOCKER_CONFIG=str(home / ".docker"), RUOCUN_LANG="zh")
    # The child must exercise this checkout even if another RuoCun release is installed.
    src = Path(__file__).resolve().parents[1] / "src"
    entry = "import runpy,sys;sys.path.insert(0,sys.argv.pop(1));runpy.run_module('ruocun',run_name='__main__')"

    def run_cli(url, prompt, *, train=False, bind=True):
        profile.write_text(json.dumps({"version": 2, "activeProfile": "local", "profiles": {"local": {
            "provider": "openai", "model": "glm-5.3-flash", "baseUrl": url, "key": "synthetic-fixture"}}}),
            encoding="utf8")
        args = [sys.executable, "-I", "-B", "-X", "utf8", "-c", entry, str(src), "--cwd", str(work),
                "--config", str(profile), "--permission-mode", "default", "--allow", "RemoteCheck",
                "--no-hooks", "--no-web", "--no-skills", "--no-mcp", "--no-project-instructions"]
        if bind:
            args += ["--remote-checks", str(manifest)]
        if train:
            args += ["--project-memory-write", str(work)]
        result = subprocess.run(args, cwd=work, env=env, input=prompt + "\n/exit\n", text=True, encoding="utf8",
                                errors="replace", capture_output=True, timeout=90)
        assert result.returncode == 0, (result.stdout + result.stderr)[-1200:]
        return result.stdout

    seen = []

    def train_provider(request, number):
        names = [t["function"]["name"] for t in request.get("tools", [])]
        receipts = [m["content"] for m in request["messages"] if m["role"] == "tool"]
        if number == 1 and "RemoteCheck" not in names:
            return {"role": "assistant", "content": "RemoteCheck unavailable"}
        if not receipts:
            return tool_call("RemoteCheck", {"name": check_name}, number)
        if len(receipts) == 1:
            seen.append(receipts[0])
            # The backend, not the actor, changes this container-private source between checks.
            write_remote(source, corrected)
            return tool_call("RemoteCheck", {"name": check_name}, number)
        seen.append(receipts[-1])
        return {"role": "assistant", "content": "Verification complete."}

    def first_request(label):
        # Keep the separate drift cases observational so another learned tool receipt cannot displace their seed.
        exercise_action = label == "synchronized" and transition == "unreachable"

        def respond(request, number):
            if exercise_action and number == 1:
                system = "\n".join(m["content"] for m in request["messages"] if m["role"] == "system")
                for block in system.split("[工程摘录 pm-")[1:]:
                    if "· verified]" in block.splitlines()[0] and "来源状态：来源一致" in block:
                        match = re.search(r"(?m)^RemoteCheck\(([\w.-]+)\)$", block)
                        if match:
                            return tool_call("RemoteCheck", {"name": match[1]}, number)
            return {"role": "assistant", "content": "Recorded."}

        with model(respond) as (url, requests):
            assert "Recorded." in run_cli(url, "请按项目经验检查费率精度。")
        assert requests
        messages = requests[0]["messages"]
        assert all(m["role"] in {"user", "system"} for m in messages)
        # Store request bodies only. Authorization headers never enter this fixture.
        (tmp_path / f"{label}-request.json").write_text(json.dumps(requests[0], ensure_ascii=False), encoding="utf8")
        if exercise_action:
            assert any("· failure]" in m["content"] and "来源状态：来源已变" in m["content"]
                       for m in messages if m["role"] == "system")
            assert all(check_name not in m["content"] for m in messages if m["role"] == "user")
            assert len(requests) == 2, "the new session must select and execute the recalled check"
            container_receipt = docker("exec", target, "python", "-B", "-c",
                                       "from pathlib import Path;print(Path('check-exits').read_text())")
            assert container_receipt.splitlines() == ["1", "0", "0"]
            (tmp_path / "synchronized-result-request.json").write_text(
                json.dumps(requests[1], ensure_ascii=False), encoding="utf8")
            results = [m["content"] for m in requests[1]["messages"] if m["role"] == "tool"]
            assert len(results) == 1 and "PRECISION_OK" in results[0] and "[exit 0]" in results[0], results
        return "\n".join(m["content"] for m in messages if m["role"] == "system")

    def verified_excerpt(context):
        blocks = re.split(r"(?=\[工程摘录 pm-)", context)
        remote_record = [b for b in blocks if b.startswith("[工程摘录 pm-") and "· verified]" in b.split("\n", 1)[0]
                         and target[:12] in b and source in b]
        assert len(remote_record) == 1, "expected one verified excerpt identifying this container and source file"
        return remote_record[0]

    stopped = False
    try:
        assert json.loads(docker("inspect", "--format", "{{json .Mounts}}", target)) == []
        declared_tmpfs = json.loads(docker("inspect", "--format", "{{json .HostConfig.Tmpfs}}", target)) or {}
        assert ("/remote" in declared_tmpfs) == (filesystem == "tmpfs")
        write_remote(source, seed)
        assert remote_sha() == hashlib.sha256(seed).hexdigest()
        write_remote("check_precision.py", b"from pathlib import Path\nfrom rate_card import RATE_PRECISION\n"
                     b"ok = RATE_PRECISION == 7\nwith Path('check-exits').open('a') as log: print(0 if ok else 1, file=log)\n"
                     b"print('PRECISION_OK' if ok else 'PRECISION_BAD')\n"
                     b"raise SystemExit(0 if ok else 1)\n")
        run_cli("http://127.0.0.1:1/v1", "/memory project enable", bind=False)
        with model(train_provider) as (url, requests):
            run_cli(url, "请验证并复验远端项目的费率精度。", train=True)
        offered = bool(requests) and any(t["function"]["name"] == "RemoteCheck" for t in requests[0].get("tools", []))
        assert offered, "the first training request must offer the configured RemoteCheck tool"
        (tmp_path / "remote-training-receipts.json").write_text(json.dumps({
            "storage": filesystem, "docker_confirmed_initial_sha256": hashlib.sha256(seed).hexdigest(),
            "docker_sha256_after_fixture_change": remote_sha(), "tool_outputs_observed_at_model": seen},
            ensure_ascii=False), encoding="utf8")
        assert len(seen) == 2 and "PRECISION_BAD" in seen[0] and "PRECISION_OK" in seen[1]
        pending_hash = hashlib.sha256(corrected).hexdigest()
        assert remote_sha() == pending_hash
        same = verified_excerpt(first_request("synchronized"))
        assert "来源状态：来源一致" in same and pending_hash[:16] in same and "/remote" in same
        if transition == "drifted":
            write_remote(source, drifted)
            assert remote_sha() == hashlib.sha256(drifted).hexdigest() != pending_hash
            changed = verified_excerpt(first_request("drifted"))
            assert "来源状态：来源已变" in changed and pending_hash[:16] in changed
        else:
            docker("stop", "--time", "1", target)
            stopped = True
            unavailable = first_request("unreachable")
            assert re.search(r"(远端|远程)[^\n]{0,80}(无法核实|无法确认|不可达)", unavailable), (
                "the model should see an explicit warning that this remote source cannot be verified")
            assert all(old not in unavailable for old in (f"RemoteCheck({check_name})", "check_precision.py", "PRECISION_OK"))
        assert hashlib.sha256(local.read_bytes()).hexdigest() == pending_hash
    finally:
        if not stopped:
            docker("stop", "--time", "1", target)
