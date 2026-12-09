"""Extract a reusable pytest entry point from a completed, foreground shell receipt."""
from __future__ import annotations

import re
import shlex
from dataclasses import dataclass

from .project_clues import test_path
from .secrets import findSecrets

PIPE_ATTEMPT = "[pipeline attempt]"
PIPE_FAILURE = "[pipeline observed failure]"
_LINE = re.compile(r"(?P<run>[^|;&<>$\x60\\\r\n]+?)(?:\s+2>&1)?"
                   r"(?:\s*\|\s*(?P<filter>head|tail)(?:\s+(?:-n\s+[1-9]\d{0,3}|-[1-9]\d{0,3}))?)?\s*\Z")
_SUMMARY = re.compile(r"(?im)^[ \t=]*(?P<counts>(?:\d{1,8} (?:subtests? )?(?:passed|failed|errors?|skipped|xfailed|xpassed|deselected|warnings?)"
                      r"(?:, )?){1,16})(?P<duration> in [\d.]+s(?: \([\d:]+\))?)?[ \t=]*$")
_FLAGS = frozenset({"-q", "-qq", "-v", "-vv", "-s", "-x", "-ra", "--disable-warnings", "--no-header", "--no-cov"})
_TARGET = re.compile(r"(?:[\w-]+/)*(?:[\w-]+\.py|tests?/?)(?:::[A-Za-z_]\w*)*\Z")
_SELECTOR = re.compile(r"[A-Za-z_]\w{0,63}(?: (?:and|or|not|[A-Za-z_]\w{0,63})){0,12}\Z")


def pytest_launcher(argv: tuple[str, ...]) -> tuple[str, ...]:
    if argv[:1] in (("pytest",), ("py.test",)):
        return argv[:1]
    if argv and re.fullmatch(r"python(?:3(?:\.\d{1,2})?)?", argv[0]):
        start = 2 if argv[1:2] == ("-B",) else 1
        if argv[start:start + 2] == ("-m", "pytest"):
            return argv[:start + 2]
    return ()


def pytest_summary(output: str, *, require_duration: bool = True) -> str:
    matches = _SUMMARY.finditer(output[-16000:].replace("\r\n", "\n"))
    return next((match["counts"] for match in reversed(list(matches))
                 if match["duration"] or not require_duration), "")


def summary_failed(summary: str) -> bool:
    return bool(re.search(r"\b[1-9]\d* (?:subtests? )?(?:failed|errors?)\b", summary, re.I))


@dataclass(frozen=True)
class PytestInvocation:
    argv: tuple[str, ...]
    targets: tuple[str, ...]
    exit_code: int | None
    condition: str


def _targets(args: list[str]) -> tuple[str, ...] | None:
    targets = []
    remaining = iter(args)
    for arg in remaining:
        if arg in _FLAGS or re.fullmatch(r"--maxfail=[1-9]\d?", arg):
            continue
        if arg == "-p" and next(remaining, "") == "no:cacheprovider":
            continue
        if arg == "-k" and _SELECTOR.fullmatch(next(remaining, "")):
            continue
        if arg.startswith("-") or not _TARGET.fullmatch(arg):
            return None
        target = arg.partition("::")[0].rstrip("/")
        if target.endswith(".py") and not test_path(target):
            return None
        targets.append(target)
    return tuple(dict.fromkeys(targets))


def observed_pytest(command: str, root: str, code: int | None, output: str, *,
                    windows_cmd: bool = False) -> PytestInvocation | None:
    if (type(code) is not int or code < 0 or code in {125, 126, 127, 9009}
            or not command or len(command) > 1024 or findSecrets(command)):
        return None
    # Relative operands start at the already bound project root. No directory discovery.
    body = command.strip()
    if body.startswith("cd " + root + " && "):
        body = body[len("cd " + root + " && "):]
    match = _LINE.fullmatch(body)
    if not match or windows_cmd and any(ch in match["run"] for ch in "'%!^()"):
        return None
    try:
        argv = shlex.split(match["run"])
    except ValueError:
        return None
    launcher = pytest_launcher(tuple(argv))
    if not launcher:
        return None
    targets = _targets(argv[len(launcher):])
    if len(argv) > 32 or targets is None:
        return None
    summary = pytest_summary(output)
    if not summary:
        return None  # A masked launch error or an arbitrary shell message does not attest a pytest run.
    if match["filter"]:
        failed = summary_failed(summary)
        return PytestInvocation(tuple(argv), targets, None, PIPE_FAILURE if failed else PIPE_ATTEMPT)
    return PytestInvocation(tuple(argv), targets, code, f"[exit {code}]")
