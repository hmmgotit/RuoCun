"""把 Bash 工具请求转换为 Shell 执行计划，应用批准的沙箱边界后交给执行后端。

本模块还负责整理输出、创建备份和保存超长输出。宿主程序执行这些写入时也要核对路径策略。
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import sys
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

from ..permissions.host_retry import outputTarget
from ..platform.process_tree import (
    ShellGroupExitUnconfirmed,
    ShellLaunchRejected,
    ShellOutputDenied,
    run_foreground_plan,
)
from ..platform.sandbox_policy import SandboxPolicy
from ..platform.shell_lifetime import ShellLease
from ..platform.shell_plan import buildShellPlan
from .execute import ShellToolOutput
from .paths import classifyPath
from .sandbox import directoryLease, prepareShellExecutionPlan
from .test_action import (
    TEST_ACTION_SCHEMA,
    TestReceipt,
    relative_name,
    test_command_args,
    test_directory,
    test_fingerprints,
)
from .types import Tool, ToolContext, ToolRejected

_PYTHON_INLINE = re.compile(r"(?:^|[\s;&|])python3?\s+-c\b")
_DB_EXT = r"db|db3|sqlite3?|mdb|accdb|rdb|aof|fdb|gdb|kdbx|dbf"
_DB_BACKUP_SUFFIX = ".ruocun-backup"
_TEXT_EXT = r"jsonl?|md|txt|log|csv|ya?ml|toml|ini|tsv"
_CRASH = re.compile(
    r"Segmentation fault|core dumped|\bSIG(SEGV|ABRT|ILL|FPE|BUS)\b|"
    r"malloc\(\):\s*(corrupted|invalid)|free\(\):\s*(invalid|double free)|"
    r"double free or corruption|stack smashing detected|AddressSanitizer|^Aborted(?:\s*\(core dumped\))?\s*$",
    re.I | re.M,
)
_pythonInlineStreak = 0
_pythonInlineNudged = False


def _references(command: str, extensions: str) -> list[str]:
    # 按后缀提取可能出现在命令里的路径，匹配 Windows 盘符和带引号的空格路径。
    pattern = re.compile(
        rf"(['\"])([^'\"\r\n]+\.(?:{extensions})(?!\w))\1|"
        rf"((?:[A-Za-z]:[\\/]|[.\w/\\])[\w./\\:-]*\.(?:{extensions})(?!\w))", re.I
    )
    return [match.group(2) or match.group(3) for match in pattern.finditer(command)]


def _backup_databases(command: str, cwd: str, *, workspace_only: bool = False, policy: SandboxPolicy | None = None) -> str | None:
    targets: dict[Path, str] = {}
    for name in _references(command, _DB_EXT):
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = Path(cwd) / (name + suffix)
            targets[path] = name + suffix
    backed: list[str] = []
    for path, name in targets.items():
        backup = Path(str(path) + _DB_BACKUP_SUFFIX)
        try:
            if policy is not None and not policy.allowsWrite(str(backup.absolute())):
                continue
            if workspace_only and any(classifyPath(cwd, str(candidate)).external for candidate in (path, backup)):
                continue
            if path.is_file() and not backup.exists():
                # 只在备份尚不存在时创建一份，保留最早的备份。
                with path.open("rb") as source, backup.open("xb") as dest:
                    shutil.copyfileobj(source, dest)
                backed.append(name)
        except OSError:
            continue
    if not backed:
        return None
    return (
        f"[自动备份] 检测到命令涉及数据库文件，已在执行前备份到同名 + {_DB_BACKUP_SUFFIX} 后缀"
        f"（{'、'.join(backed)}）；数据库查询也可能自动修复或重写原始文件。"
        "首版退出时保留这些备份；请确认无需恢复后手动清理。"
    )


def _spill_output(content: str, cwd: str, *, workspace_only: bool = False, policy: SandboxPolicy | None = None) -> str:
    if len(content) <= 16000:
        return content
    pointer = ""
    try:
        path = Path(cwd) / ".ruocun" / "spill" / (uuid.uuid4().hex + ".txt")
        if ((not workspace_only or not classifyPath(cwd, str(path)).external)
                and (policy is None or policy.allowsWrite(str(path.absolute())))):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            pointer = f"\n[完整输出 {len(content)} 字符已落盘:{path}；需要完整内容时用Read读取]"
    except OSError:
        pass
    return (
        content[:9600] + f"\n…(已省略中间 {len(content) - 16000} 字符,共 {len(content)} 字符)…\n"
        + content[-6400:] + pointer
    )


async def _handler(args: dict[str, Any], ctx: ToolContext) -> str:
    if "test" in args:
        args = test_command_args(args)
    elif "command" not in args:
        raise ToolRejected("Bash 需要 command 或 test 参数。")
    lease = directoryLease(args, ctx, background=bool(args.get("background")))
    if "stdoutFile" in args and ctx.shellTask is not None and lease is None:
        try:
            lease = ctx.shellTask().acquire(ctx.signal)
        except ValueError as error:
            raise ToolRejected(str(error)) from error
    parent_id = None
    try:
        if "stdoutFile" in args:
            info = outputTarget(args).parent.stat()
            parent_id = (info.st_dev, info.st_ino)
        return await _execute(args, ctx, lease, parent_id)
    except ShellGroupExitUnconfirmed as error:
        if lease is not None:
            lease.fail(error)
        raise
    except ShellOutputDenied as error:
        if (lease is None or lease.is_set() or not ctx.sandboxEnabled or ctx.hostRetry is None
                or ctx.getShellPlan is None or "hostRetry" in args or parent_id is None):
            raise ToolRejected(str(error)) from error
        original = ctx.getShellPlan(args["command"], ctx.cwd or ctx.workspaceRoot)
        token = ctx.hostRetry.record(args, original, lease.owner, parent_id)
        if token is None:
            raise ToolRejected(str(error)) from error
        return ShellToolOutput(f"原生沙箱拒绝创建标准输出文件 {args['stdoutFile']}，用户程序尚未启动。"
                               f"可以用原参数及 hostRetry={token} 提交一次单独审批的宿主请求。", failed=True)
    finally:
        if lease is not None and not lease.transferred and not lease.done.done():
            lease.finish()


async def _execute(args: dict[str, Any], ctx: ToolContext, lease: ShellLease | None = None,
                   parent_id: tuple[int, int] | None = None) -> str:
    global _pythonInlineStreak, _pythonInlineNudged
    background = bool(args.get("background"))
    supported = {"command", "test", "description", "background", "dangerouslyDisableSandbox", "additionalWriteDirectories",
                 "shell", "timeout_ms", "writeScope", "privateLoopback", "stdoutFile", "hostRetry"}
    unsupported = set(args) - supported
    if unsupported:
        return "首版不支持这些Bash参数；命令未执行：" + ", ".join(sorted(unsupported))
    if args.get("dangerouslyDisableSandbox") is True:
        raise ToolRejected("受管 Shell 不能整次绕过系统沙箱，命令未执行。")
    command = args["command"]
    execution_signal = lease or ctx.signal
    if execution_signal.is_set():
        return "[已中断,运行 0s]"
    sleep = re.match(r"^\s*sleep\s+(\d+(?:\.\d+)?)\s*(?:&&|;|\||$)", command)
    if sleep and float(sleep.group(1)) >= 2 and not background:
        return (
            "不要用 sleep 阻塞等待。等待当前会话已登记的后台任务时，单独调用TaskWait；"
            "请直接运行需要完成的前台命令，或将可拆分的工作分步执行。命令未执行。"
        )
    cwd = ctx.cwd or ctx.workspaceRoot
    test = args.get("test")
    root = Path(ctx.executionRoot).resolve()
    if test is not None:
        try:
            cwd = str(test_directory(root, test["cwd"]))
        except (OSError, ValueError) as exc:
            raise ToolRejected("测试工作目录不可用。") from exc
    inline = bool(_PYTHON_INLINE.search(command))
    if inline:
        for name in _references(command, _TEXT_EXT):
            try:
                path = Path(cwd) / name
                if path.is_file() and path.stat().st_size <= 200 * 1024:
                    return (
                        f"不用写 python 脚本——{name} 只有 {path.stat().st_size / 1024:.1f}KB，"
                        "一次Read就能读完，或用Grep定位关键字。命令未执行；复杂处理请先说明理由。"
                    )
            except OSError:
                continue
        _pythonInlineStreak += 1
    else:
        _pythonInlineStreak, _pythonInlineNudged = 0, False
    shell = args.get("shell", "native")
    if shell not in ("native", "linux"):
        raise ToolRejected("不支持所请求的 Shell 类型。")
    if shell == "linux":
        if sys.platform not in {"linux", "win32"}:
            raise ToolRejected("Linux 测试模式需要 Linux 或 Windows WSL2，命令未执行。")
        if os.name == "nt" and background:
            raise ToolRejected("WSL2 Linux 测试模式支持一次前台命令及其子进程。")
        if ctx.getShellPlan is not None and ctx.getLinuxShellPlan is None:
            raise ToolRejected("没有绑定本次 Linux 测试计划的审批入口。")
        plan = (ctx.getLinuxShellPlan(command, cwd) if ctx.getLinuxShellPlan else
                buildShellPlan(command, cwd, analyze=False, shell="linux"))
    else:
        plan = ctx.getShellPlan(command, cwd) if ctx.getShellPlan is not None else buildShellPlan(command, cwd, analyze=False)
    sandbox_enabled = ctx.sandboxEnabled
    if "hostRetry" in args:
        if not sandbox_enabled or ctx.hostRetry is None or ctx.getShellPlan is None:
            raise ToolRejected("宿主重试需要正在使用的沙箱和独立的一次审批。")
        approved = ctx.hostRetry.consume(args, plan)
        execution_plan = replace(plan, sandbox=None, stdoutFile=str(outputTarget(args)),
                                 stdoutParentIdentity=approved.parent, timeoutMs=args.get("timeout_ms"))
        sandbox_enabled = False
    else:
        if "stdoutFile" in args:
            target = outputTarget(args)
            plan = replace(plan, stdoutFile=str(target), stdoutParentIdentity=parent_id)
        execution_plan = await prepareShellExecutionPlan(replace(plan, timeoutMs=args.get("timeout_ms")),
                                                        ctx, args.get("additionalWriteDirectories"),
                                                        scope=args.get("writeScope", "once"),
                                                        privateLoopback=args.get("privateLoopback", False),
                                                        description=args.get("description", ""))
    if background and ctx.managedShell is None:
        return "首版不支持 background=true；命令未执行。请使用前台执行。"
    if background and os.name != "nt":
        raise ToolRejected("当前环境未提供可恢复Shell执行后端，命令未执行。")
    # 备份由宿主程序写入，子进程沙箱的路径限制在此处也需显式检查。
    backup_notice = _backup_databases(command, plan.cwd, workspace_only=True, policy=execution_plan.sandbox)
    output_callback = ctx.onShellOutput
    recording = test if ctx.subagentDepth == 0 and ctx.toolCallId and ctx.projectTestReceipts is not None else None
    source = relative_name(recording["source"]) if recording and "source" in recording else ""
    pytest_addopts = dict(execution_plan.environment).get("PYTEST_ADDOPTS", "")
    before, check_before = test_fingerprints(root, recording, ctx.projectSourceReadable, pytest_addopts=pytest_addopts)
    if plan.wslDistribution is None and ctx.managedShell is not None and (os.name == "nt" or background):
        try:
            managed = await ctx.managedShell.execute(execution_plan, execution_signal, background=background,
                                                     onOutput=output_callback, sandbox_enabled=sandbox_enabled,
                                                     lease=lease, prepared=True)
        except ShellOutputDenied as error:
            if backup_notice:
                raise ToolRejected(f"{backup_notice}\n{error} 已生成备份，本次停止。") from error
            raise
        if isinstance(managed, str):
            return (backup_notice + "\n" if backup_notice else "") + managed
        result = managed
    else:
        result = None
    loop = asyncio.get_running_loop()
    observer_error: str | None = None

    def deliver(stream: Literal["stdout", "stderr"], text: str) -> None:
        nonlocal observer_error
        if output_callback is not None and observer_error is None and not execution_signal.is_set():
            try:
                output_callback(stream, text)
            except Exception as error:
                observer_error = type(error).__name__

    def enqueue(stream: Literal["stdout", "stderr"], text: str) -> None:
        loop.call_soon_threadsafe(deliver, stream, text)

    if result is None:
        execution = asyncio.create_task(asyncio.to_thread(
            run_foreground_plan, execution_plan, execution_signal, onOutput=enqueue if output_callback is not None else None,
        ))
        try:
            result = await asyncio.shield(execution)
        except asyncio.CancelledError:
            execution_signal.set()
            await execution  # 等待真正的进程树退出后，再结束本地等待。
            raise
        except ShellOutputDenied as error:
            if backup_notice:
                raise ToolRejected(f"{backup_notice}\n{error} 已生成备份，本次停止。") from error
            raise
        except ShellLaunchRejected as error:
            raise ToolRejected(str(error)) from error
        except FileNotFoundError as error:
            raise ToolRejected("Shell 启动文件或工作目录不可用，命令未执行。") from error
    ctx.pendingUnverifiedWrites.clear()
    if (recording and ctx.toolCallId and ctx.projectTestReceipts is not None and not result.aborted
            and not result.timedOut and isinstance(result.code, int) and result.code not in {125, 126, 127, 9009}):
        after, check_after = test_fingerprints(root, recording, ctx.projectSourceReadable, pytest_addopts=pytest_addopts)
        ctx.projectTestReceipts[ctx.toolCallId] = TestReceipt(
            str(root), relative_name(recording["cwd"]), tuple(recording["argv"]),
            source if before and after else "", before, after, result.code,
            check_before if check_before == check_after else "")
    elif (test is None and not background and ctx.subagentDepth == 0 and ctx.toolCallId
          and ctx.projectTestReceipts is not None and not result.aborted and not result.timedOut
          and execution_plan.command == command and "hostRetry" not in args and Path(execution_plan.cwd).resolve() == root):
        from ..memory.project_test_invocation import observed_pytest

        observed = observed_pytest(command, str(root), result.code, result.stdout + "\n" + result.stderr,
                                  windows_cmd=os.name == "nt" and shell == "native")
        if observed and (not observed.targets or len(observed.targets) == 1 and observed.targets[0].endswith(".py")
                         and ctx.projectSourceReadable and ctx.projectSourceReadable(observed.targets[0])):
            test_target = observed.targets[0] if observed.targets else ""
            ctx.projectTestReceipts[ctx.toolCallId] = TestReceipt(
                str(root), ".", observed.argv, test_target, "", "", observed.exit_code, observed_condition=observed.condition)
    if ctx.headless and ctx.todoWriteRequired is not None and (
        result.code in {132, 134, 135, 136, 139}
        or _CRASH.search(result.stdout + result.stderr)
    ):
        ctx.todoWriteRequired["done"] = False
    parts: list[str] = []
    if "hostRetry" in args:
        parts.append("[本次在宿主执行；后续命令继续使用会话沙箱]")
    if observer_error is not None:
        parts.append(f"[实时输出不可用（{observer_error}）；完整工具结果保留如下]")
    if backup_notice:
        parts.append(backup_notice)
    if result.stdout.strip():
        parts.append(result.stdout.rstrip())
    if result.stderr.strip():
        parts.append("[stderr]\n" + result.stderr.rstrip())
    status = f"超时 {execution_plan.timeoutMs}ms" if result.timedOut else "已中断" if result.aborted else f"exit {result.code}"
    parts.append(f"[{status},运行 {round(result.elapsedMs / 1000)}s]")
    if inline and _pythonInlineStreak >= 3 and not _pythonInlineNudged:
        _pythonInlineNudged = True
        parts.append(
            f"[提示] 连续 {_pythonInlineStreak} 次用 python3 -c 内联脚本做一次性分析；"
            "简单搜索优先用Grep，通读文件用Read；复杂解析请用Write保存为.py文件后执行。"
        )
    if result.aborted and re.search(r"(?:^|[\s;&|])(apt-get|apt|dpkg|aptitude)(?=\s|$|;|&|\|)", command):
        # 恢复包管理器会再次写入系统，先提示用户单独批准恢复命令。
        parts.append("[需恢复] 包管理器命令被中断；继续前请审批并执行 dpkg --configure -a 检查修复状态。")
    content = _spill_output("\n".join(parts), plan.cwd, workspace_only=True, policy=execution_plan.sandbox)
    return ShellToolOutput(content, failed=result.aborted or result.code != 0)


execShellTool = Tool(
    name="Bash",
    description=(
        "在工作区前台执行Shell命令，返回stdout/stderr和退出码。Windows默认使用cmd语法；"
        "PowerShell/pwsh/Bash须显式调用，按实际方言审批；非Windows使用/bin/sh。"
        "默认不设时限，可用 timeout_ms 指定毫秒数。Ctrl+C停止当前前台受管树；已绑定可恢复后端时支持background=true及同run转后台。"
        "Shell退出后遗留的受管子孙也会停止。查询内容用Grep、查路径用Glob、读文件用Read。"
        "运行测试时优先传 test（cwd、argv、可选 source），能够记录测试进程真实退出码。"
        "执行位置由用户的会话沙箱开关决定。开启沙箱而后端不可用时停止启动。"
        "沙箱可用 additionalWriteDirectories 请求额外写目录，writeScope 指定授权时长。"
    ),
    schema={
        "type": "object",
        "properties": {
            "test": TEST_ACTION_SCHEMA,
            "command": {"type": "string", "description": "要执行的Shell命令；Windows默认cmd，其他解释器显式调用"},
            "shell": {"type": "string", "enum": ["native", "linux"],
                      "description": "Windows 下需要任务内 TCP 服务的前台测试选 linux，使用 WSL2 /bin/sh 和独立回环。服务及客户端须在同次调用中启动。native 使用原生 Shell。"},
            "description": {"type": "string", "description": "命令的语义描述（用于审计日志）"},
            "timeout_ms": {"type": "integer", "minimum": 1, "maximum": 2147483647, "description": "可选的本次命令及其子进程时限，单位毫秒。"},
            "stdoutFile": {"type": "string", "minLength": 1,
                           "description": "原生前台命令的标准输出写入此绝对路径的新文件。适合生成报告，不覆盖已有文件。"},
            "hostRetry": {"type": "string", "minLength": 32, "maxLength": 32,
                          "description": "在支持宿主重试的后端，以同一命令和输出参数申请单次宿主执行。填写原拒绝返回的凭据。"},
            "background": {"type": "boolean", "description": "true启动为可重连后台Shell，默认false"},
            "writeScope": {"type": "string", "enum": ["once", "task", "background"],
                           "description": "额外目录默认仅限本次，task 在当前任务内复用，background 明确授权本次后台进程树。"},
            "privateLoopback": {"type": "boolean", "description": "请求仅本次沙箱运行内的 TCP 回环。"},
            "additionalWriteDirectories": {"type": "array", "items": {"type": "string", "minLength": 1}, "maxItems": 8,
                                           "description": "请求额外可写的绝对目录；按权限模式及 writeScope 审批。WSL2 中按顺序映射到 /grants/1、/grants/2 等。"},
        },
        "anyOf": [{"required": ["command"]}, {"required": ["test"]}],
        "additionalProperties": False,
    },
    capability="exec", handler=_handler,
)
