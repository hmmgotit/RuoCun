"""首版来源断言：loop.test.ts 33/53/74/409/691/778及execute的拒绝分支。"""

import asyncio
import copy
import json
from dataclasses import replace

import pytest

from ruocun.agent.context_runtime import ContextManager
from ruocun.agent.loop import run_turn
from ruocun.agent.turn_options import (
    ContextHooks,
    ModelRecoveryHooks,
    ToolAuthorization,
    ToolFeedbackOptions,
    TurnEvents,
    TurnPolicy,
)
from ruocun.client.resilient import ResilientResult
from ruocun.session.session import Session
from ruocun.tools.exec_shell import execShellTool
from ruocun.tools.read_file import readFileTool
from ruocun.tools.registry import ToolRegistry
from ruocun.tools.types import Tool, ToolContext
from ruocun.tools.write_file import writeFileTool


def reply(content="", calls=None, *, error=None):
    message = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = calls
    return ResilientResult(
        status="failed" if error else "complete", deltas=[], message=message,
        usage=None, finish_reason="stop", attempts=[], request_body={}, error=error,
    )


def call(raw='{"path":"a.txt"}', name="Read", call_id="call-1"):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": raw}}


class Model:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.requests = []

    def __call__(self, opts, context):
        self.requests.append(copy.deepcopy(opts))
        return next(self.replies, reply(error="synthetic model response exhausted"))


class Registry:
    def __init__(self, capability="read"):
        self.executed = []

        async def handler(args, ctx):
            self.executed.append(args)
            return "1\tcode"

        self.tool = Tool("Read", "read", {"type": "object"}, capability, handler)

    def get(self, name):
        return self.tool if name == "Read" else None

    def toApiTools(self):
        return [{"type": "function", "function": {"name": "Read", "parameters": self.tool.schema}}]

    def validate(self, name, rawArgs):
        if self.get(name) is None:
            raise ValueError("unknown tool")
        args = json.loads(rawArgs)
        if not isinstance(args, dict):
            raise ValueError("object required")
        return args

    async def dispatch(self, name, rawArgs, ctx):
        return await self.tool.handler(self.validate(name, rawArgs), ctx)


async def approve(name, args):
    return True


def run(session, model, registry=None, *, authorization: ToolAuthorization | None = None, context=None, **kwargs):
    return asyncio.run(run_turn(
        session, {"baseUrl": "http://127.0.0.1:1", "apiKey": "synthetic-key", "model": session.model},
        registry or Registry(), context or ToolContext("synthetic-workspace"),
        authorization=authorization if authorization is not None else ToolAuthorization(approve=approve), request=model,
        **kwargs,
    ))


def test_reply_is_appended_without_tools():
    session = Session("SYS", "m", env={})
    session.messages.append({"role": "user", "content": "hi"})
    result = run(session, Model([reply("answer")]))
    assert result.status == "complete"
    assert session.messages[-1] == {"role": "assistant", "content": "answer"}


def test_source_health_failure_is_not_pardoned_by_a_write_and_child_nudges_locally():
    async def written(args,ctx):
        return 'written'

    async def failed(args,ctx):
        return 'Error: unchanged synthetic error'

    async def scenario(child):
        session = Session('SYS', 'm', env={})
        session.messages.append({"role": "user", "content": 'synthetic task'})
        registry=ToolRegistry()
        registry.register(Tool('Write','write',{'type':'object'},'write',written))
        registry.register(Tool('Read','read',{'type':'object'},'read',failed))
        model=Model([*[reply(calls=[call('{}','Write',f'w{i}'),call('{}','Read',f'r{i}')]) for i in range(3)],reply('done')])
        kinds=[]

        async def reflect(kind):
            kinds.append(kind)
            return 'synthetic challenger verdict'

        result=await run_turn(session,{'baseUrl':'http://127.0.0.1:1','apiKey':'synthetic','model':'m'},
            registry,ToolContext('synthetic-workspace'),authorization=ToolAuthorization(approve=approve),request=model,
            feedback=ToolFeedbackOptions(reflect=None if child else reflect, self_challenge=child),
            env={'RUOCUN_FAIL_STREAK':'3','RUOCUN_REPEAT_ERR':'99'})
        assert result.status=='complete'
        tail=[m['content'] for m in session.messages[1:] if m['role']=='system']
        assert len(tail)==1
        assert kinds==([] if child else ['challenger'])
        assert ('synthetic challenger verdict' in tail[0]) != child
        assert all(len([m for m in request['messages'] if m.get('role')=='tool'])%2==0 for request in model.requests)
    asyncio.run(scenario(False))
    asyncio.run(scenario(True))


def test_scheduler_boundary_waits_for_tool_pair_and_old_request_delta_is_ignored():
    # 迁移scheduler安全边界/迟到流语义到Python请求线程的必要接线，复用原Read回合。
    async def scenario():
        session = Session("SYS", "m", env={})
        session.messages.append({"role": "user", "content": "hi" + "x" * 900})
        callbacks, rendered, requests, settled = [], [], [], []

        def model(opts, context):
            requests.append(opts)
            callbacks.append(context.on_delta)
            if len(requests) == 1:
                raise RuntimeError("maximum context length exceeded")
            if len(requests) == 2:
                context.on_delta({"kind": "content", "text": "current-first"})
                return reply(calls=[call()])
            callbacks[1]({"kind": "content", "text": "late-old"})
            context.on_delta({"kind": "content", "text": "current-second"})
            return replace(reply(), usage={"prompt_tokens": 5, "completion_tokens": 2})

        async def boundary():
            if len(requests) == 2:
                assert session.messages[-1]["role"] == "tool"
                assert settled == [session.messages[-1]["tool_call_id"]]
                session.messages.append({"role": "user", "content": "queued-at-boundary"})

        async def tool_boundary():
            assert len(requests) == 2 and session.messages[-1]["role"] == "tool"
            settled.append(session.messages[-1]["tool_call_id"])

        async def compact():
            callbacks[0]({"kind": "content", "text": "late-during-compact"})
            await asyncio.sleep(0)
            session.messages = [session.messages[0], {"role": "system", "content": "saved summary"},
                                *session.messages[2:]]

        result = await run_turn(
            session, {"baseUrl": "http://127.0.0.1:1", "apiKey": "synthetic-key", "model": "m"},
            Registry(), ToolContext("synthetic-workspace"), authorization=ToolAuthorization(approve=approve), request=model,
            on_boundary=boundary, on_tool_boundary=tool_boundary,
            events=TurnEvents(accepts_delta=lambda: True, on_delta=lambda delta: rendered.append(delta["text"])),
            context_hooks=ContextHooks(compact=compact),
        )
        callbacks[-1]({"kind": "content", "text": "late-after-return"})
        await asyncio.sleep(0)
        assert result.status == "complete"
        assert requests[2]["messages"][-1]["content"] == "queued-at-boundary"
        assert rendered == ["current-first", "current-second"]
        assert session.messages[-1]["content"] == "current-second"
        assert session.usage["promptTokens"] == 5

    asyncio.run(scenario())


