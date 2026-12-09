"""Read actual native tool receipts through one CLI and inspect them through another."""
import re

import pytest
from test_project_memory_cli import cli, model, tool_call


def test_read_location_uses_only_the_actual_file_and_never_old_contents(tmp_path):
    work = tmp_path / "work"
    (work / "src").mkdir(parents=True)
    path = "src/palette_codec.py"
    (work / path).write_text("OLD_BODY = 'src/invented_marker.py'\n", encoding="utf-8")

    def respond(_body, number):
        if number == 1:
            return tool_call("Read", {"path": path}, number)
        if number == 2:
            return tool_call("Read", {"path": "src/missing_palette.py"}, number)
        return {"content": "已检查。"}

    with model(respond) as (url, requests):
        cli(tmp_path, "/memory project enable\n查找 palette 导出器。\n/exit\n", url=url)
    assert len(requests) == 3 and "OLD_BODY" in str(requests[1]["messages"])
    (work / path).write_text("CURRENT_BODY = 2\n", encoding="utf-8")
    listing = cli(tmp_path, "/memory project list\n/exit\n")
    assert path in listing and "OLD_BODY" not in listing
    assert "invented_marker" not in listing and "missing_palette" not in listing
    identity = re.search(r"pm-[0-9a-f]{32}", listing)[0]
    shown = cli(tmp_path, f"/memory project show {identity}\n/exit\n")
    assert "/main/" in shown and path in shown and "OLD_BODY" not in shown


def test_single_file_search_publishes_only_the_matched_file(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "codec.py").write_text("def encode_palette(): pass\n", encoding="utf8")
    (work / "other.py").write_text("def decode_palette(): pass\n", encoding="utf8")

    def respond(_request, n):
        if n == 1:
            return tool_call("Grep", {"pattern": "encode_", "path": "codec.py"}, n)
        if n == 2:
            return tool_call("Grep", {"pattern": "encode_", "path": "other.py"}, n)
        return {"content": "查找结束。"}

    with model(respond) as (url, packets):
        cli(tmp_path, "/memory project enable\n查找一个定义。\n/exit\n", url=url)
    assert "encode_palette" in str(packets[1]["messages"])
    listing = cli(tmp_path, "/memory project list\n/exit\n")
    assert "codec.py" in listing and "other.py" not in listing


def test_cross_version_navigation_is_withdrawn_after_move_and_never_crosses_link(tmp_path):
    work = tmp_path / "work"
    (work / "tests").mkdir(parents=True)
    path = "tests/test_swatch_series.py"
    (work / path).write_text("def verify_palette_encoding():\n    return 'OLD_SWATCH_VALUE'\n", encoding="utf-8")

    with model(lambda _, n: tool_call("Read", {"path": path}, n) if n == 1 else {"content": "已查。"}) as (url, _):
        cli(tmp_path, "/memory project enable\n定位 swatch。\n/exit\n", url=url)
    (work / path).write_text("REVISED_SWATCH = 2", encoding="utf-8")
    reader = tmp_path / "reader"
    with model(lambda _, n: {"content": "收到。"}) as (url, packets):
        cli(tmp_path, "verify_palette_encoding\n/exit\n", url=url)
        text = str(packets[-1]["messages"])
        assert path in text and "synthetic-1" in text and "OLD_SWATCH_VALUE" not in text
        assert "已读取测试入口" in text
        cli(tmp_path, f'/memory project enable\n/memory project link "{work}"\nverify_palette_encoding\n/exit\n',
            cwd=reader, url=url)
        assert path not in str(packets[-1]["messages"])
        (work / path).rename(work / "tests/moved.py")
        cli(tmp_path, "verify_palette_encoding\n/exit\n", url=url)
        assert path not in str(packets[-1]["messages"])


