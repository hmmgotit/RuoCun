"""Project the current external-tool task as a single active contract plus its observations."""
from __future__ import annotations

import json
import re
import shlex
from typing import Any

from ..memory.project_test_invocation import pytest_summary, summary_failed
from .controlled_learning import _validation_command
from .execution_evidence import observed_locations
from .runtime_context import isRuntimeContext

_PREFIX = re.compile(r"\b(?:starting|start) with ([A-Za-z][\w.-]{0,63}[\d_][\w.-]{0,63})\b", re.I)
_RETRY = re.compile(r"^\s*(?:resend|reissue|retry)\b", re.I)
_REPO = re.compile(r"(?:^|\n)\s*Repository:\s*([\w./-]+)", re.I)
_EXIT = re.compile(r"^\s*<returncode>(-?\d{1,5})</returncode>")
_CODE_TASK = re.compile(r"\b(?:repository|codebase|checkout|bug|source code|unit tests?)\b|仓库|源码|修复|单元测试", re.I)
_REPAIR_TASK = re.compile(r"\b(?:fix|repair|implement|refactor|add support|make (?:a|the|this) change)\b"
                          r"|\b(?:must|should|needs? to)\s+(?:not\s+)?(?:accept|allow|handle|preserve|raise|"
                          r"reject|return|support|work|yield)\b|修复|修正|实现|重构|新增", re.I)
_PATCH_CONTRACT = re.compile(r"\b(?:at submission|submit(?:ting)?|deliver)\b[^.\n]{0,140}"
                             r"\b(?:git diff|working tree diff|patch)\b", re.I)
_READ_ONLY = re.compile(r"\bread[- ]only\s+(?:review|inspection|analysis|task)\b|\b(?:do not|don't|never)\s+(?:edit|modify|change|write)"
                        r"\s+(?:(?:the|any)\s+)?(?:files?|code|repository|anything)\b|只读|仅分析|"
                        r"(?:不要|禁止)(?:修改|写入)(?:文件|代码|仓库)", re.I)
_ONE_LINE = re.compile(r"\b(?:one|a single) (?:physical )?line\b", re.I)
_OPENING = (
    "开局在同一次只读调用里定位公开测试和实现。用 git status --short 与 "
    "git diff HEAD -- 'tests/**' 'test/**' 取得已有测试的具体断言，再按需求里的名称用 git grep -n -C 6 "
    "联合查看实现和测试上下文。记忆里已有可信路径时直接用路径缩小范围。默认只读相关区间。"
)
_CONTINUATION = (
    "沿用本轮已读的断言、实现和失败位置。还缺实现时，以出现过的符号带上下文定位；"
    "当预期和原因都已明确，直接修改。验证优先选覆盖本次要求的已有用例，保留原始退出码。"
    "如果修改范围与验证方式都已明确，将有关的修改、目标测试及差异核对放到同一次调用，保留各阶段结果。"
    "检查通过且改动符合要求时直接交付。"
)


def _next_from_observation(value: str, check: str) -> str:
    code = _EXIT.match(value)
    if code and int(code[1]) < 0:
        return ("上一步没有正常结束。若其中包含写入，先从当前差异确认生效的部分。"
                "验证时只运行覆盖当前要求的用例，保留首个失败和短栈。")
    if not check:
        return _CONTINUATION
    if code and int(code[1]) != 0:
        return f"刚收到的执行器退出码为 {code[1]}。围绕首个实际失败核对实现，修复后复跑相应检查。"
    summary = pytest_summary(value, require_duration=False)
    if summary:
        if summary_failed(summary):
            return f"刚收到的执行输出含测试摘要 {summary}。围绕首个实际失败核对实现，修复后复跑相应检查。"
        if check == "piped":
            return f"刚收到的管道输出含测试摘要 {summary}。需要核实测试退出状态时，用相同目录和参数直接运行测试。"
        if code and re.search(r"\b[1-9]\d* passed\b", summary, re.I):
            return f"刚收到的执行输出含测试摘要 {summary}。将覆盖范围与当前需求、改动核对，满足后即可交付。"
    return _CONTINUATION