def test_plan_switch_in_batch_blocks_write_before_dispatch_and_trims_next_api():
    from ruocun.tools.plan_mode import enterPlanModeTool
    from ruocun.tools.tools_for_mode import apiToolsForMode

    registry, executed = ToolRegistry(), []

    async def write(args, ctx):
        executed.append(True)
        return "written"

    registry.register(enterPlanModeTool)
    registry.register(Tool("Write", "write", {"type": "object", "properties": {}}, "write", write))
    session = Session("SYS", "m", env={})
    ctx = ToolContext("synthetic-workspace", setMode=lambda mode: setattr(session, "mode", mode))
    model = Model([reply(calls=[call("{}", "EnterPlanMode", "plan"), call("{}", "Write", "write")]), reply("done")])

    async def allow_batch(batch):
        assert session.mode == "normal"
        assert [item.call_id for item in batch] == ["plan", "write"]
        # 派发硬门不依赖预批恰好拒绝，源plan约束在工具批内即时生效。
        return {item.call_id: True for item in batch}

    assert run(session, model, registry, context=ctx,
               authorization=ToolAuthorization(
                   authorize_batch=allow_batch,
                   permission_mode=lambda: "plan" if session.mode == "plan" else "default",
               ),
               api_tools=lambda: apiToolsForMode(registry, session.mode)).status == "complete"
    assert executed == []
    assert "Write" not in [tool["function"]["name"] for tool in model.requests[1]["tools"]]
    assert "规划" in session.messages[-2]["content"]


def test_three_empty_replies_are_not_saved():
    session = Session("SYS", "m", env={})
    session.messages.append({"role": "user", "content": "hi"})
    model = Model([reply(), reply(), reply()])
    assert run(session, model).status == "failed"
    assert len(model.requests) == 3
    assert len(session.messages) == 2


def test_retry_empty_then_use_real_reply():
    session = Session("SYS", "m", env={})
    model = Model([reply(), reply("real")])
    assert run(session, model).status == "complete"
    assert session.messages[-1]["content"] == "real"
    assert [o["extra"]["reasoning_effort"] for o in model.requests] == ["max", "max"]
    assert all("maxTokens" not in o for o in model.requests)


def test_tools_are_executed_and_followup_uses_session_model():
    session = Session("SYS", "chosen-model", env={})
    registry = Registry()
    model = Model([reply(calls=[call()]), reply("done")])
    assert run(session, model, registry).status == "complete"
    assert registry.executed == [{"path": "a.txt"}]
    assert model.requests[1]["model"] == "chosen-model"
    assert model.requests[1]["messages"][-1] == {
        "role": "tool", "tool_call_id": "call-1", "content": "1\tcode",
    }


def test_invalid_json_is_not_executed_and_history_is_sanitized():
    session = Session("SYS", "m", env={})
    registry = Registry()
    assert run(session, Model([reply(calls=[call('{"path":')]), reply("fixed")]), registry).status == "complete"
    assert registry.executed == []
    assert session.messages[-3]["tool_calls"][0]["function"]["arguments"] == "{}"
    assert "Error" in session.messages[-2]["content"]


def test_denied_write_is_paired_without_side_effect():
    async def deny(name, args):
        return False

    session = Session("SYS", "m", env={})
    registry = Registry("write")
    assert run(session, Model([reply(calls=[call()]), reply("denied")]), registry,
               authorization=ToolAuthorization(approve=deny)).status == "complete"
    assert registry.executed == []
    assert session.messages[-2]["tool_call_id"] == "call-1"
    assert "拒绝" in session.messages[-2]["content"]


def test_independent_file_finishes_while_another_file_waits_for_approval(tmp_path):
    from ruocun.config.compat import Compatibility
    from ruocun.permissions.runtime import createPermissionRuntime
    from ruocun.permissions.settings import emptyPermissions

    async def scenario():
        prompted, approve_now, independent_written = asyncio.Event(), asyncio.Event(), asyncio.Event()
        project = tmp_path / "project"
        project.mkdir()
        session = Session("SYS", "m", env={})
        async def review(requests):
            prompted.set()
            await approve_now.wait()
            return {request["id"]: "once" for request in requests}

        permission = await createPermissionRuntime(
            project, tmp_path / "home", Compatibility(1, ()), session,
            {**emptyPermissions(), "ask": ["Write(pending.txt)"]}, approve,
            interactive=True, approvalPrompt=review, executionEnv={}, env={},
        )
        registry = ToolRegistry()
        registry.register(writeFileTool)
        registry.register(readFileTool)
        def accessed(path):
            if path == str(project / "independent.txt"):
                independent_written.set()
        ctx = ToolContext(str(project), onFileAccessed=accessed)
        model = Model([reply(calls=[
            call('{"path":"pending.txt","content":"approved"}', "Write", "pending"),
            call('{"path":"independent.txt","content":"finished"}', "Write", "independent"),
            call('{"path":"./pending.txt"}', "Read", "dependent"),
        ]), reply("done")])
        turn = asyncio.create_task(run_turn(
            session, {"baseUrl": "http://127.0.0.1:1", "apiKey": "synthetic", "model": "m"},
            registry, ctx, authorization=ToolAuthorization(authorize_batch=permission.authorizeBatch), request=model,
        ))
        try:
            await asyncio.wait_for(prompted.wait(), 3)
            await asyncio.wait_for(independent_written.wait(), 2)
            assert (project / "independent.txt").read_text(encoding="utf-8") == "finished"
            assert not (project / "pending.txt").exists()
        finally:
            approve_now.set()
            result = await turn
        assert result.status == "complete"
        messages = [msg for msg in session.messages if msg.get("role") == "tool"]
        assert [msg["tool_call_id"] for msg in messages] == ["pending", "independent", "dependent"]
        assert "approved" in messages[-1]["content"]

    asyncio.run(scenario())


def test_earlier_local_work_finishes_before_approval_for_a_command(tmp_path):
    async def scenario():
        prompted, deny = asyncio.Event(), asyncio.Event()

        async def review(batch):
            decisions = {}
            for item in batch:
                if item.tool.name == "Bash":
                    prompted.set()
                    await deny.wait()
                decisions[item.call_id] = item.tool.name != "Bash"
            return decisions

        registry = ToolRegistry()
        registry.register(writeFileTool)
        registry.register(execShellTool)
        session = Session("SYS", "m", env={})
        model = Model([reply(calls=[
            call('{"path":"ready.txt","content":"ready"}', "Write", "early"),
            call('{"command":"echo synthetic"}', "Bash", "command"),
        ]), reply("done")])
        turn = asyncio.create_task(run_turn(
            session, {"baseUrl": "http://127.0.0.1:1", "apiKey": "synthetic", "model": "m"},
            registry, ToolContext(str(tmp_path)), authorization=ToolAuthorization(authorize_batch=review), request=model,
        ))
        try:
            await asyncio.wait_for(prompted.wait(), 3)
            assert (tmp_path / "ready.txt").is_file()
        finally:
            deny.set()
            result = await turn
        assert result.status == "complete"
        assert "拒绝" in session.messages[-2]["content"]

    asyncio.run(scenario())


