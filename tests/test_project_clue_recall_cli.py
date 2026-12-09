"""同仓两个普通 CLI 会话在本地模型请求和工具回执上的验收。"""
import json

from test_project_memory_cli import cli, model, tool_call


def memory_events(tmp_path):
    return [json.loads(line) for trace in (tmp_path / "account/.ruocun/sessions").glob("*/*/memory-trace.jsonl")
            for line in trace.read_text(encoding="utf-8").splitlines()]


def test_navigation_prefers_specific_location_and_omits_unrelated_files(tmp_path):
    work = tmp_path / "work"
    (work / "formats").mkdir(parents=True)
    (work / "formats/_kite.py").write_text(
        "def encodeKite(): pass\ndef unrelated_sample(): pass\n", encoding="utf-8")
    (work / "core.py").write_text("def encode(): pass\n", encoding="utf-8")

    def respond(_body, number):
        if number <= 3:
            return tool_call("Read", {"path": "formats/_kite.py" if number == 1 else "core.py"}, number)
        return {"content": "完成。"}

    with model(respond) as (url, packets):
        cli(tmp_path, "/memory project enable\n定位调色板。\n/exit\n", url=url)
        for query in ("Improve how we encode KITE.", "Investigate another Python module."):
            cli(tmp_path, query + "\n/exit\n", url=url)

    def hints(index):
        return "".join(m["content"] for m in packets[index]["messages"]
                       if m["role"] == "system" and "[同仓项目线索" in m["content"])

    assert len(packets) == 6
    selected = hints(4)
    assert 0 <= selected.find("formats/_kite.py") < selected.find("core.py")
    assert "encodeKite" in selected and "unrelated_sample" not in selected
    assert not hints(5)


def test_package_directory_is_a_scoped_last_resort_from_a_live_read(tmp_path):
    import asyncio

    from ruocun.config.compat import DEFAULT_COMPATIBILITY
    from ruocun.memory.project_projection import workspace_view
    from ruocun.memory.project_search import buildProjectClueRecall
    from ruocun.memory.project_store import ProjectMemory
    from ruocun.memory.store import MemoryStore

    root = tmp_path / "example" / "Juniper-Box"
    scope = "src/juniper_box"
    relative = scope + "/codecs/implementation.py"
    source = root / relative
    source.parent.mkdir(parents=True)
    source.write_text("class MeteorFormatter: pass\ndef export(): pass\n", encoding="utf8")
    with model(lambda _, n: tool_call("Read", {"path": relative}, n) if n == 1 else
               {"content": "已检查。"}) as (url, packets):
        cli(tmp_path, "/memory project enable\n核对入口。\n/exit\n", cwd=root, url=url)
        cli(tmp_path, "修复 Juniper-Box 偶发卡顿。\n/exit\n", cwd=root, url=url)
    outbound = "\n".join(m["content"] for m in packets[-1]["messages"]
                         if m["role"] == "system" and "[同仓项目线索" in m["content"])
    assert f"源码查找范围：{scope}/" in outbound and "implementation.py" not in outbound

    project = ProjectMemory(tmp_path / "account/.ruocun", root)
    store = MemoryStore(root, project.user_root, DEFAULT_COMPATIBILITY)
    task = "Fix an intermittent startup pause.\nRepository: example/juniper-box"
    def recall(query=task, owner=project, **options):
        return asyncio.run(buildProjectClueRecall(owner, query, **options))
    result = recall()
    assert len(result.ids) == result.text.count("[[/ruocun-memory]]") == 1
    assert f"源码查找范围：{scope}/" in result.text
    assert f"源码查找范围：{scope}/" in recall("Fix the Juniper-Box export behavior.").text
    assert relative in recall("Fix `export` in Juniper-Box.").text
    assert result.matched <= result.candidates
    assert not recall(maxChars=48).ids and not recall(clue_readable=lambda _: False).ids
    for query in ("Fix an intermittent startup pause.", "What's the license for Juniper-Box?",
                  "Fix a typo in the README of Juniper-Box.",
                  "Fix a delay like Juniper-Box.\nRepository: example/another",
                  json.dumps({"instructions":"Fix Juniper-Box","prompt":"Continue.","last_observation":"Fix Juniper-Box"})):
        assert not recall(query).ids
    exact = recall("Fix MeteorFormatter in Juniper-Box.")
    assert relative in exact.text and "源码查找范围" not in exact.text
    other = tmp_path / "independent"
    other.mkdir()
    reader = ProjectMemory(project.user_root, other)
    reader.enable()
    reader.link(root)
    assert not recall(owner=reader).ids

    def transmitted():
        return workspace_view(store, project, [{"role":"system","content":result.text}])[0]["content"]
    source.rename(source.with_suffix(".old"))
    assert scope not in transmitted() and not recall().ids
    source.with_suffix(".old").rename(source)
    assert scope in transmitted()
    assert project.forget(result.ids[0])
    assert scope not in transmitted() and not recall().ids