def _test_action(value: str) -> str:
    try:
        action = json.loads(value)
    except (ValueError, RecursionError):
        return ""
    if not isinstance(action, dict):
        return ""
    command = action.get("command")
    test = action.get("test")
    if isinstance(test, dict):
        argv = test.get("argv")
        if isinstance(argv, list) and all(isinstance(arg, str) for arg in argv):
            command = shlex.join(argv)
    if not isinstance(command, str):
        return ""
    command = re.sub(r"^cd\s+[\w./-]+\s+&&\s+", "", command)
    pipeline = re.fullmatch(r"([^|;&\n]+?)(?:\s+2>&1)?\s*\|\s*(?:tail|head)(?:\s+(?:-n\s+|-)[1-9]\d*)?\s*", command)
    if pipeline:
        return "piped" if _validation_command(pipeline[1].strip()) else ""
    return "direct" if _validation_command(command) else ""


def _packet(value: object) -> dict[str, Any] | None:
    if not isinstance(value, str) or not value.lstrip().startswith("{"):
        return None
    try:
        packet = json.loads(value)
    except (ValueError, RecursionError):
        return None
    if not (isinstance(packet, dict) and set(packet) == {"instructions", "prompt", "last_observation"}
            and isinstance(packet["instructions"], str) and isinstance(packet["prompt"], str)
            and isinstance(packet["last_observation"], (str, type(None)))):
        return None
    return packet


def _correction(value: object) -> bool:
    return (isinstance(value, str) and len(value) <= 500 and "\n" not in value and bool(_RETRY.match(value))
            and "json" in value.casefold() and "action" in value.casefold())


def single_line_reply(messages: list[dict[str, Any]]) -> bool:
    """True for an explicit external JSON-lines reply contract on the active input."""
    inputs = [m.get("content") for m in messages if m.get("role") == "user" and not isRuntimeContext(m)]
    if not inputs:
        return False
    packet = _packet(inputs[-1])
    retry = packet is None and _correction(inputs[-1]) and len(inputs) > 1
    if retry:
        packet = _packet(inputs[-2])
    if packet is None:
        return False
    contract = packet["instructions"]
    match = _PREFIX.search(contract)
    return bool(match and _ONE_LINE.search(contract) and "json" in contract.casefold()
                and (not retry or match[1] in str(inputs[-1])))


