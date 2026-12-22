"""便携版直接运行随包引擎，开发版从当前工作树加载同版源码。"""
import hashlib
import importlib.util
import os
import runpy
import sys
from pathlib import Path


def main() -> None:
    if not sys.flags.isolated or sys.version_info[:2] != (3, 11):
        raise SystemExit("desktop:version")
    installed = importlib.util.find_spec("ruocun")
    if not installed or not installed.origin:
        raise SystemExit("desktop:version")
    installed_root = Path(installed.origin).resolve().parent
    app = Path(__file__).resolve().parent
    portable = app.name.casefold() == "app" and app.parent.name.casefold() == "resources"
    try:
        if portable:
            runtime = app.parents[1] / "runtime"
            if Path(sys.executable).resolve() != runtime / "python.exe" or not installed_root.is_relative_to(runtime):
                raise SystemExit("desktop:version")
        else:
            src = app.parent / "src"
            source_version = (src / "ruocun" / "version.py").read_text("utf-8")
            if (installed_root / "version.py").read_text("utf-8") != source_version:
                raise SystemExit("desktop:version")
            sys.path.insert(0, str(src))
        from ruocun.version import __version__

        if __version__ != "3.0.0":
            raise SystemExit("desktop:version")
    except (ImportError, OSError, UnicodeError) as exc:
        raise SystemExit("desktop:version") from exc

    action = sys.argv.pop(1) if len(sys.argv) > 1 else ""
    if action == "history":
        runpy.run_module("ruocun.desktop.history", run_name="__main__")
        return
    if action == "sandbox-check":
        from ruocun.platform.sandbox import checkSandbox

        message, status = checkSandbox()
        print(message)
        raise SystemExit(status)
    if action != "session":
        raise SystemExit("desktop:action")
    from ruocun.platform.windows.durable_file import ensure_private_dir

    if not portable:
        # 开发态的 IPC 辅助进程使用已安装包，必须与工作树的受管执行组件逐项匹配。
        from ruocun.tools.shell_runner import package_files

        for name, digest in package_files().items():
            if hashlib.sha256((installed_root / name).read_bytes()).hexdigest() != digest:
                raise SystemExit("desktop:version")
    home = Path(os.environ["AGENT_DECK_HOME"])
    ensure_private_dir(home)
    # Windows 的 venv 启动器不一定与实际 Python 进程共用 PID。
    print(f"RuoCunDesktop:{os.getpid()}", flush=True)
    runpy.run_module("ruocun", run_name="__main__")


if __name__ == "__main__":
    main()
