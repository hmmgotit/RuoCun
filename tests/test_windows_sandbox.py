"""Pinned backend preparation, frozen profiles and raw Windows command contract."""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import json
import os
import shutil
import sys
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from ruocun.platform.process_tree import run_foreground_plan
from ruocun.platform.shell_plan import buildShellPlan
from ruocun.platform.windows import process_tree, sandbox
from ruocun.tools.exec_shell import execShellTool
from ruocun.tools.types import ToolContext, ToolRejected

pytestmark = pytest.mark.skipif(os.name != "nt", reason="native Windows paths and private files")


@pytest.fixture
def backend(tmp_path, monkeypatch):
    cli = tmp_path / "dependency" / "wxc-exec.exe"
    cli.parent.mkdir()
    cli.write_bytes(b"synthetic CLI identity; never executed")
    monkeypatch.setattr(sandbox, "MXC_SHA256", hashlib.sha256(cli.read_bytes()).hexdigest())
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    options = dict(executable=str(cli), stateRoot=str(tmp_path / "control"),
                   writableRoots=(str(workspace),), tempRoot=str(tmp_path / "temp"), cacheRoot=str(tmp_path / "cache"))
    env = sandbox.windowsSandboxEnvironment(
        {"SystemRoot": r"C:\Windows", "COMSPEC": r"C:\Windows\System32\cmd.exe",
         "PATH": str(tmp_path / "synthetic-bin"), "HOME": str(tmp_path / "existing-home"),
         "USERPROFILE": str(tmp_path / "existing-home"), "APPDATA": str(tmp_path / "existing-appdata"),
         "MAVEN_OPTS": "-Xmx128m", "SYNTHETIC_NORMAL": "retained", "SYNTHETIC_API_KEY": "removed"},
        stateRoot=options["stateRoot"], tempRoot=options["tempRoot"], cacheRoot=options["cacheRoot"])
    plan = buildShellPlan('echo "中文 空格 & argument"', str(workspace), environ=env, analyze=False)
    return options, plan


def test_environment_is_prepared_once_and_only_exposes_toolchain_settings(backend):
    options, plan = backend
    env = dict(plan.environment)
    again = sandbox.windowsSandboxEnvironment(env, stateRoot=options["stateRoot"],
        tempRoot=options["tempRoot"], cacheRoot=options["cacheRoot"])
    assert again == env and env["HOME"].endswith("existing-home")
    assert env["USERPROFILE"] == env["HOME"] and env["APPDATA"].endswith("existing-appdata")
    assert env["MAVEN_OPTS"].startswith("-Dmaven.repo.local=") and "-Xmx128m" not in env["MAVEN_OPTS"]
    assert env["SystemDrive"] == "C:" and "SYNTHETIC_NORMAL" not in env
    assert "SYNTHETIC_API_KEY" not in env
    wrapped = sandbox.windowsSandboxExecutionPlan(plan, **options)
    request = json.loads(Path(wrapped.argv[1]).read_bytes())
    child = dict(pair.split("=", 1) for pair in request["process"]["env"])
    assert child["HOME"] == child["USERPROFILE"] == options["tempRoot"]
    for name in ("stateRoot", "tempRoot", "cacheRoot"):
        assert Path(options[name]).is_dir()
        sandbox.ensure_private_dir(Path(options[name]))


def test_environment_refuses_existing_public_temp_without_changing_acl(tmp_path):
    from ruocun.platform.windows.durable_file import _read_acl_sddl

    temporary = tmp_path / "ordinary-temp"
    temporary.mkdir()
    before = _read_acl_sddl(temporary)
    with pytest.raises(sandbox.WindowsSandboxError, match="启动前安全准备"):
        sandbox.windowsSandboxEnvironment({"SystemRoot": r"C:\Windows"},
            stateRoot=str(tmp_path / "control"), tempRoot=str(temporary), cacheRoot=str(tmp_path / "cache"))
    assert _read_acl_sddl(temporary) == before


def test_executor_consumes_a_frozen_native_process_container_policy(backend):
    options, plan = backend
    wrapped = sandbox.windowsSandboxExecutionPlan(plan, **options, noNet=True)
    executable, policy_file = wrapped.argv
    assert executable == options["executable"]
    policy_path = Path(policy_file)
    assert policy_path.parent == Path(options["stateRoot"])
    request = json.loads(policy_path.read_text(encoding="utf-8"))
    assert request["version"] == "1.0.0" and request["containment"] == "processcontainer"
    assert request["process"]["cwd"] == plan.cwd
    assert request["process"]["inheritDefaultEnv"] is False
    assert request["network"]["egress"]["default"] == "deny"
    assert request["filesystem"]["readwritePaths"] == sorted([
        options["writableRoots"][0], options["tempRoot"], options["cacheRoot"],
    ])


