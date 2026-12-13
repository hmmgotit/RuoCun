"""发布已核对的单个 Git 分支。项目代码打包时仍在系统沙箱内。"""
from __future__ import annotations

import asyncio
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..agent.worktree import GitBoundaryError, GitCommand, GitMutationUnknown
from ..platform.process_tree import run_foreground_plan
from ..platform.shell_plan import buildShellPlan
from .sandbox import prepareShellExecutionPlan
from .schema import objectSchema
from .ssrf import publicPeers
from .types import Tool, ToolContext, ToolRejected

_REMOTE = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,160}")
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_DIRECT = re.compile(rf"(?:请\s*|please\s+)?(?:把当前(?:功能)?分支推(?:送)?到\s*|push (?:the )?current branch to )({_REMOTE})[。.!！]?", re.I)
_FORCE = re.compile(rf"(?:请\s*)?把当前(?:功能)?分支强制推送到\s*({_REMOTE})[，,]\s*覆盖远端提交\s*({_OID.pattern})[。！!]?", re.I)


def _git(root: Path) -> GitCommand:
    keep = {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "HOME", "USERPROFILE",
            "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR", "LANG", "SYSTEMDRIVE"}
    git = GitCommand({k: v for k, v in os.environ.items() if k.upper() in keep}, isolated=True, timeout=120)
    if not git.executable or Path(git.executable).resolve().is_relative_to(root.resolve()):
        raise GitBoundaryError("需要工作区之外的 Git 安装。")
    git.environment.update(GIT_ALLOW_PROTOCOL="https", GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    return git


def _target(root: Path, remote: str) -> dict[str, str]:
    if not re.fullmatch(_REMOTE, remote):
        raise GitBoundaryError("远端名称无效。")
    git = _git(root)
    if Path(git.read(root, "rev-parse", "--show-toplevel")).resolve() != root.resolve():
        raise GitBoundaryError("推送的仓库根目录必须与当前工作区一致。")
    def values(key: str) -> list[str]:
        return git.run(root, ["config", "--local", "--no-includes", "--get-all", f"remote.{remote}.{key}"],
                       allow=(0, 1)).stdout.decode("utf-8").splitlines()
    urls = values("pushurl") or values("url")
    if len(urls) != 1:
        raise GitBoundaryError("需要一个确定的 Git 推送地址。")
    url = urlsplit(urls[0])
    if (url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None
            or url.query or url.fragment or any(c.isspace() or ord(c) < 32 or c == "\\" for c in urls[0])):
        raise GitBoundaryError("此客户端支持一个不含凭据的 HTTPS 仓库地址。")
    branch = git.read(root, "symbolic-ref", "--quiet", "--short", "HEAD")
    commit = git.read(root, "rev-parse", "--verify", "HEAD^{commit}")
    if not _BRANCH.fullmatch(branch) or not _OID.fullmatch(commit):
        raise GitBoundaryError("当前分支或提交无法核实。")
    return {"remote": remote, "url": urls[0], "branch": branch, "commit": commit}


def requestedPush(root: Path, original: str) -> dict[str, str] | None:
    if match := _DIRECT.fullmatch(original.strip()) or _FORCE.fullmatch(original.strip()):
        try:
            target = _target(root, match[1])
            if match.re is _FORCE:
                target["expectedRemoteCommit"] = match[2].lower()
            return target
        except (OSError, ValueError):
            pass
    return None


def _transfer(git: GitCommand, bundle: Path, args: Mapping[str, str], signal: threading.Event) -> str:
    ref = "refs/heads/" + args["branch"]
    url, commit = args["url"], args["commit"]
    with tempfile.TemporaryDirectory(prefix="ruocun-git-") as directory:
        clean = Path(directory).resolve()
        project = bundle.parent.parent.resolve()
        if clean.is_relative_to(project) or bundle.resolve() != bundle:
            raise GitBoundaryError("传输需要项目外的临时目录和项目内的常规数据包。")
        entry = bundle.lstat()
        if not stat.S_ISREG(entry.st_mode) or getattr(entry, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise GitBoundaryError("沙箱数据包不是常规文件。")
        snapshot = clean / "input.bundle"
        with bundle.open("rb") as source, snapshot.open("xb") as destination:
            if not os.path.samestat(entry, os.fstat(source.fileno())) or bundle.resolve() != bundle:
                raise GitBoundaryError("沙箱数据包在交接期间已变化。")
            shutil.copyfileobj(source, destination)
        git.run(clean, ["init", "--bare", "--template="])
        # 仅在这个由程序初始化的裸仓库里运行联网客户端，项目配置和钩子不参与传输。
        heads = git.read(clean, "bundle", "list-heads", str(snapshot), ref).split()
        if heads != [commit, ref]:
            raise GitBoundaryError("批准的提交发生变化。")
        git.run(clean, ["bundle", "unbundle", str(snapshot)])
        target = urlsplit(url)
        host, port = (target.hostname or "").encode("idna").decode("ascii"), target.port or 443
        peers = publicPeers(host, port)
        addresses = ",".join(f"[{peer}]" if ":" in peer else peer for peer in peers)
        options = ["-c", "http.followRedirects=false", "-c", "http.proxy=", "-c", f"http.curloptResolve={host}:{port}:{addresses}",
                   "-c", "push.followTags=false", "-c", "credential.useHttpPath=true"]
        if os.name == "nt":
            # Git for Windows 的受信安装提供 Credential Manager，项目不接触凭据。
            install = Path(git.executable or "").resolve().parent.parent
            manager = install / "mingw64/bin/git-credential-manager.exe"
            if manager.is_file():
                git.environment["PATH"] = os.pathsep.join((str(manager.parent), str(Path(git.executable or "").parent),
                                                         str(Path(os.environ["SystemRoot"]) / "System32")))
                options += ["-c", "credential.helper=manager"]
        def current() -> str:
            answer = git.read(clean, *options, "ls-remote", "--refs", "--", url, ref).split()
            return answer[0] if len(answer) == 2 and answer[1] == ref else ""
        if signal.is_set():
            raise GitBoundaryError("推送已取消。")
        if current() == commit:
            return f"远端已有 {args['branch']} {commit}。"
        lease = args.get("expectedRemoteCommit", "")
        force = [f"--force-with-lease={ref}:{lease}"] if lease else []
        if signal.is_set():
            raise GitBoundaryError("推送已取消。")
        result = git.run(clean, [*options, "push", "--porcelain", "--no-verify", *force, "--", url, f"{commit}:{ref}"],
                         allow=(0, 1, 128), mutation=True)
        actual = current()
        if actual == commit:
            return f"已推送 {args['branch']} {commit}。"
        if result.returncode and actual:
            raise GitBoundaryError(f"远端分支当前为 {actual}。请核对分歧及覆盖授权后再继续。")
        raise GitBoundaryError("推送未得到远端确认。")


async def _handler(args: dict[str, Any], ctx: ToolContext) -> str:
    root = Path(ctx.cwd or ctx.workspaceRoot).resolve()
    try:
        expected = await asyncio.to_thread(_target, root, args["remote"])
        if any(args[key] != value for key, value in expected.items()):
            raise GitBoundaryError("远端地址、当前分支或提交与批准的目标不一致。")
        if "expectedRemoteCommit" in args and not _OID.fullmatch(args["expectedRemoteCommit"]):
            raise GitBoundaryError("覆盖操作需要完整的远端提交号。")
        git = _git(root)
        with tempfile.TemporaryDirectory(prefix=".ruocun-push-", dir=root) as directory:
            bundle = Path(directory) / "branch.bundle"
            parts = [str(git.executable), "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false",
                     "bundle", "create", bundle.relative_to(root).as_posix(), "refs/heads/" + args["branch"]]
            if sys.platform == "win32" and any(c in str(git.executable) for c in '%!"&|<>^'):
                raise GitBoundaryError("Git 安装路径不能安全表示为 cmd 参数。")
            command = f'"{parts[0]}" ' + subprocess.list2cmdline(parts[1:]) if os.name == "nt" else shlex.join(parts)
            plan = await prepareShellExecutionPlan(buildShellPlan(command, str(root), analyze=False), ctx)
            packaged = await asyncio.to_thread(run_foreground_plan, plan, ctx.signal)
            if (sys.platform == "win32" and plan.sandbox and packaged.code == 128
                    and packaged.stderr.strip() == "fatal: Unable to read current working directory: Permission denied"):
                raise GitBoundaryError("沙箱内 Git 无法读取项目当前目录，分支未打包，未连接远端。请核对项目所在卷和目录权限。")
            if packaged.code or ctx.signal.is_set() or not bundle.resolve().is_relative_to(root):
                raise GitBoundaryError("未在选定的执行环境中生成可用的分支数据包。")
            return await asyncio.to_thread(_transfer, git, bundle, args, ctx.signal)
    except (OSError, ValueError, GitMutationUnknown, ToolRejected) as error:
        return f"Error: {error}"


pushBranchTool = Tool(
    "PushBranch", "将已核对的当前分支推送到该仓库的 HTTPS 远端。普通推送自动保护共享历史。只有已明确授权覆盖时才提供 expectedRemoteCommit。",
    objectSchema({key: {"type": "string", "minLength": 1} for key in ("remote", "url", "branch", "commit", "expectedRemoteCommit")},
                 ["remote", "url", "branch", "commit"]), "network", _handler, shouldDefer=True, persistentEffect=True,
)
