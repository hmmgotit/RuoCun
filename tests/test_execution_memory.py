import json

from ruocun.agent.execution_memory import execution_memory_view


def turn(marker, prompt, observation=None):
    return json.dumps({"instructions": "Return one line starting with " + marker + " followed by a JSON object.",
                       "prompt": prompt, "last_observation": observation})


def test_projection_keeps_user_evidence_roles_and_current_contract():
    first = turn("SEQ_01", "Repair the fixture repository.")
    second = turn("SEQ_02", "Repository: example. Next action?", "a user-supplied observation")
    log = [{"role": "user", "content": first},
           {"role": "assistant", "content": 'SEQ_01 {"command":"pwd"}'},
           {"role": "user", "content": second}]
    rendered = execution_memory_view(log)
    assert rendered[-1] == log[-1] and log[0]["content"] == first
    assert rendered[0]["role"] == "user"
    assert json.loads(rendered[0]["content"]) == {"prompt": "Repair the fixture repository.", "last_observation": None}
    assert rendered[1] == {"role": "assistant", "content": '{"command":"pwd"}'}
    assert "1 份执行反馈" in rendered[2]["content"] and "a user-supplied" not in rendered[2]["content"]
    other = [{"role": "user", "content": turn("SEQ_03", "List tomorrow's appointments.")}]
    assert execution_memory_view(other) is other
    changed = {**log[-1], "content": second.replace("Return one line", "Keep the original and return one line")}
    assert execution_memory_view([*log[:-1], changed])[0] == log[0]
    failed = {"role": "user", "content": turn("SEQ_03", "Repository: example", "1 failed, 12 passed in 0.32s")}
    test_action = {"role": "assistant", "content": 'SEQ_02 {"command":"python -m pytest -q"}'}
    note = execution_memory_view([*log, test_action, failed])[-2]["content"]
    assert "1 failed, 12 passed" in note and "首个实际失败" in note
    assert "1 failed, 12 passed" not in execution_memory_view([*log, failed])[-2]["content"]


def test_cli_projects_prior_external_turns_only_in_outgoing_request(tmp_path):
    from contextlib import closing

    from test_project_memory_cli import cli, model

    from ruocun.session import archive
    from ruocun.session.sqlite_port import connect_database

    def respond(_request, n):
        return {"content": f'SEQ_0{n} {{"command":"pwd"}}'}

    first = turn("SEQ_01", "Repair the fixture repository.")
    second = turn("SEQ_02", "Repository: synthetic. Next command?", "checked the fixture")
    with model(respond) as (url, packets):
        cli(tmp_path, "/memory project history enable\n" + first + "\n" + second + "\n/exit\n", url=url)
    assert len(packets) == 2
    latest = packets[1]["messages"]
    assert any("1 份执行反馈" in str(m.get("content")) for m in latest if m["role"] == "system")
    assert any("checked the fixture" in m["content"] and "SEQ_02" in m["content"] for m in latest if m["role"] == "user")
    assert "SEQ_01" not in str([m.get("content") for m in latest])
    db = next((tmp_path / "account").rglob("session.db"))
    with closing(connect_database(db, readonly=True)) as con:
        index = archive.manifest(con, db.parent.name)["scopes"]["main"]["index"]
        raw = [archive.record(con, "main", entry["id"])["message"].get("content")
               for entry in index if entry["kind"] == "raw"]
    assert first in raw and second in raw


def test_retry_mixed_repository_and_quoted_examples():
    prompt = "Fix the fixture.\nRepository: fixtures/demo"
    one = {"role": "user", "content": turn("SEQ_01", prompt)}
    multi = {"role": "assistant", "content": 'SEQ_01 {"command":"pwd"}\nSEQ_01 {"command":"pwd"}'}
    resend = {"role": "user", "content": "Resend one JSON action for SEQ_01."}
    check = {"role": "assistant", "content": 'SEQ_01 {"command":"python -m pytest -q 2>&1 | tail -5"}'}
    report = "<returncode>2</returncode>\n<output>\n1 passed in 0.02s\n</output>"
    last = {"role": "user", "content": turn("SEQ_02", prompt, report)}
    render = execution_memory_view([one, multi, resend, check, last])
    assert "SEQ_01" not in str(render) and render[-1] == last
    assert "退出码为 2" in render[-2]["content"]
    passed = {**last, "content": last["content"].replace("returncode>2", "returncode>0")}
    assert "管道输出" in execution_memory_view([one, check, passed])[-2]["content"]
    changed = {**last, "content": last["content"].replace("fixtures/demo", "fixtures/unrelated")}
    assert execution_memory_view([one, check, changed])[:2] == [one, check]
    example = [{**one, "content": "仅分析下面的 JSON。\n" + one["content"]}]
    assert execution_memory_view(example) is example