@pytest.mark.parametrize("name,arguments,independent", [
    ("WebSearch", {"query": "synthetic query"}, True),
    ("WebFetch", {"url": "https://example.invalid/fixture"}, True),
    ("WebFetch", {"url": "https://example.invalid/fixture", "prompt": "提取"}, False),
    ("replacement", {"query": "synthetic query"}, False),
])
def test_local_file_finishes_while_builtin_web_read_waits_for_permission(tmp_path, name, arguments, independent):
    from ruocun.config.compat import Compatibility
    from ruocun.permissions.runtime import createPermissionRuntime
    from ruocun.permissions.settings import emptyPermissions
    from ruocun.tools.fetch_url import fetchUrlTool
    from ruocun.tools.web_search import webSearchTool

    async def scenario():
        prompted, release, written = asyncio.Event(), asyncio.Event(), asyncio.Event()
        project = tmp_path / "project"
        project.mkdir()
        session = Session("SYS", "m", env={})
        async def review(items):
            prompted.set()
            await release.wait()
            return {item["id"]: "deny" for item in items}

        selected = replace(webSearchTool, description="synthetic replacement") if name == "replacement" else webSearchTool
        actual = "WebSearch" if name == "replacement" else name
        permission = await createPermissionRuntime(
            project, tmp_path / "home", Compatibility(1, ()), session, {**emptyPermissions(), "ask": [actual]},
            approve, interactive=True, approvalPrompt=review, executionEnv={}, env={},
        )
        registry = ToolRegistry()
        for tool in (fetchUrlTool, selected, writeFileTool):
            registry.register(tool)
        calls = [call(json.dumps(arguments), actual, "remote"),
                 call('{"path":"result.txt","content":"complete"}', "Write", "local")]
        ctx = ToolContext(str(project), onFileWritten=lambda _: written.set())
        turn = asyncio.create_task(run_turn(
            session, {"baseUrl": "http://127.0.0.1:1", "apiKey": "synthetic", "model": "m"},
            registry, ctx, authorization=ToolAuthorization(authorize_batch=permission.authorizeBatch),
            request=Model([reply(calls=calls), reply("done")]),
        ))
        try:
            await asyncio.wait_for(prompted.wait(), 3)
            if independent:
                await asyncio.wait_for(written.wait(), 2)
                assert (project / "result.txt").read_text() == "complete"
            else:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(written.wait(), .12)
        finally:
            release.set()
            result = await turn
        assert result.status == "complete"
        assert (project / "result.txt").read_text() == "complete"
        assert [m["tool_call_id"] for m in session.messages if m.get("role") == "tool"] == ["remote", "local"]
        assert "拒绝" in session.messages[-3]["content"]

    asyncio.run(scenario())


def test_pending_external_paths_leave_capacity_for_a_local_file(tmp_path):
    async def scenario():
        pending, independent, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def review(_absolute):
            pending.set()
            await release.wait()
            return False

        project = tmp_path / "project"
        project.mkdir()
        registry = ToolRegistry()
        registry.register(writeFileTool)
        calls = [call(json.dumps({"path": str(tmp_path / f"other-{n}.txt"), "content": "outside"}), "Write", f"w{n}")
                 for n in range(8)]
        calls.append(call('{"path":"inside.txt","content":"inside"}', "Write", "local"))
        ctx = ToolContext(str(project), approveExternalWrite=review, onFileAccessed=lambda path: independent.set())
        turn = asyncio.create_task(run_turn(
            Session("SYS", "m", env={}), {"baseUrl": "http://127.0.0.1:1", "apiKey": "synthetic", "model": "m"},
            registry, ctx, authorization=ToolAuthorization(approve=approve), request=Model([reply(calls=calls), reply("done")]),
        ))
        try:
            await asyncio.wait_for(pending.wait(), 3)
            await asyncio.wait_for(independent.wait(), 2)
            assert (project / "inside.txt").read_text() == "inside"
        finally:
            release.set()
            result = await turn
        assert result.status == "complete"
        assert not tuple(tmp_path.glob("other-*.txt"))

    asyncio.run(scenario())


def test_context_limit_stops_with_history_preserved():
    session = Session("SYS", "m", env={})
    session.messages.append({"role": "user", "content": "keep"})
    result = run(session, Model([reply(error="maximum context length exceeded")]))
    assert result.status == "context_limit"
    assert "新会话" in result.error
    assert session.messages[-1] == {"role": "user", "content": "keep"}


def test_denied_file_change_skips_the_dependent_edit_and_preserves_other_work(tmp_path):
    from ruocun.tools.edit_file import editFileTool

    (tmp_path / "target.txt").write_text("old", encoding="utf-8")
    registry = ToolRegistry()
    for tool in (readFileTool, writeFileTool, editFileTool):
        registry.register(tool)
    session = Session("SYS", "m", env={})
    model = Model([reply(calls=[
        call('{"path":"target.txt"}', "Read", "baseline"),
        call('{"path":"target.txt","content":"new"}', "Write", "denied"),
        call('{"path":"other.txt","content":"done"}', "Write", "independent"),
        call('{"path":"./target.txt","old_string":"old","new_string":"new"}', "Edit", "dependent"),
    ]), reply("done")])

    async def review(batch):
        return {item.call_id: item.call_id != "denied" for item in batch}

    assert run(session, model, registry, context=ToolContext(str(tmp_path)),
               authorization=ToolAuthorization(authorize_batch=review)).status == "complete"
    assert (tmp_path / "target.txt").read_text(encoding="utf-8") == "old"
    assert (tmp_path / "other.txt").read_text(encoding="utf-8") == "done"
    assert "跳过" in session.messages[-2]["content"]


def test_source_assistant_reasoning_fields_survive_tool_followup():
    # client.test/Responses已有来源语义：工具后续请求必须保留推理现场。
    session = Session("SYS", "m", env={})
    first = reply(calls=[call()])
    first.message["reasoningContent"] = "synthetic reasoning"
    first.message["responseItems"] = [{"type": "reasoning", "id": "r1", "encrypted_content": "synthetic"}]
    model = Model([first, reply("done")])
    assert run(session, model).status == "complete"
    assistant = model.requests[1]["messages"][-2]
    assert assistant["reasoningContent"] == "synthetic reasoning"
    assert assistant["responseItems"] == first.message["responseItems"]


@pytest.mark.native_mxc
def test_failed_exec_skips_later_effects_in_same_batch(tmp_path):
    # 保留来源对同批停止写入、继续读取的断言，使用实际 Shell 退出状态。
    (tmp_path / "input.txt").write_text("read still runs", encoding="utf-8")
    registry = ToolRegistry()
    registry.register(execShellTool)
    registry.register(readFileTool)
    registry.register(writeFileTool)
    session = Session("SYS", "m", env={})
    model = Model([reply(calls=[
        call('{"command":"exit 1"}', "Bash", "a"),
        call('{"command":"echo should not run"}', "Bash", "b"),
        call('{"path":"input.txt"}', "Read", "r"),
        call('{"path":"blocked.txt","content":"should not write"}', "Write", "w"),
    ]), reply("fixed")])
    assert run(session, model, registry, context=ToolContext(str(tmp_path))).status == "complete"
    pairs = {message["tool_call_id"]: message["content"] for message in session.messages if message["role"] == "tool"}
    assert "[exit 1," in pairs["a"] and "read still runs" in pairs["r"]
    assert "已跳过" in pairs["b"] and "已跳过" in pairs["w"]
    assert not (tmp_path / "blocked.txt").exists()