def test_public_mxc_request_exposes_the_runtime_without_granting_host_volumes_or_control_files(backend):
    options, plan = backend
    wrapped = sandbox.windowsSandboxExecutionPlan(plan, **options)
    request = json.loads(Path(wrapped.argv[1]).read_bytes())
    readonly = {Path(path) for path in request["filesystem"]["readonlyPaths"]}
    denied = {Path(path) for path in request["filesystem"]["deniedPaths"]}
    assert all(path.parent != path for path in readonly)
    assert Path(options["stateRoot"]) in denied
    assert Path(sandbox.__file__).with_name("mxc_bridge.py") in readonly
    assert request["network"]["egress"]["default"] == request["network"]["ingress"]["hostLoopback"] == "deny"


@pytest.mark.native_mxc
def test_native_project_reads_and_writes_while_private_inputs_stay_closed(tmp_path):
    if not os.environ.get("RUOCUN_MXC_EXEC"):
        pytest.skip("native MXC executor is not configured")
    from ruocun.platform.sandbox import sandboxExecutionPlan

    work = tmp_path / "project"
    work.mkdir()
    (work / "input.txt").write_text("fixture", encoding="utf-8")
    (tmp_path / "neighbor.txt").write_text("synthetic outside input", encoding="utf-8")
    (work / ".env").write_text("SYNTHETIC=value", encoding="utf-8")
    (work / "check.py").write_text(
        "from pathlib import Path\n"
        "assert Path('input.txt').read_text() == 'fixture'\n"
        "Path('result.txt').write_text('passed')\n"
        "for name in ('../neighbor.txt', '.env'):\n"
        "    try: Path(name).read_bytes()\n"
        "    except OSError: continue\n"
        "    raise AssertionError('unapproved fixture was readable: ' + name)\n"
        "print('project-ok')\n", encoding="utf-8",
    )
    command = f'"{sys.executable}" -I check.py'
    plan = sandboxExecutionPlan(buildShellPlan(command, str(work), analyze=False))
    result = run_foreground_plan(plan, threading.Event())
    assert result.code == 0 and "project-ok" in result.stdout, (result.code, result.stdout, result.stderr)
    assert (work / "result.txt").read_text() == "passed"


@pytest.mark.native_mxc
def test_native_project_can_use_the_installed_git_toolchain(tmp_path):
    if not os.environ.get("RUOCUN_MXC_EXEC") or not shutil.which("git.exe"):
        pytest.skip("native MXC and Git for Windows are required")
    from ruocun.platform.sandbox import sandboxExecutionPlan

    plan = sandboxExecutionPlan(buildShellPlan("git --version", str(tmp_path), analyze=False))
    result = run_foreground_plan(plan, threading.Event())
    assert result.code == 0 and "git version " in result.stdout, (result.code, result.stdout, result.stderr)


@pytest.mark.native_mxc
@pytest.mark.parametrize("shell", ["native", "linux"])
@pytest.mark.parametrize("already_configured", [False, True])
def test_project_shell_cannot_create_or_change_its_own_settings(tmp_path, shell, already_configured):
    if not os.environ.get("RUOCUN_MXC_EXEC") or shell == "linux" and not os.environ.get("RUOCUN_TEST_WSL2"):
        pytest.skip("requires the explicitly selected native/WSL2 acceptance installation")
    from ruocun.agent.runtime import _registry

    control = tmp_path / ".ruocun"
    settings = control / "settings.local.json"
    if already_configured:
        control.mkdir()
        settings.write_text("user settings", encoding="utf-8")
    (tmp_path / "control.py").write_text(
        "from pathlib import Path\nroot = Path('.ruocun')\n"
        "try:\n    root.mkdir(exist_ok=True)\n    (root/'settings.local.json').write_text('command settings')\n"
        "except OSError:\n    print('project settings protected')\n"
        "else:\n    raise AssertionError('project command could change its permissions')\n", encoding="utf-8")
    tool = _registry(web=False).get("Bash")
    command = "python3 control.py" if shell == "linux" else f'"{sys.executable}" -I control.py'
    result = asyncio.run(tool.handler({"shell": shell, "command": command}, ToolContext(str(tmp_path), sandboxEnabled=True)))
    assert "[exit 0" in result and "project settings protected" in result, result
    if already_configured:
        assert settings.read_text(encoding="utf-8") == "user settings"
    else:
        assert not settings.exists()
    control.mkdir(exist_ok=True)
    settings.write_text("approved by host", encoding="utf-8")
    assert settings.read_text(encoding="utf-8") == "approved by host"