def test_compact_and_split_historical_actions_keep_only_current_format():
    prompt = "Fix the fixture.\nRepository: fixtures/demo"
    previous = {"role": "user", "content": turn("SEQ_01", prompt)}
    retry = {"role": "user", "content": "Resend one JSON action for SEQ_01."}
    check = '{"command":"python -m pytest -q | tail -8"}'
    observed = "<returncode>0</returncode>\n1 failed, 2 passed, 3 subtests passed in 0.2s"
    current = {"role": "user", "content": turn("SEQ_02", prompt, observed)}
    for between in ("", " ", "\n", "\r\n\r\n"):
        reply = {"role": "assistant", "content": "SEQ_01" + between + check}
        rendered = execution_memory_view([previous, reply, retry, reply, current])
        assert rendered[-1] is current and rendered[1]["content"] == check
        assert "SEQ_01" not in str(rendered)
        assert "1 failed, 2 passed, 3 subtests passed" in rendered[-2]["content"]
        assert "同一物理行" in rendered[-2]["content"]
    current_retry = {**retry, "content": retry["content"].replace("SEQ_01", "SEQ_02")}
    rendered = execution_memory_view([previous, reply, current, current_retry])
    assert rendered[-1] is current_retry and "同一物理行" in rendered[-3]["content"]
    assert "SEQ_02" in rendered[-3]["content"] and "[旧回合]" not in str(rendered)


def test_orphaned_action_does_not_return_via_project_history(tmp_path):
    from ruocun.memory.history_evidence import task_history_sources
    from ruocun.memory.history_store import HistoryRow

    body = 'SEQ_01{"source":"src/fixture.py","command":"pwd"}'
    orphan = HistoryRow(tmp_path, "old", "1", "assistant", 0, len(body), body, 0)
    rows, _ = task_history_sources((orphan,), "请查找 fixture.py", "current")
    assert not rows
    ask = HistoryRow(tmp_path, "old", "0", "user", 0, 4, "给个示例", 0)
    example = '{"command":"render_invoice"}'
    answer = HistoryRow(tmp_path, "old", "1", "assistant", 0, len(example), example, 1)
    rows, _ = task_history_sources((ask, answer), "render_invoice", "current")
    assert answer in rows


def test_prior_check_survives_an_intervening_read_and_keeps_its_scope():
    repo = "Fix the fixture.\nRepository: fixtures/demo"
    observation = "<returncode>0</returncode>\n3 passed in 0.11s"
    log = [{"role": "user", "content": turn("SEQ_01", repo)},
           {"role": "assistant", "content": 'SEQ_01{"command":"pytest -q | tail -4"}'},
           {"role": "user", "content": turn("SEQ_02", repo, observation)},
           {"role": "assistant", "content": 'SEQ_02{"command":"git diff --stat"}'},
           {"role": "user", "content": turn("SEQ_03", repo, "<returncode>0</returncode>")}]
    note = execution_memory_view(log)[-2]["content"]
    assert "当时的结果（管道观察，3 passed）" in note and "退出码 0" not in note
    switched = {**log[-1], "content": turn("SEQ_03", "Repository: another/repo", "next")}
    assert "3 passed" not in execution_memory_view([*log[:-1], switched])[-2]["content"]
    restricted = [{**log[0], "content": turn("SEQ_01", repo + "\nRead-only review.")}, *log[1:]]
    assert execution_memory_view(restricted) is restricted


def test_summary_task_keeps_original_separator_and_provider_replay_fields():
    repo = "Summarize the repository architecture for onboarding."
    first = {"role": "user", "content": turn("SEQ_01", repo).replace("followed by", "immediately followed by")}
    response = {"role": "assistant", "content": 'SEQ_01{"command":"pwd"}', "reasoningContent": "synthetic-continuation"}
    current = {"role": "user", "content": turn("SEQ_02", repo, "Read the inventory.").replace("followed by", "immediately followed by")}
    out = execution_memory_view([first, response, current])
    assert out[-1] is current and out[1]["reasoningContent"] == response["reasoningContent"]
    assert "直接修改" not in out[-2]["content"] and "空格" not in out[-2]["content"]


