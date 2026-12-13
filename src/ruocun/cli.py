"""把命令行参数分派到若存的启动入口。

版本、帮助、内部子进程、技能安装和合成演示由这里直接分流。其余参数交给 agent.runtime.run_cli，由它装配实际对话和终端界面。
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from importlib.resources import files
from pathlib import Path

from .version import __version__


def _error(message: str) -> None:
    print(message, file=sys.stderr)


def _demo(arguments: list[str], flag: str) -> int:
    import json

    tail = arguments[arguments.index(flag) + 1:]
    if not tail:
        _error(f"RuoCun：{flag} 需要合成配置目录。")
        return 71
    error: type[RuntimeError]
    if flag == "--chat-demo":
        from .chat_demo import ChatConfigError, run_chat_demo

        run, prompt, title, error = run_chat_demo, "你好", "一次性对话", ChatConfigError
    else:
        from .responses_demo import run_responses_demo

        run, prompt, title, error = run_responses_demo, "看图并读文件", "Responses 演示", RuntimeError
    model = None
    words = []
    args = iter(tail[1:])
    for arg in args:
        if arg == "--model" and (value := next(args, None)) is not None:
            model = value
        else:
            words.append(arg)
    try:
        report = run(Path(tail[0]), " ".join(words) or prompt, model_override=model)
    except (error, OSError, ValueError) as exc:
        _error(f"RuoCun：{title}失败（{type(exc).__name__}）：{exc}")
        return 71
    print(json.dumps(report, ensure_ascii=False))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    options = arguments[:arguments.index("--")] if "--" in arguments else arguments
    # 内部子进程直接进入各自协议入口，避免初始化普通对话会话。
    if arguments == ["--ruocun-ipc-helper"]:
        from .platform.windows.ipc import helper_main

        return helper_main()
    if len(arguments) == 2 and arguments[0] == "--ruocun-shell-runner":
        from .tools.shell_runner import main as runner_main

        return runner_main(Path(arguments[1]))
    if "--sandbox-check" in options:
        from .platform.sandbox import checkSandbox

        if len(arguments) != 1:
            _error("用法：ruocun --sandbox-check")
            return 2
        message, status = checkSandbox()
        print(message)
        return status
    if "--version" in options or "-v" in options:
        print(f"RuoCun v{__version__}")
        return 0
    if arguments and arguments[0] == "Schedule":
        import asyncio

        from .schedule import ScheduleService

        service = ScheduleService()
        def write(text: str) -> None:
            sys.stdout.write(text)
        action = arguments[1] if len(arguments) > 1 else ""
        try:
            if action == "add" and len(arguments) > 3:
                ok = asyncio.run(service.add(arguments[2], " ".join(arguments[3:]), str(Path.cwd()), write))
            elif action == "list":
                ok = asyncio.run(service.list(write))
            elif action == "remove" and len(arguments) > 2:
                ok = asyncio.run(service.remove(int(arguments[2]), write))
            else:
                _error('用法: ruocun Schedule add "<cron>" "<prompt>" | list | remove <n>')
                return 1
            return 0 if ok else 1
        except Exception as exc:
            _error(f"系统定时未完成（{type(exc).__name__}），请核对现有任务；未自动重试。")
            return 1
    if len(arguments) >= 2 and arguments[:2] == ["Skill", "add"]:
        import asyncio
        import threading

        from .skills.install import installSkills

        source = next((item for item in arguments[2:] if not item.startswith("--")), None)
        if source is None:
            _error("用法: ruocun Skill add <git-url|本地路径> [--user|--project]")
            return 1
        try:
            installed = asyncio.run(installSkills(source, "project" if "--project" in arguments[2:] else "user",
                Path.cwd(), Path.home() / ".ruocun", threading.Event()))
            print(installed.format())
            return 1 if installed.error else 0
        except Exception as exc:
            _error(f"技能安装未确认（{type(exc).__name__}），保留现场，未自动重试。")
            return 1
    if "--help" in options or "-h" in options:
        try:
            help_text = files("ruocun").joinpath("resources/help.zh-CN.txt").read_text(
                encoding="utf-8"
            )
        except (OSError, UnicodeError) as exc:
            _error(f"RuoCun：无法读取帮助资源（{type(exc).__name__}）。")
            return 70
        print(help_text, end="")
        return 0
    for flag in ("--chat-demo", "--responses-demo"):
        if flag in options:
            return _demo(arguments, flag)
    from .agent.runtime import run_cli

    return run_cli(arguments)