def test_source_in_turn_compaction_runs_between_tool_rounds(monkeypatch):
    # 冻结 loop.test.ts §4。实际请求预检应在已提交工具结果后、发送下一次请求前压缩。
    session = Session("SYS", "m", env={})
    session.messages.append({"role": "user", "content": "read the fixture"})
    ctx = ToolContext("synthetic-workspace")
    registry = Registry()
    model = Model([reply(calls=[call()]), reply("done")])
    saved = []

    class Journal:
        async def intent(self, *_args):
            return None

        async def result(self, *_args):
            pass

        async def save(self, current):
            saved.append(copy.deepcopy(current.messages))

        async def replace_context(self, current, messages, *, reset_prompt=True):
            current.messages = messages
            await self.save(current)

    async def large_read(_args, _ctx):
        return "synthetic tool output " * 600

    journal = Journal()
    registry.tool = replace(registry.tool, handler=large_read)
    manager = ContextManager(session, journal, ctx, {"model": session.model},
                             {"RUOCUN_CONTEXT_WINDOW": "1000"}, lambda _text: None)
    compacted = []

    async def compact(*, request_options):
        assert len(model.requests) == 1
        assert saved[-1][-1] == request_options["messages"][-1]
        assert saved[-1][-1]["role"] == "tool"
        await journal.replace_context(session, [*session.messages[:-1],
                                                {**session.messages[-1], "content": "saved summary"}])
        compacted.append(True)

    monkeypatch.setattr(manager, "compact", compact)
    result = run(session, model, registry, context=ctx, journal=journal,
                 context_hooks=ContextHooks(request_preflight=manager.before_request))
    assert result.status == "complete" and compacted == [True]
    assert [message["content"] for message in model.requests[1]["messages"] if message["role"] == "tool"] == ["saved summary"]


def test_source_max_turns_stops_after_two_tool_rounds():
    # 冻结loop.test.ts stops at maxTurns；不在到达上限后再请求模型。
    model = Model([reply(calls=[call(call_id="a")]), reply(calls=[call(call_id="b")])])
    result = run(Session("SYS", "m", env={}), model, policy=TurnPolicy(max_turns=2))
    assert result.status == "turn_limit"
    assert len(model.requests) == 2


def test_source_empty_reasoning_retries_with_note_low_effort_and_escalated_budget():
    # frozen loop.test.ts:94–180；首请求自然档，耗尽后单档加预算。
    seen = []

    def model(opts, context):
        seen.append(copy.deepcopy(opts))
        if len(seen) == 1:
            opts["onEmptyTruncation"]()
            return reply()
        return reply("收敛后的结论")

    session = Session("SYS", "deepseek-v4-pro", env={})
    session.messages.append({"role": "user", "content": "hi"})
    assert run(session, model).status == "complete"
    assert seen[0]["extra"]["reasoning_effort"] == "max"
    assert seen[1]["extra"]["reasoning_effort"] == "low"
    assert "maxTokens" not in seen[0] and seen[1]["maxTokens"] == 256000
    assert session.messages[-2]["role"] == "system"
    guidance = session.messages[-2]["content"]
    assert "耗完预算" in guidance and "先发出一条工具调用" in guidance
    # This registry offers Read only. The retry must not instruct an unavailable shell or file write.
    assert [tool["function"]["name"] for tool in seen[1]["tools"]] == ["Read"]
    assert "Bash" not in guidance and "Write" not in guidance


def test_source_forced_tools_restore_after_unsupported_choice():
    # frozen loop.test.ts:180–380，网关拒绝required后退回原始全量工具。
    registry = ToolRegistry()

    async def handler(args, ctx):
        return "ok"

    for name in ("Read", "Skill", "TodoWrite", "Write", "Bash"):
        registry.register(Tool(name, "", {"type": "object"}, "read", handler))
    seen = []

    def model(opts, context):
        seen.append(copy.deepcopy(opts))
        if len(seen) == 1:
            opts["onEmptyTruncation"]()
            return reply()
        if len(seen) == 2:
            raise ValueError("tool_choice is not supported")
        return reply("回退后的回答")

    session = Session("SYS", "m", env={})
    assert run(session, model, registry).status == "complete"
    assert seen[1]["extra"]["tool_choice"] == "required"
    assert [t["function"]["name"] for t in seen[1]["tools"]] == ["Write", "Bash"]
    assert "tool_choice" not in seen[2]["extra"]
    assert [t["function"]["name"] for t in seen[2]["tools"]] == ["Read", "Skill", "TodoWrite", "Write", "Bash"]


def test_source_exhausted_reasoning_has_only_two_escalated_retries():
    seen = []

    def model(opts, context):
        seen.append(copy.deepcopy(opts))
        opts["onEmptyTruncation"]()
        return reply()

    assert run(Session("SYS", "m", env={}), model).status == "failed"
    assert len(seen) == 3
    assert [o.get("maxTokens") for o in seen] == [None, 256000, 256000]


def test_source_resume_sanitizes_bad_calls_and_keeps_other_messages():
    from ruocun.agent.loop import sanitizeHistoryForResume

    messages = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": None, "tool_calls": [call('{"content":"半截没写完')]},
        {"role": "tool", "tool_call_id": "call-1", "content": "Error: invalid JSON arguments for Write"},
    ]
    cleaned = sanitizeHistoryForResume(messages)
    assert cleaned[2]["tool_calls"][0]["function"]["arguments"] == "{}"
    assert [m for m in cleaned if m["role"] != "assistant"] == [m for m in messages if m["role"] != "assistant"]


def test_source_resume_keeps_valid_json_history_unchanged():
    from ruocun.agent.loop import sanitizeHistoryForResume

    messages = [{"role": "assistant", "content": None, "tool_calls": [call('{"path":"a.ts"}')]}]
    assert sanitizeHistoryForResume(messages) == messages


@pytest.mark.parametrize(("headless", "done", "include_todo", "expected"), [
    (True, False, False, []),
    (True, False, True, ["TodoWrite", "Read"]),
    (True, True, False, ["Read"]),
    (False, False, False, ["Read"]),
    (True, None, False, ["Read"]),
])
def test_source_headless_five_enforcement_cases(headless, done, include_todo, expected):
    # frozen execute.test.ts:318–374，原五条；不另加排列。
    registry, executed = ToolRegistry(), []
    for name in ("Read", "TodoWrite"):
        async def handler(args, ctx, label=name):
            executed.append(label)
            return "TODO_OK" if label == "TodoWrite" else "READ"

        registry.register(Tool(name, "", {"type": "object"}, "read", handler))
    context = ToolContext("synthetic-workspace", headless=headless,
                          todoWriteRequired=None if done is None else {"done": done})
    calls = ([call("{}", "TodoWrite", "a")] if include_todo else []) + [call("{}", "Read", "b")]
    session = Session("SYS", "m", env={})
    assert run(session, Model([reply(calls=calls), reply("done")]), registry,
               context=context).status == "complete"
    assert executed == expected
    if headless and done is False and not include_todo:
        assert "[操作被拒绝]" in session.messages[-2]["content"]
    if context.todoWriteRequired is not None:
        assert context.todoWriteRequired["done"] is (True if headless and include_todo else done)


