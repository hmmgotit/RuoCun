from dataclasses import replace

from ruocun.permissions.identity import deniedToolNames
from ruocun.tools.registry import ToolRegistry
from ruocun.tools.tool_search import toolSearchTool
from ruocun.tools.tools_for_mode import apiToolsForMode


def names(tools):
    return {tool["function"]["name"] for tool in tools}


def test_search_respects_whole_tool_permissions_without_activating_hidden_tools():
    registry = ToolRegistry()
    for name in ("DemoLater", "mcp__demo__inspect"):
        registry.register(replace(toolSearchTool, name=name, shouldDefer=not name.startswith("mcp__")))
    denied = deniedToolNames([" DemoLater ", "mcp__demo__inspect", "Read(private/**)", "LS", "Edit"])
    assert {"ListDir", "NotebookEdit"} <= denied and "Read" not in denied
    assert "ListDir" not in deniedToolNames(["ListDir"])
    assert not names(apiToolsForMode(registry, "normal", denied=denied))
    assert "已激活" not in registry.searchTools("demo", "zh", denied)
    assert "DemoLater" not in names(apiToolsForMode(registry, "normal"))
    found = registry.searchTools("demo", "zh", set())
    assert "DemoLater:" in found and "mcp__demo__inspect:" in found
    assert names(apiToolsForMode(registry, "normal")) == {"DemoLater", "mcp__demo__inspect"}


def test_cli_refreshes_menu_and_enforces_rejected_stale_tool_call(tmp_path):
    from test_project_memory_cli import cli, model, tool_call

    def respond(body, n):
        if n == 4 and "ListDir" not in names(body["tools"]):
            # Untrusted providers can still return a call absent from the advertised definitions.
            return tool_call("ListDir", {"path": "."}, n)
        return {"content": "完成。"}

    script = ("列出当前状态\n/permissions add deny Bash\n再看一次\n/permissions list\n"
              "/permissions remove deny Bash\n恢复后再看\n尝试之前的目录调用\n/exit\n")
    with model(respond) as (url, packets):
        output = cli(tmp_path, script, url=url, options=("--deny", "LS", "--deny", "Edit",
                     "--deny", "Read(private/**)", "--ask", "MemoryRead"))
    assert len(packets) == 5
    menus = [names(p["tools"]) for p in packets]
    assert all({"Read", "MemoryRead", "ToolSearch"} <= menu for menu in menus)
    assert all(not {"ListDir", "Edit", "NotebookEdit"} & menu for menu in menus)
    assert ["Bash" in menu for menu in menus] == [True, False, True, True, True]
    for packet, menu in zip(packets, menus, strict=True):
        system = packet["messages"][0]["content"]
        assert ("- Bash" in system.splitlines()) == ("Bash" in menu)
        assert ("Windows Bash 默认使用 cmd" in system) == ("Bash" in menu)
        assert set(system.splitlines()).isdisjoint({"- ListDir", "- Edit"})
        assert {"- MemoryRead", "- Read"} <= set(system.splitlines())
    assert "[deny]" in output and "LS" in output
    assert any(m["role"] == "tool" and "权限拒绝" in m["content"] for m in packets[-1]["messages"])


def test_reasoning_retry_with_no_available_tool_leaves_text_reply_possible():
    from test_mvp_loop import reply, run

    from ruocun.session.session import Session

    seen = []

    def respond(opts, _context):
        seen.append(opts)
        if len(seen) == 1:
            opts["onEmptyTruncation"]()
            return reply()
        return reply("完成。")

    session = Session("system", "model", env={})
    session.messages.append({"role": "user", "content": "继续"})
    assert run(session, respond, api_tools=lambda: []).status == "complete"
    assert len(seen) == 2 and not seen[1]["tools"] and "tool_choice" not in seen[1]["extra"]
    assert "直接给出简短答复" in seen[1]["messages"][-1]["content"]


