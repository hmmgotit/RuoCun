import asyncio
import os

from test_project_clue_recall_cli import memory_events
from test_project_memory_cli import cli, model, tool_call

from ruocun.agent.project_clue_recall import TaskClueRecall, _action_outcome
from ruocun.config.compat import DEFAULT_COMPATIBILITY
from ruocun.memory.project_clues import command_key, command_payload
from ruocun.memory.project_projection import workspace_view
from ruocun.memory.project_search import buildProjectClueRecall
from ruocun.memory.project_store import ProjectMemory
from ruocun.memory.project_test_invocation import PIPE_ATTEMPT, observed_pytest
from ruocun.memory.store import MemoryStore


def test_minimal_test_entry_uses_only_remaining_slots_and_live_authority(tmp_path):
    root = tmp_path / "synthetic" / "cobalt"
    root.mkdir(parents=True)
    (root / "ledger.py").write_text("class MoonLedger: pass\n", encoding="utf8")
    project = ProjectMemory(tmp_path / "home", root)
    project.enable()
    path = project.capture("ledger.py", source_id="synthetic/read", kind="path_clue",
                           source="ledger.py", source_hash="synthetic", condition="MoonLedger")
    old = observed_pytest("python -m pytest -q tests/test_ledger.py::test_old -k MoonLedger | tail -8",
                          "/repository", 0, "1 passed in 0.01s")
    assert old and old.condition == PIPE_ATTEMPT and old.exit_code is None
    command = project.capture(command_payload(".", old.argv), source_id="synthetic/step/command",
                              kind="command_clue", condition=old.condition)
    project.capture(command_payload("subproject", ["pytest", "-q"]), source_id="synthetic/nested",
                    kind="command_clue", condition="[exit 0]")
    project.capture(command_payload(".", ["pytest"]), source_id="synthetic/launch-error",
                    kind="command_clue", condition="[exit 127]")
    project.capture(command_payload(".", ["python", "test_ledger.py", "MoonLedger"]), source_id="synthetic/old-case",
                    kind="command_clue", condition="[exit 1]")
    task = "Fix the ledger rounding error in MoonLedger.\nRepository: synthetic/cobalt"

    def recall(query=task, owner=project, **options):
        return asyncio.run(buildProjectClueRecall(owner, query, **options))

    assert recall(maxItems=1).ids == (path,)
    foreign = "Fix MoonLedger in ledger.py.\nRepository: foreign/cobalt"
    assert not recall(foreign).ids and not recall("Investigate. " * 420 + foreign).ids
    assert recall("MoonLedger").ids[0] == path
    flow = TaskClueRecall(project, "synthetic-input", "Fix a delay.\nRepository: foreign/cobalt")
    assert not asyncio.run(flow.opening()).ids
    flow.observe(call_id="synthetic-call", tool="Read", content="", symbols=("MoonLedger",))
    assert not asyncio.run(flow.followup()).ids
    sent = recall()
    assert sent.ids == (path, command)
    assert "曾在项目根目录使用测试入口：python -m pytest" in sent.text
    assert "synthetic/step/command" in sent.text and "ledger.py" in sent.text
    for stale in ("tests/test_ledger.py", "test_old", "-k MoonLedger", "[exit", "passed", "通过"):
        assert stale not in sent.text
    for query in ("Explain how to fix an intermittent delay.", "Fix a typo in the README.",
                  "Fix startup in repo foreign/cobalt.", "Fix startup.\nRepository: synthetic/cobalt extra",
                  "Fix startup.\nRepository: foreign/cobalt", "Fix startup.\nRepository: synthetic/other"):
        assert not recall(query).ids
    assert recall("Fix startup.").ids == (command,)
    assert recall("How do I run the tests?", maxItems=1).ids == (command,)
    assert not recall(maxChars=35).ids
    other = tmp_path / "other"
    other.mkdir()
    linked = ProjectMemory(project.user_root, other)
    linked.enable()
    linked.link(root)
    assert not recall(query="Fix startup.", owner=linked).ids

    store = MemoryStore(root, project.user_root, DEFAULT_COMPATIBILITY)
    def wire():
        return workspace_view(store, project, [{"role": "system", "content": sent.text}])[0]["content"]
    project.command_readable = lambda work, cwd, args: False
    assert "python -m pytest" not in wire() and recall().ids == (path,)
    project.command_readable = lambda work, cwd, args: work == root and cwd == "." and args == old.argv
    assert "python -m pytest" in wire()
    assert project.forget(command)
    assert "python -m pytest" not in wire() and recall().ids == (path,)