def test_source_successful_forced_tool_turn_restores_normal_request():
    # frozen loop.test.ts预算重试工具集收敛用例的第三请求正常恢复。
    registry = ToolRegistry()

    async def handler(args, ctx):
        return "ok"

    for name in ("Read", "Skill", "TodoWrite", "Write", "Bash"):
        registry.register(Tool(name, "", {"type": "object"}, "read", handler))
    seen = []

    def model(opts, context):
        seen.append(copy.deepcopy(opts))
        if len(seen) == 1:
            opts["onEmptyTruncation"]()
            return reply()
        return reply(calls=[call("{}", "Write")]) if len(seen) == 2 else reply("done")

    assert run(Session("SYS", "m", env={}), model, registry).status == "complete"
    assert [t["function"]["name"] for t in seen[1]["tools"]] == ["Write", "Bash"]
    assert "tool_choice" not in seen[2]["extra"] and "maxTokens" not in seen[2]
    assert seen[2]["extra"]["reasoning_effort"] == "max"
    assert "Skill" in [t["function"]["name"] for t in seen[2]["tools"]]



def test_source_actual_request_prefix_attributes_tool_catalog_cache_drop():
    session = Session("SYS", "m", env={})
    drops = []
    session.onCacheBust(drops.append)
    first = replace(reply("", [call()]), usage={"prompt_tokens": 8000, "prompt_cache_hit_tokens": 7900})
    second = replace(reply("done"), usage={"prompt_tokens": 8000, "prompt_cache_hit_tokens": 200})
    model = Model([first, second])
    catalog = [{"type": "function", "function": {"name": "Read", "parameters": {"type": "object"}}}]
    catalogs = iter([catalog, [*catalog, {"type": "function", "function": {"name": "Grep"}}]])
    assert run(session, model, api_tools=lambda: next(catalogs)).status == "complete"
    assert len(drops) == 1 and drops[0]["changed"] == ["tools"]


def test_source_budget_warns_once_and_only_explicit_hard_budget_blocks_next_request():
    spent = {"prompt_tokens": 100_000, "completion_tokens": 100}
    first = replace(reply("", [call()]), usage=spent)
    second = replace(reply("", [call(call_id="call-2")]), usage=spent)
    for hard in (False, True):
        session = Session("SYS", "m", env={})
        session.budgetCNY = .01
        notices = []
        model = Model([copy.deepcopy(first), copy.deepcopy(second), reply("done")])
        result = run(session, model, policy=TurnPolicy(budget_hard=hard), events=TurnEvents(notice=notices.append))
        assert result.status == ("budget_limit" if hard else "complete")
        assert len(model.requests) == (1 if hard else 3)
        assert len([notice for notice in notices if "成本提醒" in notice]) == 1



def test_source_model_unavailable_retries_original_request_then_saves_progress():
    session = Session("SYS", "same-model", env={})
    session.messages.append({"role": "user", "content": "continue original task"})
    existing = copy.deepcopy(session.messages)
    seen = []

    async def forbidden_choice(*_args):
        raise AssertionError("transient failure may not prompt or switch accounts")

    def model(opts, _context):
        seen.append(opts["model"])
        if len(seen) == 1:
            raise TimeoutError("synthetic network timeout")
        return reply(error="API 529: synthetic overload")

    saved = []

    class Journal:
        async def save(self, current):
            saved.append(copy.deepcopy(current.messages))

    async def stop_background():
        assert saved[-1] == session.messages
        raise RuntimeError("synthetic background stop receipt unavailable")

    context = ToolContext("synthetic-workspace", askChoice=forbidden_choice)
    result = run(session, model, context=context, journal=Journal(),
                 recovery=ModelRecoveryHooks(on_model_unavailable=stop_background),
                 env={"RUOCUN_HARD_RETRY_DELAY_MS": "1"})
    assert seen == ["same-model", "same-model"]
    assert result.status == "model_unavailable" and "后台停止结果未确认" in result.error
    assert session.messages[:-1] == existing
    assert "可稍后重新发送消息继续" in session.messages[-1]["content"]


def test_source_rate_limit_interactive_abort_is_a_single_request():
    session = Session("SYS", "same-model", env={})
    asked = []

    async def choose(question, choices, _multi=False):
        asked.append((question, choices))
        return choices[-1]

    model = Model([reply(error="API error 429: synthetic rate_limit_exceeded")])
    result = run(session, model, context=ToolContext("synthetic-workspace", askChoice=choose))
    assert result.status == "failed" and "限流" in result.error
    assert len(model.requests) == 1 and len(asked) == 1
    assert asked[0][1] == ["等待后用当前模型重试", "中止本轮(稍后可用 /account 切换账号)"]



@pytest.mark.parametrize("switch_result", [True, False, None], ids=["confirmed", "rejected", "unknown"])
def test_source_rate_limit_only_switches_selected_account_after_saving(switch_result):
    session = Session("SYS", "old-model", env={})
    session.messages.append({"role": "user", "content": "original user goal"})
    saved = []
    selected = []
    options = {"baseUrl": "http://127.0.0.1:1", "apiKey": "synthetic-old", "model": session.model}

    class Journal:
        async def save(self, current):
            saved.append(copy.deepcopy(current.messages))

    async def choose(_question, choices, _multi=False):
        assert saved[-1] == session.messages
        assert choices == ["等待后用当前模型重试", "切到账号「other」重试", "中止本轮(稍后可用 /account 切换账号)"]
        return choices[1]

    async def switch(name):
        selected.append(name)
        if switch_result is None:
            raise RuntimeError("synthetic profile save receipt unavailable")
        if switch_result:
            options.update({"baseUrl": "http://127.0.0.1:2", "apiKey": "synthetic-new", "model": "chosen-model"})
            session.setModel("chosen-model")
        return switch_result

    model = Model([replace(reply(error="synthetic provider rate exceeded"), error_status=429), reply("continued")])
    result = asyncio.run(run_turn(
        session, options, Registry(), ToolContext("synthetic-workspace", askChoice=choose),
        authorization=ToolAuthorization(approve=approve), request=model, journal=Journal(),
        recovery=ModelRecoveryHooks(list_other_accounts=lambda: ["other"], switch_account_and_wait=switch),
    ))
    assert selected == ["other"]
    assert model.requests[0]["baseUrl"] == "http://127.0.0.1:1"
    if switch_result:
        assert result.status == "complete" and len(model.requests) == 2
        assert model.requests[1]["baseUrl"] == "http://127.0.0.1:2"
        assert model.requests[1]["apiKey"] == "synthetic-new" and model.requests[1]["model"] == "chosen-model"
        assert model.requests[1]["messages"] == model.requests[0]["messages"]
    else:
        assert result.status == "failed" and len(model.requests) == 1
        assert "限流" in result.error and session.messages == saved[-1]


def test_source_headless_rate_limit_budget_and_partial_response_replans_without_dispatch():
    rate_limited = replace(reply(error="synthetic quota"), error_status=429)
    model = Model([copy.deepcopy(rate_limited) for _ in range(3)])
    env = {"RUOCUN_RATE_LIMIT_MAX_RETRIES": "2", "RUOCUN_RATE_LIMIT_WAIT_MS": "1"}
    result = run(Session("SYS", "same-model", env={}), model, env=env)
    assert result.status == "failed" and len(model.requests) == 3
    assert {request["model"] for request in model.requests} == {"same-model"}

    registry = Registry()
    partial = replace(reply("already streamed", [call()], error="API 529: synthetic overload"),
                      status="partial", deltas=[{"kind": "content", "text": "already streamed"}])
    model = Model([partial, reply("recovered")])
    session = Session("SYS", "same-model", env={})
    result = run(session, model, registry, env={"RUOCUN_HARD_RETRY_DELAY_MS":"1"})
    assert result.status == "complete" and len(model.requests) == 2 and registry.executed == []
    assert not any(m.get("tool_calls") for m in model.requests[-1]["messages"])
    assert session.messages[-1] == {"role": "assistant", "content": "recovered"}