def test_restricted_prompt_keeps_user_material_and_factual_verification():
    from ruocun.prompt.system_prompt import buildSystemPrompt

    project = "Bash Agent {tools} [[requires Bash]]project-owned text[[end]]"
    for lang, safety, evidence, disabled in (
        ("zh", "权限规则", "以当下观察为准", "跑命令用 Bash"),
        ("en", "Permission rule deny", "real-time", "run commands with Bash"),
    ):
        prompt = buildSystemPrompt({"modelId": "fixture", "toolSummaries": "- MemoryRead: lookup",
                                    "availableTools": {"MemoryRead"}, "lang": lang, "interactive": False,
                                    "projectInstructions": project, "memories": "user memory mentions Bash"})
        assert project in prompt and "user memory mentions Bash" in prompt
        assert safety in prompt and evidence in prompt and "- MemoryRead: lookup" in prompt
        assert disabled not in prompt and "agent_type:" not in prompt and "BashOutput" not in prompt


def test_memory_only_cli_does_not_advise_using_host_tools(tmp_path):
    from test_project_memory_cli import cli, model

    with model(lambda body, n: {"content": "完成。"}) as (url, packets):
        cli(tmp_path, "核对合成记录\n/exit\n", url=url)
        original_menu = names(packets[0]["tools"])
        rules = {"LS" if name == "ListDir" else name for name in original_menu - {"MemoryRead"}}
        options = tuple(arg for rule in sorted(rules) for arg in ("--deny", rule))
        cli(tmp_path, "核对合成记录\n/exit\n", url=url, options=options)
    assert len(packets) == 2
    original, restricted = (p["messages"][0]["content"] for p in packets)
    assert "跑命令用 Bash" in original and "子代理独立实跑验证" in original
    assert names(packets[1]["tools"]) == {"MemoryRead"}
    assert "- MemoryRead" in restricted.splitlines()
    assert "Bash" not in restricted and "子代理独立实跑验证" not in restricted
    assert "权限规则" in restricted and "需要用户作出决定" in restricted


def test_transport_retry_can_only_narrow_original_tool_menu(tmp_path):
    import asyncio
    import json

    from test_mvp_loop import run
    from test_resilient_retry import _ok

    from ruocun.client.resilient import streamChatResilient
    from ruocun.config.compat import Compatibility
    from ruocun.permissions.runtime import createPermissionRuntime
    from ruocun.permissions.settings import emptyPermissions
    from ruocun.session.session import Session
    from ruocun.tools.exec_shell import execShellTool

    session = Session("system", "fixture", env={})
    session.messages.append({"role": "user", "content": "检查合成任务"})
    permission = asyncio.run(createPermissionRuntime(
        tmp_path, tmp_path / "user", Compatibility(1, ()), session, emptyPermissions(), input,
        interactive=False, executionEnv={}, env={"ProgramData": str(tmp_path / "managed")}))
    registry = ToolRegistry()
    registry.register(execShellTool)
    packets = []

    def transport(_url, _headers, raw):
        packets.append(json.loads(raw))
        if len(packets) == 1:
            asyncio.run(permission.command("/permissions add deny Bash"))
        elif len(packets) == 2:
            asyncio.run(permission.command("/permissions remove deny Bash"))
        else:
            return _ok({"choices": [{"delta": {"content": "完成。"}}]}, "[DONE]")
        raise ConnectionResetError("synthetic disconnect")

    def request(opts, context):
        def attempt_view(tools):
            return [{"role": "system", "content": ",".join(sorted(names(tools)))}]

        return streamChatResilient({**opts, "maxRetries": 2, "retryDelayMs": 0,
                                    "extra": {**opts["extra"], "tool_choice": "required"}},
                                   transport=transport, env={},
                                   context=replace(context, sleep=lambda _: None, messages_for_tools=attempt_view))

    assert run(session, request, registry, api_tools=lambda: apiToolsForMode(
        registry, "normal", denied=permission.deniedTools())).status == "complete"
    assert names(packets[0]["tools"]) == {"Bash"}
    assert packets[0]["messages"][0]["content"] == "Bash"
    assert len(packets) == 3 and "Bash" not in permission.deniedTools()
    for retry in packets[1:]:
        assert "tools" not in retry and "tool_choice" not in retry and "parallel_tool_calls" not in retry
        assert retry["messages"][0]["content"] == ""
