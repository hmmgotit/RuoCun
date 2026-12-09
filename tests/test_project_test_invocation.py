import re

import pytest
from test_project_memory_cli import cli, model, tool_call

from ruocun.memory.project_test_invocation import (
    PIPE_ATTEMPT,
    PIPE_FAILURE,
    observed_pytest,
)


@pytest.mark.parametrize("command", [
    "echo '1 passed in 1.0s'", "pytest -q | cat; echo done", "cd ../other && pytest",
    "pytest /outside/test_private.py", "pytest ../test_private.py", "pytest --collect-only",
    "pytest -p other_plugin", "pytest -q --token=synthetic-other", "pytest -q > report",
    "pytest -q inner/source.py", "pytest -q | sed -n '2,5p'",
])
def test_nonportable_or_unsigned_command_is_omitted(command):
    assert observed_pytest(command, "/project", 0, "1 passed in 0.01s") is None


def test_masked_shell_pipeline_cannot_attest_the_pytest_exit():
    command = "cd /project && python -m pytest -q tests/test_glow.py -k 'glow or lunar' 2>&1 | tail -20"
    failed = observed_pytest(command, "/project", 0, "1 failed, 1 passed, 2 subtests passed in 0.01s")
    passed = observed_pytest(command, "/project", 0, "2 passed, 2 subtests passed in 0.01s")
    assert failed.exit_code is passed.exit_code is None
    assert (failed.condition, passed.condition) == (PIPE_FAILURE, PIPE_ATTEMPT)
    assert failed.targets == ("tests/test_glow.py",)
    assert failed.argv[-2:] == ("-k", "glow or lunar")
    assert observed_pytest(command, "/project", 0, "pytest: command not found") is None
    direct = observed_pytest("pytest -q tests/test_glow.py", "/project", 1, "1 failed in 0.01s")
    assert (direct.exit_code, direct.condition) == (1, "[exit 1]")


def test_real_raw_pytest_source_is_scoped_and_withdrawn(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "test_glow.py").write_text("def test_glow(): assert 2 + 2 == 4\n", encoding="utf8")
    action = {"command": "python -m pytest -q test_glow.py", "timeout_ms": 45000}
    with model(lambda _, n: tool_call("Bash", action, n) if n == 1 else {"content": "完成。"}) as (url, packets):
        result = cli(tmp_path, "/memory project enable\n/memory project history enable\n检查示例。\n/exit\n", url=url)
        assert "1 passed" in str(packets[1]["messages"])
        sid = re.search(r"会话：([a-z0-9-]+)", result)[1]
        denied = cli(tmp_path, "/memory project list\n/exit\n", options=("--deny", "Read(test_glow.py)"))
        listed = cli(tmp_path, "/memory project list\n/exit\n")
        assert "曾运行的测试命令" not in denied and "曾运行的测试命令" in listed
        assert "[verified]" not in listed
        forgotten = cli(tmp_path, f"/memory project history forget session {sid}\n/memory project list\n/exit\n")
        assert "曾运行的测试命令" not in forgotten