def test_recovery262_length_merges_exact_tail_and_only_streams_new_suffix():
    session = Session("SYS", "m", env={})
    session.messages.append({"role": "user", "content": "生成 Java"})
    start = "class A {\n    return mapper.selectById("
    shown = []
    def model(opts, context):
        if len(opts["messages"]) == 2:
            context.on_delta({"kind": "content", "text": start})
            return replace(reply(start), finish_reason="length")
        assert "return mapper.selectById(" in str(opts["messages"][-1])
        context.on_delta({"kind": "content", "text": start + "id);\n}"})
        return reply(start + "id);\n}")
    result = run(session, model, events=TurnEvents(on_delta=lambda value: shown.append(value["text"])))
    assert result.status == "complete"
    assert session.messages[2:] == [{"role": "assistant", "content": "class A {\n    return mapper.selectById(id);\n}"}]
    assert "".join(shown) == "class A {\n    return mapper.selectById(id);\n}"


def test_recovery262_progress_stops_after_five_extra_requests():
    session = Session("SYS", "m", env={})
    model = Model([replace(reply("a"*i), finish_reason="length") for i in range(1, 9)])
    result = run(session, model)
    assert result.status == "failed"
    assert len(model.requests) == 6
    assert session.messages[-1]["content"] == "aaaaaa"


def test_recovery262_disconnect_then_idle_then_exact_or_rewrite():
    from ruocun.client.resilient import IdleTimeoutError
    session = Session("SYS", "m", env={})
    model = Model([
        replace(reply("hello"), status="partial", finish_reason=None),
        replace(reply("hello world"), status="failed", finish_reason=None, watchdog_triggered=True,
                error_exception=IdleTimeoutError("synthetic timeout", None)),
        reply("world?"), reply("world?"), reply("hello world!")])
    result = run(session, model, env={"RUOCUN_HARD_RETRY_DELAY_MS": "1"})
    assert result.status == "complete" and len(model.requests) == 5
    assert session.messages[1:] == [{"role": "assistant", "content": "hello world!"}]
    assert "重新生成" in model.requests[-1]["messages"][-1]["content"]


@pytest.mark.parametrize("reason", ["length", "partial", "content_filter", "incomplete"])
def test_recovery262_mixed_batch_cannot_dispatch_any_call(reason):
    session, registry = Session("SYS", "m", env={}), Registry()
    broken = replace(reply("checking", [call(), call('{"path":', call_id="bad")]),
                     finish_reason=None if reason == "partial" else reason,
                     status="partial" if reason == "partial" else "complete")
    model = Model([broken, reply("done")])
    result = run(session, model, registry, env={"RUOCUN_HARD_RETRY_DELAY_MS":"1"})
    assert not registry.executed and not any(m.get("tool_calls") for m in session.messages)
    if reason in {"length", "partial"}:
        assert result.status == "complete" and "拆分" in model.requests[-1]["messages"][-1]["content"]
    else:
        assert result.status == "failed" and len(model.requests) == 1


def test_recovery262_staged_new_file_is_published_only_as_one_authorized_write(tmp_path):
    target = tmp_path / "a.txt"
    registry = ToolRegistry()
    registry.register(writeFileTool)
    session = Session("SYS", "m", env={})
    approvals = []

    async def authorize(name, args):
        approvals.append((name, args.copy()))
        return True

    steps = iter([
        replace(reply(calls=[call('{"path":"a.txt","content":"cut', "Write")]), finish_reason="length"),
        reply(calls=[call('{"path":"a.txt","index":1,"content":"first","final":false}', "StageWrite", "p1")]),
        reply(calls=[call('{"path":"a.txt","index":2,"content":" second","final":true}', "StageWrite", "p2")]),
        reply("done")])
    def model(opts, context):
        if any(tool["function"]["name"] == "StageWrite" for tool in opts["tools"]):
            assert not target.exists()
        return next(steps, reply(error="unexpected"))
    result = run(session, model, registry, authorization=ToolAuthorization(approve=authorize),
                 context=ToolContext(str(tmp_path)))
    assert result.status == "complete"
    assert approvals == [("Write", {"path":"a.txt", "content":"first second"})]
    assert target.read_text() == "first second"
    assert "StageWrite" not in json.dumps(session.messages)


def test_recovery262_rechecks_input_before_retry_and_retires_old_draft():
    session = Session("SYS", "m", env={})
    session.messages.append({"role":"user", "content":"Use MySQL"})
    model = Model([replace(reply("old SQL"), finish_reason="length"), reply("new plan")])
    async def boundary():
        if model.requests:
            session.messages.append({"role":"user", "content":"Use PostgreSQL"})
    result = run(session, model, on_boundary=boundary)
    assert result.status == "complete"
    assert model.requests[-1]["messages"][-1]["content"] == "Use PostgreSQL"
    assert session.messages[-1]["content"] == "new plan"


def test_recovery262_preflight_includes_draft_and_can_shorten_it():
    session = Session("SYS", "m", env={})
    session.messages.append({"role":"user", "content":"write"})
    first = "a" * 500 + "end"
    model = Model([replace(reply(first), finish_reason="length"), reply("a"*125 + "end!")])
    checked = []
    async def preflight(opts):
        checked.append(opts["messages"][-1]["content"])
        return opts
    result = run(session, model, context_hooks=ContextHooks(request_preflight=preflight))
    assert result.status == "complete" and session.messages[-1]["content"] == first + "!"
    assert checked[-1].endswith("a"*125 + "end")


def test_recovery262_child_steps_cannot_spend_parent_reserve():
    # A real subturn receives the shared context just as a child agent spawned by a tool does.
    session = Session("SYS", "m", env={})
    registry = ToolRegistry()
    outcomes = []
    async def child(args, ctx):
        sub = Session("SYS", "child", env={})
        model = Model([replace(reply("ok"), finish_reason="length"), reply("ok!")])
        outcome = await run_turn(sub, {"model":"child", "background":True}, Registry(),
                                 replace(ctx, subagentDepth=1), authorization=ToolAuthorization(approve=approve),
                                 request=model, env={})
        outcomes.append(outcome.status)
        return "recorded"
    registry.register(Tool("Child", "child", {"type":"object"}, "read", child))
    steps = [reply(calls=[call("{}", "Child", str(i))]) for i in range(16)]
    model = Model(steps + [replace(reply("a"*i), finish_reason="length") for i in range(1,6)] + [reply("aaaaa!")])
    assert run(session, model, registry).status == "complete"
    assert outcomes == ["complete"] * 15 + ["failed"]
    assert session.messages[-1]["content"] == "aaaaa!"


def test_recovery262_transport_retries_share_step_limit():
    from ruocun.client.client import HttpResponse
    from ruocun.client.resilient import streamChatResilient
    session = Session("SYS", "m", env={})
    sends = []
    def send(*_):
        sends.append(True)
        if len(sends) % 2 == 0:
            raise ConnectionResetError("synthetic")
        frame = {"choices":[{"delta":{"content":"x" * len(sends)}, "finish_reason":"length"}]}
        return HttpResponse(200, {}, iter([("data: "+json.dumps(frame)+"\n\n").encode()]))
    def model(opts, context):
        return streamChatResilient(opts, transport=send, context=replace(context, sleep=lambda _:None), env={})
    result = run(session, model, env={"RUOCUN_HARD_RETRY_DELAY_MS":"1"})
    assert result.status == "failed" and len(sends) == 6
    assert session.messages[-1]["content"] == "xxxxx"