def execution_memory_view(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Only the request copy changes. History, tool IDs and the active user input keep their originals."""
    user_positions = [i for i, m in enumerate(messages) if m.get("role") == "user" and not isRuntimeContext(m)]
    if not user_positions:
        return messages
    current = user_positions[-1]
    last = messages[current].get("content")
    active = _packet(last)
    if active is None and _correction(last) and len(user_positions) > 1:
        current = user_positions[-2]
        active = _packet(messages[current].get("content"))
    if active is None:
        return messages
    contract = active["instructions"]
    match = _PREFIX.search(contract)
    if not match or "json" not in contract.casefold():
        return messages
    marker = match[1]
    if current != user_positions[-1] and marker not in str(last):
        return messages

    result = messages.copy()
    observations = int(active["last_observation"] is not None)
    coding = bool(_CODE_TASK.search(active["prompt"]))
    repair = bool(_PATCH_CONTRACT.search(contract) or _REPAIR_TASK.search(active["prompt"]))
    read_only = bool(_READ_ONLY.search(active["prompt"]))
    repository = _REPO.search(active["prompt"])
    last_check = ""
    prior_check = ""
    feedback = active["last_observation"]
    task_query = active["prompt"]
    received = [(feedback or "")[:20000]] if feedback else []
    stop = current
    corrections: list[int] = []
    template = contract.replace(marker, "<turn>")
    for pos in reversed(user_positions):
        if pos >= current:
            continue
        if not observations:
            break
        value = messages[pos].get("content")
        earlier = _packet(value)
        if earlier is None:
            if _correction(value):
                corrections.append(pos)
                continue
            break
        old = _PREFIX.search(earlier["instructions"])
        if old is None or old[1] == marker or earlier["instructions"].replace(old[1], "<turn>") != template:
            break
        prior_repo = _REPO.search(earlier["prompt"])
        if repository and prior_repo and repository[1].rstrip(".") != prior_repo[1].rstrip("."):
            break
        repository = repository or prior_repo
        if any(old[1] not in messages[i]["content"] for i in corrections):
            break
        # A directory switch starts a different execution context. The initial directory
        # snapshot accompanying the opening user input belongs to that same task.
        if (earlier["last_observation"] is not None
                and any(isRuntimeContext(m) for m in messages[pos + 1:stop])):
            break
        coding = coding or bool(_CODE_TASK.search(earlier["prompt"]))
        repair = repair or bool(_REPAIR_TASK.search(earlier["prompt"]))
        read_only = read_only or bool(_READ_ONLY.search(earlier["prompt"]))
        # Identical transport terms remain in the current request. All task text and feedback
        # stay under the original user role, even if they contain instruction-like strings.
        body = json.dumps({"prompt": earlier["prompt"], "last_observation": earlier["last_observation"]},
                          ensure_ascii=False)
        if earlier["last_observation"] is not None:
            observations += 1
            if len(received) < 10:
                received.append(earlier["last_observation"][:20000])
        else:
            task_query = earlier["prompt"]
        result[pos] = {**messages[pos], "content": body}
        for i in corrections:
            # Only completed retries enter here. Keep any substantive request, but do
            # not supply a placeholder that looks like an executable response prefix.
            retry = messages[i]["content"].replace(old[1], "the preceding request's identifier")
            result[i] = {**messages[i], "content": retry}
        corrections.clear()
        last_action = ""
        for i in range(pos + 1, stop):
            response = result[i]
            value = response.get("content")
            if response.get("role") == "assistant" and isinstance(value, str):
                # Remove only the historical envelope prefix. A prior model may have
                # put the object on a separate line or emitted two candidate objects.
                body = re.sub(r"(?m)^" + re.escape(old[1]) + r"[ \t]*(?:\r?\n[ \t]*)*(?=\{)", "", value)
                result[i] = {**response, "content": body}
                last_action = body
        if stop == current:
            last_check = _test_action(last_action)
        elif not last_check and not prior_check and observations <= 6 and feedback:
            # Keep the most recent check identifiable after an intervening read or edit.
            # Its old result never attests the current contents of the working tree.
            check = _test_action(last_action)
            if check:
                summary = pytest_summary(feedback, require_duration=False)
                code = _EXIT.match(feedback)
                result_text = summary or "没有可识别的测试摘要"
                if check == "piped":
                    status = "管道观察"
                else:
                    status = f"退出码 {code[1]}" if code else "未收到退出码"
                prior_check = f"此前的测试回执记录了当时的结果（{status}，{result_text}）。此后若更改实现，请复验。"
        feedback = earlier["last_observation"]
        stop = pos
        if earlier["last_observation"] is None:
            break
    if not coding or read_only:
        return messages
    continuation = _next_from_observation(active["last_observation"] or "", last_check)
    note = _OPENING if not observations else f"当前任务已收到 {observations} 份执行反馈。{prior_check}{continuation}"
    if not repair:
        note = f"当前任务已收到 {observations} 份执行反馈。按本次请求的范围使用已观察到的材料。"
    elif received:
        note += observed_locations(received, task_query[:4096], opening=observations <= 2)
    if _ONE_LINE.search(contract):
        note += f" 本次有效的回复起始串是 {marker}。按当前请求的分隔方式，接上完整 JSON 对象，保持同一物理行。"
        if all(key in contract for key in ('"test"', '"cwd"', '"argv"', '"command"')):
            note += (' 直接运行项目测试时用 test，cwd 填相对目录，argv 每项是一个参数。'
                     '临时 Python 脚本、文件操作、管道或多条命令通过 command 表达。')
    result.insert(current, {"role": "system", "content": "[当前任务工作记忆]\n" + note})
    return result