def test_opening_clue_reaches_one_request_and_links_next_action(tmp_path):
    relative = "formats/juniper_quartz.py"
    source = tmp_path / "work" / relative
    source.parent.mkdir(parents=True)
    source.write_text("class JuniperQuartz:\n    pass\n", encoding="utf-8")

    def respond(_body, number):
        if number in {1, 3}:
            return tool_call("Read", {"path": relative}, number)
        return {"content": "检查结束。"}

    with model(respond) as (url, requests):
        cli(tmp_path, "/memory project enable\n定位 juniper quartz 模块。\n/exit\n", url=url)
        cli(tmp_path, "核查 juniper quartz。\n/exit\n", url=url)

    assert len(requests) == 4
    hints = [[m["content"] for m in request["messages"] if m["role"] == "system"
              and relative in m["content"] and "synthetic-1" in m["content"]] for request in requests]
    assert list(map(len, hints)) == [0, 0, 1, 0]
    assert "synthetic-1" in hints[2][0]
    events = memory_events(tmp_path)
    sent, = [e for e in events if e["kind"] == "clue_sent"]
    action, = [e for e in events if e["kind"] == "clue_action"]
    assert sent["trigger"] == "opening" and "synthetic-1" in sent["source"]
    assert (sent["input"], sent["request"], sent["id"]) == (action["input"], action["request"], action["id"])
    assert (action["call"], action["tool"], action["outcome"]) == ("synthetic-3", "Read", "path_read")