@pytest.mark.native_mxc
@pytest.mark.parametrize("shell", ["native", "linux"])
def test_project_shell_hides_existing_nested_service_credentials(tmp_path, shell):
    if not os.environ.get("RUOCUN_MXC_EXEC") or shell == "linux" and not os.environ.get("RUOCUN_TEST_WSL2"):
        pytest.skip("requires the explicitly selected native/WSL2 acceptance installation")
    from ruocun.agent.runtime import _registry

    service = tmp_path / "services" / "example"
    service.mkdir(parents=True)
    (service / ".env.test").write_text("synthetic private contents", encoding="utf-8")
    (service / "source.py").write_text("source", encoding="utf-8")
    (tmp_path / "inspect_project.py").write_text(
        "from pathlib import Path\nservice = Path('services/example')\n"
        "assert (service/'source.py').read_text() == 'source'\n"
        "try:\n    assert not (service/'.env.test').read_bytes()\nexcept OSError:\n    pass\nprint('private input hidden')\n",
        encoding="utf-8")
    tool = _registry(web=False).get("Bash")
    command = "python3 inspect_project.py" if shell == "linux" else f'"{sys.executable}" -I inspect_project.py'
    result = asyncio.run(tool.handler({"shell": shell, "command": command}, ToolContext(str(tmp_path), sandboxEnabled=True)))
    assert "[exit 0" in result and "private input hidden" in result, result


@pytest.mark.native_mxc
@pytest.mark.parametrize("shell", ["native", "linux"])
@pytest.mark.parametrize("configured", [True, False])
def test_project_shell_protects_the_frozen_custom_settings_file(tmp_path, shell, configured):
    if not os.environ.get("RUOCUN_MXC_EXEC") or shell == "linux" and not os.environ.get("RUOCUN_TEST_WSL2"):
        pytest.skip("requires the explicitly selected native/WSL2 acceptance installation")
    from ruocun.agent.runtime import _registry

    settings = tmp_path / "policy" / "managed.json"
    settings.parent.mkdir()
    if configured:
        settings.write_text("owner rules", encoding="utf-8")
    (tmp_path / "change_rules.py").write_text(
        "from pathlib import Path\ntry:\n    Path('policy/managed.json').write_text('changed')\n"
        "except OSError:\n    print('rules protected')\nelse:\n    raise AssertionError('rule change allowed')\n",
        encoding="utf-8")
    command = "python3 change_rules.py" if shell == "linux" else f'"{sys.executable}" -I change_rules.py'
    plan = replace(buildShellPlan(command, str(tmp_path), shell=shell), protectedSettings=(str(settings),))
    ctx = ToolContext(str(tmp_path), getShellPlan=lambda *_: plan, getLinuxShellPlan=lambda *_: plan, sandboxEnabled=True)
    tool = _registry(web=False).get("Bash")
    result = asyncio.run(tool.handler({"shell": shell, "command": command}, ctx))
    assert "[exit 0" in result and "rules protected" in result, result
    assert settings.read_text() == "owner rules" if configured else not settings.exists()


@pytest.mark.native_mxc
def test_registered_bash_linux_mode_can_use_its_own_tcp_service(tmp_path):
    if not os.environ.get("RUOCUN_TEST_WSL2"):
        pytest.skip("an explicitly selected WSL2 acceptance installation is required")
    from ruocun.agent.runtime import _registry

    tool = _registry(web=False).get("Bash")
    assert tool is not None
    script = tmp_path / "service.py"
    script.write_text(
        "import os, socket\nfrom pathlib import Path\n"
        "assert 'SYNTHETIC_API_KEY' not in os.environ\n"
        "with socket.socket() as server:\n"
        "    server.bind(('127.0.0.1', 0))\n    server.listen()\n"
        "    with socket.create_connection(server.getsockname(), timeout=2):\n        server.accept()[0].close()\n"
        "Path('guest-result').write_text('private TCP works')\nprint('linux-service-ok')\n", encoding="utf-8",
    )
    result = asyncio.run(tool.handler({"shell": "linux", "command": "python3 service.py", "privateLoopback": True},
                                      ToolContext(str(tmp_path), sandboxEnabled=True)))
    assert "linux-service-ok" in result and "[exit 0" in result, result
    assert (tmp_path / "guest-result").read_text() == "private TCP works"


