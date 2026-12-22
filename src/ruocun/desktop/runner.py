"""以桌面自己的源码启动受管执行器，解释器与 IPC 辅助进程沿用同版专用环境。"""

import runpy
import sys
from pathlib import Path


def runner_command() -> tuple[str, ...]:
    return sys.executable, "-I", "-X", "utf8", str(Path(__file__).resolve())


if __name__ == "__main__":
    if not sys.flags.isolated or sys.version_info[:2] != (3, 11) or len(sys.argv) != 2:
        raise SystemExit(74)
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    # 复用 CLI 的专用角色分派。执行器仍须先检查清单签名、版本和全部执行组件摘要。
    sys.argv.insert(1, "--ruocun-shell-runner")
    runpy.run_module("ruocun", run_name="__main__")
