"""便携版的两个终端入口。项目目录始终作为一项参数交给同包若存。"""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def choose_project(setup: bool) -> Path | None:
    current = Path.cwd().resolve()
    use_current = not setup and not current.is_relative_to(ROOT) and current.parent != current
    if use_current:
        print(f"按回车使用当前目录 {current}，或输入另一个项目路径。")
    else:
        print("请粘贴项目文件夹的完整路径，例如 D:\\代码\\我的项目。直接回车取消。")
    while True:
        text = input("项目目录 > ").strip()
        if not text:
            return current if use_current else None
        if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
            text = text[1:-1]
        try:
            path = Path(text)
            if path.is_absolute():
                path = path.resolve(strict=True)
                if path.is_dir() and path.parent != path and not path.is_relative_to(ROOT):
                    return path
        except (OSError, RuntimeError, ValueError):
            pass
        print("请选择可访问的项目文件夹，输入完整路径。请避开磁盘根目录和若存程序目录。")


def terminal_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("ELECTRON_", "NODE_CHANNEL_", "PYTHON", "RUOCUN_DESKTOP", "RUOCUN_DECK"))
           and k not in {"AGENT_DECK_HOME", "NODE_OPTIONS", "RUOCUN_PYTHON", "VIRTUAL_ENV"}}
    # 项目 .env 只补缺项。AUTO_APPROVE 的非空值（包括 "0"）都会开启免审。
    env.update(RUOCUN_LANG="zh", RUOCUN_TRUST="0", RUOCUN_AUTO_APPROVE="",
               RUOCUN_DECK_MANAGED="0", RUOCUN_DECK="0", RUOCUN_OWNED_TERMINAL="0")
    env.setdefault("RUOCUN_USE_KEYCHAIN", "1")
    return env


def main() -> int:
    setup = sys.argv[1] == "setup"
    if setup:
        print("若存 · 首次配置")
        print("未配置账户时会进入向导。请核对项目及信任提示，配置好后在对话框输入 /exit 退出。")
    else:
        print("若存 · 终端")
    project = choose_project(setup)
    if project is None:
        return 0
    command = [sys.executable, "-I", "-X", "utf8", "-m", "ruocun", "--cwd", str(project)]
    # 只有终端自己处理运行中的 Ctrl+C，启动器等待它完成清理。
    child = subprocess.Popen(command, cwd=ROOT, env=terminal_env())
    while True:
        try:
            return child.wait()
        except KeyboardInterrupt:
            continue


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (EOFError, KeyboardInterrupt):
        sys.exit(0)
    except OSError:
        sys.exit("无法启动若存终端。请确认已完整解压，并使用普通 Windows 用户打开。")