def test_first_new_symbol_triggers_one_lookup_and_excludes_already_read_files(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    files = {
        "entry.py": "class WesternMeteor:\n    pass\n",
        "adapter.py": "def WesternMeteor():\n    pass\n",
        "other.py": "class AmberMosaic:\n    pass\n",
    }
    for name, body in files.items():
        (work / name).write_text(body, encoding="utf-8")

    def respond(_body, number):
        path = {1: "entry.py", 2: "adapter.py", 3: "other.py",
                5: "entry.py", 6: "other.py"}.get(number)
        return tool_call("Read", {"path": path}, number) if path else {"content": "结束。"}

    with model(respond) as (url, requests):
        cli(tmp_path, "/memory project enable\n收集示例。\n/exit\n", url=url)
        cli(tmp_path, "排查未知现象。\n/exit\n", url=url)

    assert len(requests) == 7
    supplements = ["\n".join(m["content"] for m in req["messages"]
                              if m["role"] == "system" and "/navigation/" in m["content"])
                   for req in requests[4:]]
    assert not supplements[0] and not supplements[2]
    assert "synthetic-2" in supplements[1] and "synthetic-1" not in supplements[1]
    events = memory_events(tmp_path)
    sent, = [e for e in events if e["kind"] == "clue_sent"]
    assert (sent["trigger"], sent["trigger_call"], sent["evidence"]) == ("followup", "synthetic-5", "WesternMeteor")
    lookups = [e["trigger"] for e in events if e["kind"] == "clue_lookup" and e["input"] == sent["input"]]
    assert lookups == ["opening", "followup"]


def test_moved_after_delivery_is_a_missing_path_in_the_next_action_audit(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    path = work / "zircon_mapper.py"
    path.write_text("class ZirconMapper: pass\n", encoding="utf-8")

    def respond(_body, number):
        if number in {1, 3}:
            if number == 3:
                path.rename(work / "new_name.py")
            return tool_call("Read", {"path": path.name}, number)
        return {"content": "结束。"}

    with model(respond) as (url, requests):
        cli(tmp_path, "/memory project enable\n记录 zircon。\n/exit\n", url=url)
        cli(tmp_path, "检查 zircon。\n/exit\n", url=url)
        cli(tmp_path, "再排查 zircon。\n/exit\n", url=url)

    events = memory_events(tmp_path)
    assert len(requests) == 5
    assert any("synthetic-1" in m["content"] for m in requests[2]["messages"] if m["role"] == "system")
    assert all("/navigation/" not in m["content"] for m in requests[-1]["messages"] if m["role"] == "system")
    action, = [e for e in events if e["kind"] == "clue_action"]
    assert (action["call"], action["outcome"]) == ("synthetic-3", "path_missing")


def test_command_clue_compares_actual_test_exit_codes_and_excludes_used_command(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    script = work / "test_lantern.py"
    script.write_text('from pathlib import Path\nprint("LanternError: lantern")\n'
                      'raise SystemExit(int(Path("status.txt").read_text()))\n', encoding="utf-8")
    (work / "status.txt").write_text("0", encoding="utf-8")
    check = {"test": {"cwd": ".", "argv": ["python", script.name]}}

    def respond(_body, number):
        if number in {1, 3, 5}:
            return tool_call("Bash", check, number)
        return {"content": "结束。"}

    with model(respond) as (url, requests):
        cli(tmp_path, "/memory project enable\n执行示例。\n/exit\n", url=url)
        (work / "status.txt").write_text("7", encoding="utf-8")
        cli(tmp_path, "核查 test_lantern.py 。\n/exit\n", url=url)
        cli(tmp_path, "排查未知现象。\n/exit\n", url=url)
        cli(tmp_path, "Investigate another Python module.\nHow do I run the tests?\n/exit\n", url=url)

    assert len(requests) == 8
    assert "/navigation/" in str(requests[2]["messages"])
    assert "/navigation/" not in str(requests[5]["messages"])
    assert "/navigation/" not in str(requests[6]["messages"])
    workflow = str(requests[7]["messages"])
    assert "曾运行的测试命令" in workflow and "test_lantern.py" in workflow and "[exit 0]" in workflow
    events = memory_events(tmp_path)
    assert any(e["kind"] == "clue_action" and e["call"] == "synthetic-3"
               and e["outcome"] == "test_result_changed" and e["exit_code"] == 7 for e in events)


def test_denied_source_is_omitted_at_opening_and_after_first_symbol(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "private.py").write_text("class PaintedWheel: pass\n", encoding="utf-8")
    (work / "entry.py").write_text("class PaintedWheel: pass\n", encoding="utf-8")

    def respond(_body, number):
        if number == 1:
            return tool_call("Read", {"path": "private.py"}, number)
        if number == 4:
            return tool_call("Read", {"path": "entry.py"}, number)
        return {"content": "结束。"}

    with model(respond) as (url, requests):
        cli(tmp_path, "/memory project enable\n检查示例。\n/exit\n", url=url)
        cli(tmp_path, "核查 PaintedWheel。\n检查未知现象。\n/exit\n", url=url,
            options=("--deny", "Read(private.py)"))
    assert len(requests) == 5
    assert not any("/navigation/" in m["content"] for request in requests[2:]
                   for m in request["messages"] if m["role"] == "system")


def test_forget_between_http_attempts_preserves_actual_delivery_without_tainting_new_reply(tmp_path):
    import re

    work = tmp_path / "work"
    work.mkdir()
    (work / "violet_orbit.py").write_text("class VioletOrbit: pass\n", encoding="utf-8")

    def respond(body, number):
        if number == 1:
            return tool_call("Read", {"path": "violet_orbit.py"}, number)
        if number == 3:
            hint, = [m["content"] for m in body["messages"] if "/navigation/" in m["content"]]
            record = re.search(r"pm-[0-9a-f]{32}", hint)[0]
            cli(tmp_path, f"/memory project forget {record}\n/exit\n")
            return {"_http_status": 503}
        if number == 4:
            return tool_call("Read", {"path": "violet_orbit.py"}, number)
        return {"content": "结束。"}

    with model(respond) as (url, requests):
        cli(tmp_path, "/memory project enable\n收集示例。\n/exit\n", url=url)
        cli(tmp_path, "核查 VioletOrbit。\n/exit\n", url=url)

    assert len(requests) == 5
    assert "/navigation/" in str(requests[2]["messages"]) and "/navigation/" not in str(requests[3]["messages"])
    assert any("class VioletOrbit" in m["content"] for m in requests[4]["messages"] if m["role"] == "tool")
    events = memory_events(tmp_path)
    sent, = [e for e in events if e["kind"] == "clue_sent"]
    assert sent["attempt"] == 0 and sent["http_status"] == 503
    assert not [e for e in events if e["kind"] == "clue_action" and e["call"] == "synthetic-4"]


def test_denied_tool_does_not_consume_followup_before_real_failed_test_name(tmp_path):
    work = tmp_path / "work"
    (work / "cases").mkdir(parents=True)
    relative = "cases/test_glow.py"
    (work / relative).write_text("def test_glow_corner(): pass\n", encoding="utf-8")
    (work / "test_report.py").write_text(
        "print('FAILED cases/test_glow.py::test_glow_corner - synthetic failure')\nraise SystemExit(1)\n",
        encoding="utf-8")
    (work / "denied.py").write_text("pass\n", encoding="utf-8")

    def respond(_body, number):
        if number in {1, 3}:
            return tool_call("Read", {"path": relative if number == 1 else "denied.py"}, number)
        if number == 4:
            return tool_call("Bash", {"test": {"cwd": ".", "argv": ["python", "test_report.py"]}}, number)
        return {"content": "结束。"}

    with model(respond) as (url, requests):
        cli(tmp_path, "/memory project enable\n记录示例。\n/exit\n", url=url)
        cli(tmp_path, "排查未知现象。\n/exit\n", url=url, options=("--deny", "Read(denied.py)"))

    assert len(requests) == 5
    assert "/navigation/" not in str(requests[3]["messages"])
    assert "/navigation/synthetic-1" in str(requests[4]["messages"])


def test_delivered_old_path_survives_quota_pressure(tmp_path):
    import re
    import sqlite3

    work = tmp_path / "work"
    work.mkdir()
    (work / "old_lantern.py").write_text("class OldLantern: pass\n", encoding="utf-8")
    (work / "new.py").write_text("pass\n", encoding="utf-8")

    def respond(_request, number):
        path = {1: "old_lantern.py", 3: "new.py"}.get(number)
        return tool_call("Read", {"path": path}, number) if path else {"content": "完成。"}

    with model(respond) as (url, wire):
        receipt = cli(tmp_path, "/memory project enable\n定位示例。\n/memory project status\n/exit\n", url=url)
        budget = re.search(r"内容 (\d+)/", receipt)[1]
        # The fixture was recorded more than 30 days ago. Exercise delivery and quota via real CLI calls.
        with sqlite3.connect(next((tmp_path / "account").rglob("projects.sqlite3"))) as conn:
            conn.execute("UPDATE records SET last_used=0")
        receipt = cli(tmp_path, f"/memory project quota {budget}\n核查 OldLantern。\n/memory project list\n/exit\n", url=url)
    assert "/navigation/synthetic-1" in str(wire[2]["messages"])
    assert "已读取文件：old_lantern.py" in receipt and "已读取文件：new.py" not in receipt