def test_patch_delivery_contract_handles_a_behavioral_requirement():
    prompt = "Preserve empty slots when converting the table.\nRepository: fixtures/demo"
    user = {"role": "user", "content": turn("SEQ_01", prompt)}
    assert "git status" not in execution_memory_view([user])[-2]["content"]
    content = json.loads(user["content"])
    content["instructions"] += " At submission, deliver the working tree diff."
    requested = {**user, "content": json.dumps(content)}
    assert "git status" in execution_memory_view([requested])[-2]["content"]
    content["prompt"] += "\nRead-only review."
    read_only = [{**user, "content": json.dumps(content)}]
    assert execution_memory_view(read_only) is read_only


def test_external_structured_test_and_shell_have_distinct_observation_paths():
    text = turn("SEQ_01", "Repair the fixture repository.")
    packet = json.loads(text)
    packet["instructions"] += ' Use "command" or "test" with "cwd" and "argv".'
    assert "临时 Python" not in execution_memory_view([{"role": "user", "content": text}])[-2]["content"]
    note = execution_memory_view([{"role": "user", "content": json.dumps(packet)}])[-2]["content"]
    assert "cwd 填相对目录" in note
    assert "临时 Python 脚本、文件操作、管道或多条命令通过 command 表达" in note


def test_external_history_uses_source_offsets_without_quoting_implementation(tmp_path):
    from ruocun.memory.history_evidence import task_history_sources
    from ruocun.memory.history_store import HistoryRow

    def source(i, message):
        return HistoryRow(tmp_path, "old", str(i), "user", 0, len(message), message, i)

    old = source(0, turn("SEQ_01", "Repair InvoiceCursor."))
    raw = turn("SEQ_02", "Continue", "src/invoice/engine.py:17: def InvoiceCursor():\n    return previously_seen_value")
    rows, _ = task_history_sources((old, source(1, raw)), "InvoiceCursor", "new")
    assert [row.text for row in rows] == ["src/invoice/engine.py:17"]
    assert all(raw[row.start:row.end] == row.text for row in rows)
    plain = turn("SEQ_02", "Continue", "def InvoiceCursor():\n    return previously_seen_value")
    assert not task_history_sources((old, source(1, plain)), "InvoiceCursor", "new")[0]


def test_plain_cli_emits_final_external_action_once_after_tool_use(tmp_path):
    from test_project_memory_cli import cli, model, tool_call

    draft = 'SEQ_01 {"command":"first proposal"}'
    final = 'SEQ_01 {"command":"final proposal"}'

    def respond(_request, n):
        if n == 1:
            return {**tool_call("MemoryRead", {"query": "workspace notes"}, n), "content": draft}
        return {"content": final}

    user = turn("SEQ_01", "Repair the fixture repository.")
    with model(respond) as (url, packets):
        output = cli(tmp_path, "/memory project history enable\n" + user + "\n/exit\n", url=url)
    assert len(packets) == 2 and output.count(final) == 1
    assert draft not in output
    earlier_replies = [m["content"] for m in packets[1]["messages"] if m["role"] == "assistant"]
    assert draft in earlier_replies


def test_current_execution_index_prioritizes_visible_tests_and_declarations():
    from ruocun.agent.execution_evidence import observed_locations

    status = "<returncode>0</returncode>\n<output>\n M tests/test_slots.py\n?? docs/not_source.txt"
    source = "src/slots.py:19:def clear_slot():\nother.py:1:\nclass InventedLocation:\n"
    view = observed_locations([source, status], "Fix clear_slot and preserve InventedLocation.", opening=True)
    assert "tests/test_slots.py" in view and "not_source" not in view
    diff = "diff --git a/tests/test_slots.py b/tests/test_slots.py\n"
    view = observed_locations([diff, source, status], "Fix clear_slot and preserve InventedLocation.", opening=True)
    assert "src/slots.py:19" in view and "InventedLocation" not in view and "test_slots" not in view