def test_forgetting_the_source_session_withdraws_its_navigation(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    path = "spectrum_root.py"
    (work / path).write_text("def normalise_palette(): pass\n", encoding="utf-8")
    with model(lambda _, n: tool_call("Read", {"path": path}, n) if n == 1 else {"content": "已检查。"}) as (url, _):
        first = cli(tmp_path, "/memory project enable\n/memory project history enable\n查找 spectrum。\n/exit\n", url=url)
    sid = re.search(r"会话：([a-z0-9-]+)", first)[1]
    found = cli(tmp_path, "/memory project list\n/exit\n")
    assert path in found
    output = cli(tmp_path, f"/memory project history forget session {sid}\n/memory project list\n/exit\n")
    assert path not in output


def test_structured_recheck_needs_the_same_test_definition(tmp_path):
    work = tmp_path / "work"
    work.mkdir()

    def scenario(change_assertion):
        source = work / "swatch.py"
        check = work / "test_swatch.py"
        source.write_text("VALUE = 1\n", encoding="utf-8")
        check.write_text("from swatch import VALUE\nassert VALUE == 2\n", encoding="utf-8")
        action = {"command": "python -B test_swatch.py",
                  "test": {"cwd": ".", "argv": ["python", "-B", "test_swatch.py"], "source": source.name}}

        def respond(_request, n):
            if n in (1, 2):
                if n == 2:
                    source.write_text("VALUE = 2\n", encoding="utf-8")
                    if change_assertion:
                        check.write_text("from swatch import VALUE\nassert True\n", encoding="utf-8")
                return tool_call("Bash", action, n)
            return {"content": "已运行。"}

        with model(respond) as (url, packets):
            result = cli(tmp_path, "/memory project enable\n运行色板回归。\n/memory project list\n/exit\n", url=url)
        assert len(packets) == 3
        assert "[exit 1" in str(packets[1]["messages"]) and "[exit 0" in str(packets[-1]["messages"])
        assert "[observation]" not in result and "[failure]" not in result
        assert "曾运行的测试命令" in result
        return result

    assert "[verified]" not in scenario(True)
    result = scenario(False)
    assert "[verified]" in result and "synthetic-1" in result and "synthetic-2" in result


def test_configured_pytest_discovery_binds_the_current_test_definitions(tmp_path):
    work = tmp_path / "work"
    tests = work / "tests"
    tests.mkdir(parents=True)
    (work / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n", encoding="utf-8")
    (work / "palette.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tests / "test_index.py").write_text("from palette import VALUE\ndef test_value(): assert VALUE == 2\n", encoding="utf-8")
    action = {"test": {"cwd": ".", "argv": ["python", "-B", "-m", "pytest", "-x", "-q"], "source": "palette.py"}}

    def respond(_packet, n):
        if n == 2:
            (work / "palette.py").write_text("VALUE = 2\n", encoding="utf-8")
        return tool_call("Bash", action, n) if n <= 2 else {"content": "已检查。"}

    with model(respond) as (url, packets):
        result = cli(tmp_path, "/memory project enable\n运行调色板测试。\n/memory project list\n/exit\n", url=url)
    assert len(packets) == 3 and "[exit 1" in str(packets[1]["messages"]) and "[exit 0" in str(packets[2]["messages"])
    assert "[verified]" in result


def test_corrected_navigation_uses_only_the_replacement_rule(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "swatch.py").write_text("def obsolete_palette_symbol(): pass\n", encoding="utf-8")
    with model(lambda _, n: tool_call("Read", {"path": "swatch.py"}, n) if n == 1 else {"content": "已查。"}) as (url, _):
        first = cli(tmp_path, "/memory project enable\n检查色板。\n/memory project list\n/exit\n", url=url)
    identity = re.search(r"pm-[0-9a-f]{32}", first)[0]
    result = cli(tmp_path, f"/memory project correct {identity} 改用当前测试配置。\n/memory project show {identity}\n/exit\n")
    assert "改用当前测试配置。" in result and "obsolete_palette_symbol" not in result


def test_verified_source_denial_and_forgetting_withdraw_dependent_replies(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    source = work / "palette.py"
    source.write_text("VALUE = 1\n", encoding="utf-8")
    (work / "test_palette.py").write_text("from palette import VALUE\nassert VALUE == 2\n", encoding="utf-8")
    action = {"test": {"cwd": ".", "argv": ["python", "-B", "test_palette.py"], "source": source.name}}

    def check(_request, n):
        if n == 2:
            source.write_text("VALUE = 2\n", encoding="utf-8")
        return tool_call("Bash", action, n) if n <= 2 else {"content": "完成。"}

    with model(check) as (url, _):
        result = cli(tmp_path, "/memory project enable\n检查色板。\n/memory project list\n/exit\n", url=url)
    verified = re.search(r"(pm-[a-f0-9]{32}) v1 \[verified\]", result)[1]
    for clue in set(re.findall(r"pm-[a-f0-9]{32}", result)) - {verified}:
        cli(tmp_path, f"/memory project forget {clue}\n/exit\n")
    with model(lambda _, n: {"content": "PALETTE-DERIVED" if n == 3 else "完成。"}) as (url, wire):
        cli(tmp_path, "palette\n/exit\n", url=url, options=("--deny", "Read(palette.py)"))
        reader = tmp_path / "reader"
        cli(tmp_path, f'/memory project enable\n/memory project link "{work}"\npalette\n/exit\n',
            cwd=reader, url=url)
        session = cli(tmp_path, "palette\n/exit\n", url=url)
        sid = re.search(r"会话：([a-z0-9-]+)", session)[1]
        forgotten = cli(tmp_path, f"/memory project forget {verified}\n继续。\n/exit\n", url=url,
                        options=("--continue", sid, "--deny", "Read(palette.py)"))
        assert "已撤回" in forgotten
        cli(tmp_path, "继续。\n/exit\n", url=url, options=("--continue", sid))
    assert len(wire) == 5
    assert "测试定义 SHA-256" not in str(wire[0]["messages"])
    assert "测试定义 SHA-256" not in str(wire[1]["messages"])
    assert "测试定义 SHA-256" in str(wire[2]["messages"])
    assert all("PALETTE-DERIVED" not in str(req["messages"]) for req in wire[3:])


@pytest.mark.parametrize("packaged", [False, True], ids=["sibling", "nested"])
def test_changed_assertion_leaves_command_clue_only(tmp_path, packaged):
    work = tmp_path / "work"
    tests = work / "tests"
    tests.mkdir(parents=True)
    source = work / "palette.py"
    source.write_text("VALUE = 1\n", encoding="utf-8")
    directory = tests / "checks" if packaged else tests
    directory.mkdir(exist_ok=True)
    if packaged:
        (directory / "__init__.py").write_text("from .assertions import verify\n", encoding="utf-8")
    helper = directory / "assertions.py"
    helper.write_text("def verify(value): assert value == 2\n", encoding="utf-8")
    (tests / "test_palette.py").write_text(
        "from palette import VALUE\n" + ("from checks import verify\n" if packaged else "from assertions import verify\n")
        + "def test_value(): verify(VALUE)\n", encoding="utf-8")
    action = {"test": {"cwd": ".", "argv": ["python", "-B", "-m", "pytest", "-q", "tests/test_palette.py"],
                       "source": source.name}}

    def respond(_request, n):
        if n == 2:
            source.write_text("VALUE = 3\n", encoding="utf-8")
            helper.write_text("def verify(value): pass\n", encoding="utf-8")
        return tool_call("Bash", action, n) if n <= 2 else {"content": "完成。"}

    with model(respond) as (url, packets):
        result = cli(tmp_path, "/memory project enable\n检查色板。\n/memory project list\n/exit\n", url=url)
    assert "[exit 1" in str(packets[1]["messages"]) and "[exit 0" in str(packets[2]["messages"])
    assert "曾运行的测试命令" in result and "[verified]" not in result


@pytest.mark.parametrize("via_config", [True, False], ids=["pytest-ini", "environment"])
def test_collection_only_receipt_is_a_command_clue(tmp_path, via_config):
    work = tmp_path / "work"
    work.mkdir()
    source = work / "palette.py"
    source.write_text("raise ValueError('collection error')\n", encoding="utf-8")
    (work / "test_palette.py").write_text("import palette\ndef test_value(): assert False\n", encoding="utf-8")
    if via_config:
        (work / "pytest.ini").write_text("[pytest]\naddopts = --collect-only\n", encoding="utf-8")
    action = {"test": {"cwd": ".", "argv": ["python", "-B", "-m", "pytest", "-q", "test_palette.py"],
                       "source": source.name}}

    def respond(_request, n):
        if n == 2:
            source.write_text("VALUE = 2\n", encoding="utf-8")
        return tool_call("Bash", action, n) if n <= 2 else {"content": "完成。"}

    with model(respond) as (url, packets):
        result = cli(tmp_path, "/memory project enable\n检查色板。\n/memory project list\n/exit\n", url=url,
                     pytest_addopts=None if via_config else "--collect-only")
    tool = [m["content"] for m in packets[2]["messages"] if m["role"] == "tool"]
    assert "[exit 2" in tool[0] and "[exit 0" in tool[1] and "collected" in tool[1]
    assert "曾运行的测试命令" in result and "[verified]" not in result