def test_recovery262_confirmed_command_is_not_duplicated_by_replan():
    effects = []
    async def command(args, ctx):
        effects.append(args["command"])
        return "ok"
    registry = ToolRegistry()
    registry.register(Tool("Bash", "bash", {"type":"object"}, "exec", command))
    def bash(identity):
        return reply(calls=[call('{"command":"synthetic-effect"}', "Bash", identity)])
    model = Model([bash("first"), replace(bash("cut"), finish_reason="length"), bash("new"), reply("done")])
    result = run(Session("SYS", "m", env={}), model, registry)
    assert result.status == "complete" and effects == ["synthetic-effect"]


@pytest.mark.parametrize("cancelled", [True, False])
def test_recovery262_preserves_last_verified_draft_on_cancel_or_empty_timeout(cancelled):
    from ruocun.client.resilient import IdleTimeoutError
    session = Session("SYS","m",env={})
    timeout = replace(reply("unverified" if cancelled else ""), status="failed", cancelled=cancelled,
                      finish_reason=None, error_exception=IdleTimeoutError("synthetic"))
    model = Model([replace(reply("prefix"), finish_reason="length"), timeout, reply("other"),
                   reply("prefix suffix")])
    result = run(session, model, env={"RUOCUN_HARD_RETRY_DELAY_MS":"1"})
    assert result.status == ("cancelled" if cancelled else "complete")
    assert session.messages[-1]["content"] == ("prefix" if cancelled else "prefix suffix")


def test_recovery262_all_extra_requests_and_hard_cost_share_the_gate():
    for hard in [False, True]:
        session = Session("SYS", "m", env={})
        billed = replace(reply(), usage={"prompt_tokens":10, "completion_tokens":10})
        if hard:
            session.budgetCNY = 1
            session.process_cost = lambda: 2 if session.usage["completionTokens"] else 0
        model = Model([billed, billed] + [replace(reply("a"*i), finish_reason="length") for i in range(1, 6)])
        result = run(session, model, policy=TurnPolicy(budget_hard=hard))
        assert result.status in ("failed", "budget_limit")
        assert len(model.requests) == (1 if hard else 6)


def test_recovery262_prior_effect_is_guarded_after_read_and_background_data():
    session = Session("SYS", "m", env={})
    registry = ToolRegistry()
    effects = []
    async def command(args, ctx):
        effects.append(args["command"])
        return "ok"
    async def read(args, ctx):
        return "read"
    registry.register(Tool("Bash", "bash", {"type":"object"}, "exec", command))
    registry.register(Tool("Read", "read", {"type":"object"}, "read", read))
    def bash(identity):
        return call('{"command":"synthetic-effect"}', "Bash", identity)
    model = Model([reply(calls=[bash("original")]), replace(reply(calls=[bash("cut")]),finish_reason="length"),
                   reply(calls=[call("{}", "Read", "read")]), reply(calls=[bash("retry")]), reply("done")])
    async def boundary():
        if len(model.requests) == 2:
            session.messages.append({"role":"user","content":"synthetic background data"})
    result = run(session, model, registry, on_boundary=boundary, events=TurnEvents(human_input_id=lambda: "same"))
    assert result.status == "complete" and effects == ["synthetic-effect"]


def test_recovery262_server_overflow_compacts_before_resuming_exact_draft():
    session = Session("SYS", "m", env={})
    session.messages += [{"role":"assistant", "content":"long old answer"}, {"role":"user","content":"work"}]
    model = Model([replace(reply("class Test"),finish_reason="length"), reply(error="maximum context length exceeded"),
                   reply("class Test {}")])
    async def compact():
        session.messages.pop(1)
    result = run(session, model, context_hooks=ContextHooks(compact=compact))
    assert result.status == "complete" and session.messages[-1]["content"] == "class Test {}"
    assert model.requests[-1]["messages"][1] == {"role":"user", "content":"work"}


def test_recovery262_tool_free_structured_answer_does_not_gain_access_to_tools():
    session, registry = Session("SYS", "m", env={}), Registry()
    model = Model([replace(reply('{"value":'), finish_reason="length"), reply(calls=[call()]), reply('{"value":1}')])
    result = asyncio.run(run_turn(session, {"model":"m","extra":{"tool_choice":"none",
                         "response_format":{"type":"json_object"}}}, registry, ToolContext("synthetic"),
                         authorization=ToolAuthorization(approve=approve), request=model))
    assert not registry.executed
    assert result.status == "complete" and session.messages[-1]["content"] == '{"value":1}'
    assert not model.requests[1].get("tools")


def test_recovery262_streams_only_after_exact_anchor_before_final_frame():
    import threading
    seen = threading.Event()
    chunks = []
    def emit(delta):
        chunks.append(delta["text"])
        if delta["text"] == "tail":
            seen.set()
    def model(opts, context):
        if len(opts["messages"]) == 1:
            context.on_delta({"kind":"content", "text":"prefix"})
            return replace(reply("prefix"), finish_reason="length")
        for text in ("pre", "fixtail"):
            context.on_delta({"kind":"content", "text":text})
        if not seen.wait(1):
            return reply(error="no live suffix")
        return reply("prefixtail!")
    result = run(Session("SYS", "m", env={}), model, events=TurnEvents(on_delta=emit))
    assert result.status == "complete"
    assert "".join(chunks) == "prefixtail!"


def test_recovery262_still_broken_replan_never_executes_valid_sibling():
    session, registry = Session("SYS", "m", env={}), Registry()
    broken = reply(calls=[call(), call('{"path":', call_id="bad")])
    model = Model([replace(broken, finish_reason="length"), replace(broken, finish_reason="tool_calls"), reply("done")])
    result = run(session, model, registry)
    assert result.status == "complete" and not registry.executed
    assert not any(m.get("tool_calls") for m in session.messages)


def test_recovery262_silent_disconnect_does_not_repeat_displayed_text():
    session, shown = Session("SYS", "m", env={}), []
    steps = iter([replace(reply("123"), finish_reason="length"), replace(reply(""), status="partial"),
                  reply("123456")])
    def model(opts, context):
        response = next(steps)
        context.on_delta({"kind": "content", "text": response.message["content"]})
        return response
    result = run(session, model, env={"RUOCUN_HARD_RETRY_DELAY_MS": "1"},
                 events=TurnEvents(on_delta=lambda value: shown.append(value["text"])))
    assert result.status == "complete"
    assert "".join(shown) == "123456"


def test_recovery262_resumed_child_charges_same_last_request_as_parent():
    session = Session("SYS", "m", env={})
    registry = ToolRegistry()
    outcomes = []
    async def child(args, ctx):
        sub = Session("SYS", "child", env={})
        snapshot = dict(used=19, children=12, attempts=1, stalled=0, text="ok", tools=False, turns=0, restarts=0)
        outcome = await run_turn(sub, {"model": "child"}, Registry(), replace(ctx, subagentDepth=1),
                                 authorization=ToolAuthorization(approve=approve), request=Model([reply("ok!")]),
                                 policy=TurnPolicy(resume_generation=snapshot), env={})
        outcomes.append(outcome.status)
        return "recorded"
    registry.register(Tool("Child", "child", {"type": "object"}, "read", child))
    model = Model([reply(calls=[call("{}", "Child")]), replace(reply("abc"), finish_reason="length"), reply("abcd")])
    result = run(session, model, registry)
    assert outcomes == ["complete"]
    assert result.status == "failed" and len(model.requests) == 2