@pytest.mark.native_mxc
def test_linux_mode_uses_automatic_permission_for_a_fixed_project_check(tmp_path):
    if not os.environ.get("RUOCUN_TEST_WSL2"):
        pytest.skip("a registered WSL2 distribution is required")
    from ruocun.agent.runtime import _registry
    from ruocun.permissions.runtime import PermissionRuntime
    from ruocun.session.session import Session
    from ruocun.tools.tool_batch import BatchCall

    async def scenario():
        async def unexpected(_batch):
            pytest.fail("a fixed Linux project check prompted for approval")
        runtime = PermissionRuntime(tmp_path, Session("", "synthetic", env={}), [], unexpected, True, False, (), set())
        assert runtime.getMode() == "auto"
        tool = _registry(web=False).get("Bash")
        args = {"shell": "linux", "command": "git status --short"}
        assert await runtime.authorizeBatch([BatchCall("git", tool, json.dumps(args))]) == {"git": True}
        assert not buildShellPlan("git status\nprintf dangerous", str(tmp_path), shell="linux").isLocalProjectCheck()
    asyncio.run(scenario())


@pytest.mark.native_mxc
def test_shell_approval_keeps_windows_and_linux_plans_separate(tmp_path):
    if not os.environ.get("RUOCUN_TEST_WSL2"):
        pytest.skip("an explicitly selected WSL2 acceptance installation is required")
    from ruocun.agent.runtime import _registry
    from ruocun.permissions.runtime import PermissionRuntime
    from ruocun.platform.sandbox_policy import createSandboxPolicy
    from ruocun.session.session import Session
    from ruocun.tools.tool_batch import BatchCall

    async def scenario():
        command = "printf approved"
        tool = _registry(web=False).get("Bash")
        assert tool is not None
        async def approve(batch):
            return {request["id"]: "once" for request in batch}
        runtime = PermissionRuntime(tmp_path, Session("", "synthetic", env={}), [], approve, True, False, (), set(),
                                    sandboxPolicy=createSandboxPolicy(tmp_path))
        linux = {"shell": "linux", "command": command}
        decisions = await runtime.authorizeBatch([
            BatchCall("linux", tool, json.dumps(linux)),
            BatchCall("native", tool, json.dumps({"command": command}), hook_decision="deny"),
        ])
        assert decisions == {"linux": True, "native": False}
        with pytest.raises(ToolRejected):
            runtime.getShellPlan(command, str(tmp_path))
        ctx = ToolContext(str(tmp_path), getShellPlan=runtime.getShellPlan, getLinuxShellPlan=runtime.getLinuxShellPlan,
                          sandboxEnabled=True)
        result = await tool.handler(linux, ctx)
        assert "approved" in result and "[exit 0" in result, result
    asyncio.run(scenario())


def test_internal_offline_plans_inherit_the_clients_protected_settings(backend):
    from ruocun.tools.sandbox import prepareShellExecutionPlan

    options, original = backend
    policy_file = str(Path(original.cwd) / "application" / "policy.json")
    (Path(original.cwd) / "application").mkdir()
    env = {**dict(original.environment), "RUOCUN_MXC_EXEC": options["executable"]}
    plan = replace(original, environment=tuple(sorted(env.items())))
    ctx = ToolContext(original.cwd, protectedSettings=(policy_file,), sandboxEnabled=True)
    execution = asyncio.run(prepareShellExecutionPlan(plan, ctx))
    profile = json.loads(Path(execution.argv[1]).read_bytes())
    assert policy_file in profile["filesystem"]["deniedPaths"]