def test_same_observed_entry_with_new_selector_has_its_own_audit_outcome(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    for test in ("test_moon", "test_comet"):
        (root / (test + ".py")).write_text(f"def {test}(): assert True\n", encoding="utf8")

    def respond(_body, n):
        if n in (1, 3):
            name = "test_moon.py" if n == 1 else "test_comet.py"
            return tool_call("Bash", {"command": "python -m pytest -q " + name}, n)
        return {"content": "已核验。"}

    with model(respond) as (url, packets):
        cli(tmp_path, "/memory project enable\n核验样例。\n/exit\n", cwd=root, url=url)
        cli(tmp_path, "修复启动异常。\n/exit\n", cwd=root, url=url)
    assert len(packets) == 4
    source, = (m["content"] for m in packets[2]["messages"] if "[同仓项目线索" in m.get("content", ""))
    assert "python -m pytest" in source and "test_moon.py" not in source
    action, = (item for item in memory_events(tmp_path) if item["kind"] == "clue_action")
    assert action["outcome"] == "test_entry_used" and action["exit_code"] == 0
    project = ProjectMemory(tmp_path / "account/.ruocun", root)
    old = project.get(action["id"])
    prior_key = command_key(".", ["python", "-m", "pytest", "-q", "test_moon.py"])
    new_key = command_key(".", ["python", "-m", "pytest", "-q", "test_comet.py"])
    assert _action_outcome(old, prior_key, prior_key, "", 1) == "test_result_changed"
    assert _action_outcome(old, new_key, new_key, "", 1) == "test_entry_used"
    assert _action_outcome(old, new_key, new_key, "", None) == "test_entry_attempt"
    assert _action_outcome(old, "", new_key, "", None) == "different_action"
    for key in (command_key("sub", ["python", "-m", "pytest"]), command_key(".", ["pytest"])):
        assert _action_outcome(old, key, key, "", 0) == "different_action"


def test_real_raw_entry_obeys_current_bash_and_source_permissions(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    (root / "test_ember.py").write_text("def test_old_flare(): assert 1 == 1\n", encoding="utf8")
    action = {"command": "python -m pytest -q test_ember.py::test_old_flare", "timeout_ms": 45000}
    with model(lambda _, n: tool_call("Bash", action, n) if n == 1 else {"content": "已检查。"}) as (url, packets):
        cli(tmp_path, "/memory project enable\n核验样例。\n/exit\n", cwd=root, url=url)
        assert "1 passed" in str(packets[1]["messages"])
        for options in ((), ("--deny", "Bash(PYTHON -m pytest:*)" if os.name == "nt"
                            else "Bash(python -m pytest:*)"), ("--deny", "Read(test_ember.py)"),
                        ("--ask", "Bash(python -m pytest)")):
            cli(tmp_path, "修复项目启动崩溃。\n/exit\n", cwd=root, url=url, options=options)
    openings = ["".join(m["content"] for m in body["messages"] if m["role"] == "system"
                        and "[同仓项目线索" in m["content"]) for body in packets[2:]]
    assert len(openings) == 4
    assert "曾在项目根目录使用测试入口：python -m pytest" in openings[0]
    assert "test_ember" not in openings[0] and "test_old_flare" not in openings[0]
    assert not any(openings[1:])