def test_recovery262_cancel_during_preflight_saves_only_the_last_verified_draft():
    session = Session("SYS", "m", env={})
    model = Model([replace(reply("class Demo"), finish_reason="length")])
    async def preflight(opts):
        if len(model.requests):
            raise InterruptedError
        return opts
    result = run(session, model, context_hooks=ContextHooks(request_preflight=preflight))
    assert result.status == "cancelled" and len(model.requests) == 1
    assert session.messages[1:] == [{"role": "assistant", "content": "class Demo"}]


def test_recovery262_after_reopening_confirmed_tool_batch_does_not_run_same_command_again():
    session = Session("SYS", "m", env={})
    registry = ToolRegistry()
    effects = []
    async def command(args, ctx):
        effects.append(args["command"])
        return "done"
    registry.register(Tool("Bash", "bash", {"type": "object"}, "exec", command))
    session.messages.extend([
        {"role": "user", "content": "apply once"},
        {"role": "assistant", "tool_calls": [call('{"command":"apply"}', "Bash", "saved")]},
        {"role": "tool", "tool_call_id": "saved", "content": "completed"},
    ])
    model = Model([reply(calls=[call('{"command":"apply","timeout_ms":100}', "Bash", "new")]), reply("done")])
    result = run(session, model, registry, policy=TurnPolicy(completed_tool_batches=1))
    assert result.status == "complete"
    assert effects == []


def _numbered_java(count):
    rows = [f"    public static final int USER_{i:03d} = {i};" for i in range(1, count + 1)]
    return "\n".join(["public class UserService {", *rows, "}"])


def _run_streamed_java(*responses):
    session = Session("SYS", "m", env={})
    session.messages.append({"role": "user", "content": "生成 Java 类"})
    packets = iter(responses)
    shown = []

    def model(opts, context):
        response = next(packets, reply(error="synthetic stream exhausted"))
        text = response.message["content"]
        for offset in range(0, len(text), 11):
            context.on_delta({"kind": "content", "text": text[offset:offset + 11]})
        return response

    result = run(session, model, events=TurnEvents(on_delta=lambda delta: shown.append(delta["text"])))
    return result.status, "".join(shown), session.messages[2:]


def test_recovery262_lines_longer_exact_overlap_is_displayed_once():
    # 真实样本 text-a：在第 10 条声明中断，模型从第 7 条行首复述了 153 个字符。
    expected = _numbered_java(24)
    draft = expected[:432]
    replay = expected[expected.index("    public static final int USER_007"):]
    result = _run_streamed_java(replace(reply(draft), finish_reason="length"), reply(replay))
    assert result == ("complete", expected, [{"role": "assistant", "content": expected}])


def test_recovery262_lines_two_consecutive_limits_advance_the_same_draft():
    # 每次切在 USER_ 后，第二段从第 13 行开始（重合 119），第三段从第 23 行开始（重合 162）。
    expected = _numbered_java(28)
    second = expected.index("    public static final int USER_013")
    third = expected.index("    public static final int USER_023")
    cut = expected.index("026 = 26;")
    result = _run_streamed_java(
        replace(reply(expected[:653]), finish_reason="length"),
        replace(reply(expected[second:cut]), finish_reason="length"),
        reply(expected[third:]),
    )
    assert result == ("complete", expected, [{"role": "assistant", "content": expected}])


def test_recovery262_lines_short_fragment_cannot_authorize_a_splice():
    expected = _numbered_java(24)
    draft = expected[:247]  # 断流 A 的最后 10 个字符为常见行首。
    result = _run_streamed_java(
        replace(reply(draft), finish_reason="length"),
        reply("    public static final int USER_099 = 99;\n}"),
        reply(expected[119:]),
    )
    assert result == ("complete", expected, [{"role": "assistant", "content": expected}])


def test_recovery262_lines_repeated_block_preserves_the_draft_until_disambiguated():
    block = "    // This shared section appears in more than one function.\n    prepareRequest();\n"
    draft = "void read() {\n" + block + "    fetch();\n}\nvoid write() {\n" + block
    expected = draft + "    publish();\n}"
    result = _run_streamed_java(
        replace(reply(draft), finish_reason="length"),
        reply(block + "    fetch();\n}"),
        reply(draft[-128:] + "    publish();\n}"),
    )
    assert result == ("complete", expected, [{"role": "assistant", "content": expected}])


def test_recovery262_lines_double_echo_in_one_response_is_not_new_content():
    expected = _numbered_java(24)
    draft = expected[:432]
    start = expected.index("    public static final int USER_007")
    result = _run_streamed_java(
        replace(reply(draft), finish_reason="length"),
        reply(draft[start:] + expected[start:]),
        reply(expected[start:]),
    )
    assert result == ("complete", expected, [{"role": "assistant", "content": expected}])


def test_recovery262_lines_indentation_alone_cannot_identify_a_position():
    spaces = " " * 72
    draft = _numbered_java(8)[:-1] + spaces
    result = _run_streamed_java(
        replace(reply(draft), finish_reason="length"),
        reply(spaces + "wrong"),
        reply(draft[-128:] + "}"),
    )
    expected = draft + "}"
    assert result == ("complete", expected, [{"role": "assistant", "content": expected}])


@pytest.mark.parametrize("first_echo,second_echo", [(153, 128), (128, 128), (128, 153), (153, 111)])
def test_recovery262_lines_second_echo_never_reaches_display(first_echo, second_echo):
    expected = _numbered_java(24)
    draft = expected[:432]
    result = _run_streamed_java(
        replace(reply(draft), finish_reason="length"),
        reply(draft[-first_echo:] + expected[432 - second_echo:]),
        reply(expected[432 - 128:]),
    )
    assert result == ("complete", expected, [{"role": "assistant", "content": expected}])


def test_recovery262_lines_retry_prompts_for_whole_lines_after_unusable_echo():
    expected = _numbered_java(28)
    draft = expected[:653]
    session = Session("SYS", "m", env={})
    shown = []
    attempts = []

    def model(opts, context):
        # 模型从行首复述时可接续。收到半行开头的提示时只复述 33 字符的通用前缀。
        if not attempts:
            response = replace(reply(draft), finish_reason="length")
        else:
            prompt = opts["messages"][-1]["content"]
            tail = prompt.partition("\n")[2]
            while tail and not draft.endswith(tail):
                tail = tail.partition("\n")[2]
            if tail.startswith("    public static final int USER_"):
                response = reply(tail + expected[653:])
            else:
                response = reply(expected[620:])
        attempts.append(response)
        context.on_delta({"kind": "content", "text": response.message["content"]})
        return response

    result = run(session, model, events=TurnEvents(on_delta=lambda delta: shown.append(delta["text"])))
    assert result.status == "complete"
    assert "".join(shown) == expected == session.messages[-1]["content"]
    assert len(attempts) <= 3