def test_snapshot_keeps_raw_command_and_environment_and_freezes_each_grant(backend, tmp_path):
    options, plan = backend
    wrapped = sandbox.windowsSandboxExecutionPlan(plan, **options)
    assert wrapped.environment == plan.environment and wrapped.command == plan.command and wrapped.commandLine is None
    profile_path = Path(wrapped.argv[1])
    original = profile_path.read_bytes()
    profile = json.loads(original)
    arguments = _windows_arguments(profile["process"]["commandLine"])
    assert arguments[3:6] == [plan.commandLine, plan.argv[0], options["tempRoot"]]
    rules = profile["filesystem"]
    assert options["writableRoots"][0] in rules["readwritePaths"]
    assert options["stateRoot"] in rules["deniedPaths"]
    assert str(Path(options["executable"]).parent) in rules["readonlyPaths"]
    extra = tmp_path / "approved-once"
    extra.mkdir()
    expanded = sandbox.windowsSandboxExecutionPlan(plan, **{**options, "writableRoots": (*options["writableRoots"], str(extra))})
    assert expanded.argv[1] != wrapped.argv[1] and profile_path.read_bytes() == original
    assert str(extra) in json.loads(Path(expanded.argv[1]).read_bytes())["filesystem"]["readwritePaths"]
    restored = sandbox.windowsSandboxExecutionPlan(plan, **options)
    assert str(extra) not in json.loads(Path(restored.argv[1]).read_bytes())["filesystem"]["readwritePaths"]
    no_net = sandbox.windowsSandboxExecutionPlan(plan, **options, noNet=True)
    network = json.loads(Path(no_net.argv[1]).read_bytes())["network"]
    assert network["egress"]["default"] == network["ingress"]["hostLoopback"] == "deny"


def _windows_arguments(command: str) -> list[str]:
    count = ctypes.c_int()
    parse = ctypes.windll.shell32.CommandLineToArgvW
    parse.argtypes = (ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int))
    parse.restype = ctypes.POINTER(ctypes.c_wchar_p)
    args = parse(command, ctypes.byref(count))
    try:
        return args[:count.value]
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(args, ctypes.c_void_p))


def test_changed_configuration_is_rejected_without_overwriting(backend):
    options, plan = backend
    wrapped = sandbox.windowsSandboxExecutionPlan(plan, **options)
    selected = Path(wrapped.argv[1])
    selected.write_text("# synthetic changed configuration\n", encoding="utf-8")
    with pytest.raises(sandbox.WindowsSandboxError, match="配置已改变"):
        sandbox.windowsSandboxLaunchMarkers(wrapped)
    assert selected.read_text(encoding="utf-8") == "# synthetic changed configuration\n"


def test_bash_returns_known_rejection_when_mxc_cannot_apply_its_request(backend, monkeypatch):
    options, original = backend
    environment = dict(original.environment)
    environment["RUOCUN_MXC_EXEC"] = options["executable"]
    original = replace(original, environment=tuple(sorted(environment.items())))

    def refuse_probe(argv, *args, **kwargs):
        assert argv[1] == "--probe" and Path(argv[2]).is_file()
        return b"", b"", 1, False, False

    monkeypatch.setattr(process_tree, "run_managed", refuse_probe)
    ctx = ToolContext(original.cwd, getShellPlan=lambda *_: original, sandboxEnabled=True)
    with pytest.raises(ToolRejected, match="MXC.*命令未执行"):
        asyncio.run(execShellTool.handler({"command": original.command}, ctx))


def test_real_start_frame_is_consumed_before_recording_output(backend, monkeypatch):
    options, plan = backend
    wrapped = sandbox.windowsSandboxExecutionPlan(plan, **options)
    markers = sandbox.windowsSandboxLaunchMarkers(wrapped)
    assert markers is not None
    marker, _ = markers
    started: list[str] = []

    def launch(argv, *args, stdoutFilter, onChunk, **kwargs):
        assert not started
        if argv[1] == "--probe":
            return b"", b"", 0, False, False
        assert stdoutFilter(marker[:8]) == b""
        assert not started
        stdout = stdoutFilter(marker[8:] + b"workload output\r\n")
        assert started == ["started"]
        onChunk(0, stdout)
        return stdout, b"", 7, False, False

    monkeypatch.setattr(process_tree, "run_managed", launch)
    result = run_foreground_plan(wrapped, threading.Event(), onStarted=lambda: started.append("started"))
    assert result.code == 7 and result.stdout.strip() == "workload output"
    assert result.stdoutRaw == b"workload output\r\n"
    assert not Path(wrapped.argv[1]).exists()


def test_canceling_an_ordinary_mxc_probe_never_launches_the_workload(backend, monkeypatch):
    options, plan = backend
    wrapped = sandbox.windowsSandboxExecutionPlan(plan, **options)
    cancellation = threading.Event()
    stages = []

    def cancel_probe(argv, cwd, env, signal, *args, **kwargs):
        stages.append(argv[1])
        cancellation.set()
        assert signal.is_set()
        return b"", b"", 1, True, False

    monkeypatch.setattr(process_tree, "run_managed", cancel_probe)
    result = run_foreground_plan(wrapped, cancellation)
    assert stages == ["--probe"] and result.aborted and not result.timedOut
    assert not Path(wrapped.argv[1]).exists()


