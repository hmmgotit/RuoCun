"""普通 CLI 的结构化测试遵守真实命令的工作目录、返回码与权限规则。"""
from test_project_memory_cli import cli, model, tool_call


def test_structured_check_reports_child_status_in_requested_directory(tmp_path):
    work = tmp_path / "work"
    suite = work / "unit tests"
    suite.mkdir(parents=True)
    (suite / "test_receipt.py").write_text(
        'from pathlib import Path\nprint("synthetic-cwd=" + Path.cwd().name)\nraise SystemExit(7)\n',
        encoding="utf-8",
    )
    action = {"test": {"cwd": "unit tests", "argv": ["python", "test_receipt.py"],
                       "source": "absent.py"}}

    def respond(_request, number):
        return tool_call("Bash", action, number) if number == 1 else {"role": "assistant", "content": "完毕"}

    with model(respond) as (url, requests):
        cli(tmp_path, "运行项目检查。\n/exit\n", url=url)
    replies = [msg["content"] for msg in requests[-1]["messages"] if msg["role"] == "tool"]
    assert len(replies) == 1
    assert "synthetic-cwd=unit tests" in replies[0]
    assert "[exit 7," in replies[0]


def test_structured_check_obeys_existing_bash_denial(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "test_marker.py").write_text(
        'from pathlib import Path\nPath("ran.txt").touch()\n', encoding="utf-8")

    def respond(_request, number):
        return (tool_call("Bash", {"test": {"cwd": ".", "argv": ["python", "test_marker.py"]}}, number)
                if number == 1 else {"role": "assistant", "content": "完毕"})

    with model(respond) as (url, requests):
        cli(tmp_path, "执行项目测试。\n/exit\n", url=url, options=("--deny", "Bash(python:*)"))
    replies = [msg["content"] for msg in requests[-1]["messages"] if msg["role"] == "tool"]
    assert len(replies) == 1 and "拒绝" in replies[0]
    assert not (work / "ran.txt").exists()