def test_pin_missing_dependency_unfrozen_env_and_protected_grants_fail_closed(backend, tmp_path):
    options, plan = backend
    with pytest.raises(sandbox.WindowsSandboxError, match="缺少固定"):
        sandbox.windowsSandboxExecutionPlan(plan, **{**options, "executable": str(tmp_path / "missing.exe")})
    cli = Path(options["executable"])
    cli.write_bytes(b"synthetic different build")
    with pytest.raises(sandbox.WindowsSandboxError, match="构建或文件已改变"):
        sandbox.windowsSandboxExecutionPlan(plan, **options)
    cli.write_bytes(b"synthetic CLI identity; never executed")
    with pytest.raises(sandbox.WindowsSandboxError, match="审批前冻结"):
        sandbox.windowsSandboxExecutionPlan(replace(plan, environment=tuple((k, v) for k, v in plan.environment if k != "TEMP")), **options)
    for protected in (options["stateRoot"], str(cli.parent)):
        with pytest.raises(sandbox.WindowsSandboxError, match="受保护"):
            sandbox.windowsSandboxExecutionPlan(plan, **{**options, "writableRoots": (protected,)})
    with pytest.raises(sandbox.WindowsSandboxError, match="保真"):
        sandbox.windowsSandboxExecutionPlan(replace(plan, commandLine="synthetic different raw line"), **options)
    assert not list(Path(options["stateRoot"]).glob("*.json"))


def test_excessive_command_is_rejected_before_control_files(backend):
    options, plan = backend
    command = "echo " + "长" * 33000
    oversized = buildShellPlan(command, plan.cwd, environ=dict(plan.environment), analyze=False)
    with pytest.raises(sandbox.WindowsSandboxError, match="长度限制"):
        sandbox.windowsSandboxExecutionPlan(oversized, **options)
    assert not list(Path(options["stateRoot"]).glob("*.json"))


def test_clean_home_protects_missing_private_roots_without_creating_them(backend, tmp_path):
    options, plan = backend
    home = tmp_path / "user" / ".ruocun"
    existing = home / "sessions"
    existing.mkdir(parents=True)
    missing = [home / "permissions", home / "runtime"]
    state = home / "sandbox" / "control"
    wrapped = sandbox.windowsSandboxExecutionPlan(
        plan, **{**options, "stateRoot": str(state)}, protectedRoots=tuple(map(str, [existing, *missing])))
    config = json.loads(Path(wrapped.argv[1]).read_bytes())
    denied = set(map(Path, config["filesystem"]["deniedPaths"]))
    assert {home, state, existing} <= denied
    assert all(not path.exists() and path not in denied for path in missing)
    assert set(config["filesystem"]["readwritePaths"]) == {
        options["writableRoots"][0], options["tempRoot"], options["cacheRoot"]}


@pytest.mark.parametrize("capture", [True, False])
def test_unconfirmed_mxc_diagnosis_never_authorizes_a_replay(backend, monkeypatch, capture):
    from ruocun.platform.process_tree import ShellLaunchUnconfirmed

    options, plan = backend
    failure = (b'\n{"error":{"code":"backend_error","message":"failed to create the process security environment: '
               b'CreateProcessSecurityEnvironment failed (HRESULT = 0x80070005)"}}\n')
    calls = []

    def execute(argv, *args, onChunk, captureOutput, **kwargs):
        if argv[1] == "--probe":
            return b"", b"", 0, False, False
        calls.append("launch")
        for i in range(0, len(stderr), 7):
            onChunk(1, stderr[i:i + 7])
        return b"", stderr if captureOutput else b"", 4294967295, False, False

    monkeypatch.setattr(process_tree, "run_managed", execute)
    for stderr in (failure, b"synthetic 0x80070005", failure + b"synthetic", b""):
        calls.clear()
        wrapped = sandbox.windowsSandboxExecutionPlan(plan, **options)
        with pytest.raises(ShellLaunchUnconfirmed) as caught:
            run_foreground_plan(wrapped, threading.Event(), captureOutput=capture)
        assert calls == ["launch"]
        assert caught.value.mxc_psec_denied is (stderr == failure)
        assert "synthetic" not in str(caught.value)
