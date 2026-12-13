"""把私有文件原子发布到 Windows 本地磁盘，并分别确认内容可见和目录持久化。

父目录和目标路径先通过所有者、DACL 与重解析点检查。候选内容完整写入同目录的唯一临时文件，刷新后用 os.replace 发布，再刷新父目录并读回目标 ACL。
替换前失败尽量收取临时文件。替换调用未回包时，记录是否发布未知。已替换而后续校验失败时保留候选并报告持久确认未完成。
"""

from __future__ import annotations

import ctypes as _C
import os
import re
import sys
import uuid
from collections.abc import Callable, Iterable
from contextlib import ExitStack
from ctypes import wintypes as W
from functools import cache
from pathlib import Path
from typing import Any, Literal

from ..file_contract import (
    AtomicFileError,
    DurabilityUnconfirmedError,
    PublishReceipt,
)

_SDDL_REVISION_1 = 1
_SE_FILE_OBJECT = 1
_OWNER_SECURITY_INFORMATION = 0x1
_DACL_SECURITY_INFORMATION = 0x4
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_FILE_SHARE_ALL = 0x1 | 0x2 | 0x4
_OPEN_EXISTING = 3


class PublishDurabilityError(DurabilityUnconfirmedError):
    """新文件已可见，持久确认仍未完成。调用方可从异常中读取发布回执。"""

    def __init__(self, receipt: PublishReceipt, message: str) -> None:
        super().__init__(message)
        self.receipt = receipt


class AtomicPublishPreReplaceError(AtomicFileError):
    """原子替换未返回。异常携带临时文件清理情况和替换结果是否未知。"""

    def __init__(
        self, retained_path: str | None, cleanup_error: BaseException | None,
        replacement_uncertain: bool, publish_receipt: PublishReceipt | None,
    ) -> None:
        message = "文件发布未确认；原错误保留在异常原因。"
        if retained_path is not None:
            message += " 临时材料清理失败，路径记录在 retained_path。"
        super().__init__(message)
        self.retained_path = retained_path
        self.cleanup_error = cleanup_error
        self.replacement_uncertain = replacement_uncertain
        self.publish_receipt = publish_receipt


class _SecurityAttributes(_C.Structure):
    _fields_ = [("length", W.DWORD), ("descriptor", _C.c_void_p), ("inherit", W.BOOL)]


def _bind(dll: Any, name: str, args: list[Any], result: Any = W.BOOL) -> Any:
    function = getattr(dll, name)
    function.argtypes, function.restype = args, result
    return function


def _kernel() -> Any:
    kernel = _C.WinDLL("kernel32", use_last_error=True)
    _bind(kernel, "CreateFileW", [W.LPCWSTR, W.DWORD, W.DWORD, _C.c_void_p, W.DWORD, W.DWORD, W.HANDLE], W.HANDLE)
    _bind(kernel, "CloseHandle", [W.HANDLE])
    _bind(kernel, "GetFileInformationByHandleEx", [W.HANDLE, _C.c_int, _C.c_void_p, W.DWORD])
    return kernel


# 仅复用静态函数签名。事务写入等需另设签名的调用方继续用独立 _kernel()。
@cache
def _file_kernel() -> Any:
    kernel = _kernel()
    _bind(kernel, "LocalFree", [_C.c_void_p], _C.c_void_p)
    _bind(kernel, "GetDriveTypeW", [_C.c_wchar_p], _C.c_uint)
    _bind(kernel, "FlushFileBuffers", [W.HANDLE])
    return kernel


@cache
def _advapi32() -> Any:
    adv = _C.WinDLL("Advapi32.dll", use_last_error=True)
    pointer = _C.POINTER(_C.c_void_p)
    _bind(adv, "GetTokenInformation", [W.HANDLE, W.DWORD, _C.c_void_p, W.DWORD, _C.POINTER(W.DWORD)])
    _bind(adv, "ConvertSidToStringSidW", [_C.c_void_p, _C.POINTER(W.LPWSTR)])
    for name, target in (("GetNamedSecurityInfoW", W.LPCWSTR), ("GetSecurityInfo", W.HANDLE)):
        _bind(adv, name, [target, _C.c_int, _C.c_uint, pointer, _C.c_void_p, pointer, _C.c_void_p, pointer], W.DWORD)
    _bind(adv, "ConvertSecurityDescriptorToStringSecurityDescriptorW", [
        _C.c_void_p, _C.c_uint, _C.c_uint, _C.POINTER(W.LPWSTR), _C.POINTER(_C.c_ulong),
    ])
    _bind(adv, "ConvertStringSecurityDescriptorToSecurityDescriptorW", [
        W.LPCWSTR, W.DWORD, pointer, _C.POINTER(W.DWORD),
    ])
    return adv


def _local_free(handle: Any) -> None:
    _file_kernel().LocalFree(_C.cast(handle, _C.c_void_p))


def _sid_text(sid: Any, message: str) -> str:
    text = W.LPWSTR()
    if not _advapi32().ConvertSidToStringSidW(sid, _C.byref(text)):
        raise AtomicFileError(message)
    try:
        if not (value := text.value):
            raise AtomicFileError(message)
        return value
    finally:
        _local_free(text)


def _current_user_sid() -> str:
    # GetCurrentProcessToken() 为 -4。按当前进程逐次查询，缓冲大于 x64 TOKEN_USER_MAX_SIZE。
    data = _C.create_string_buffer(128)
    size = W.DWORD()
    if not _advapi32().GetTokenInformation(-4, 1, data, _C.sizeof(data), _C.byref(size)):
        raise AtomicFileError("无法读取当前用户 SID。")
    sid = _C.c_void_p.from_buffer(data).value
    start = _C.addressof(data)
    if not sid or size.value > len(data) or not start + 2 * _C.sizeof(W.HANDLE) <= sid <= start + size.value - 8:
        raise AtomicFileError("当前用户 SID 边界无效。")
    # SID 固定头 8 字节，后接 SubAuthorityCount 个 DWORD。
    count = data.raw[sid - start + 1]
    if count > 15 or sid + 8 + 4 * count > start + size.value:
        raise AtomicFileError("当前用户 SID 不完整。")
    return _sid_text(sid, "无法转换当前用户 SID。")


def _absolute_name(path: Path) -> str:
    name = str(path)
    if name.startswith("\\\\?\\"):
        if not re.match(r"^\\\\\?\\[A-Za-z]:\\", name):
            raise AtomicFileError("不能在网络或不确定的路径启用私密持久化。")
        name = name[4:]
    absolute = os.path.abspath(name)
    if not re.match(r"[A-Za-z]:", absolute):
        raise AtomicFileError("不能在网络或不确定的路径启用私密持久化。")
    # Windows 规范化尾随点和空格后可能留下目录分隔符，沿用 Path 的目录语义。
    return str(Path(absolute)) if absolute.endswith("\\") or "\0" in absolute else absolute


def _native_name(path: Path) -> str:
    """将超过 MAX_PATH 的本地路径改成 Windows 扩展路径格式。

    这里只转换名称。实际 I/O 仍须检查固定卷、重解析点和私有 ACL。
    """
    name = _absolute_name(path)
    return "\\\\?\\" + name if len(name.encode("utf-16-le")) // 2 >= 248 else name


def local_path(path: Path) -> Path:
    return Path(_native_name(path))


def _assert_safe_path(path: Path) -> None:
    """拒绝网络卷，以及已有路径组件中的重解析点。"""
    absolute = Path(_absolute_name(path))
    kernel = _file_kernel()
    if kernel.GetDriveTypeW(absolute.anchor) != 3:  # DRIVE_FIXED 表示本地固定卷。
        raise AtomicFileError("不能在非固定本地卷启用私密持久化。")
    for part in (absolute, *absolute.parents):
        try:
            info = os.lstat(_native_name(part))
        except FileNotFoundError:
            continue
        if getattr(info, "st_file_attributes", 0) & 0x400:
            raise AtomicFileError("路径包含重解析点，拒绝私密持久化。")


def _read_acl_sddl(path: Path | int, *, expected_owner: str | None = None) -> str:
    """需要核验所有者时，从同一个安全描述符提取所有者和 DACL。"""
    adv = _advapi32()
    security, owner, acl = _C.c_void_p(), _C.c_void_p(), _C.c_void_p()
    flags = _DACL_SECURITY_INFORMATION
    if expected_owner is not None:
        flags |= _OWNER_SECURITY_INFORMATION
    read = adv.GetSecurityInfo if isinstance(path, int) else adv.GetNamedSecurityInfoW
    status = read(
        path if isinstance(path, int) else _native_name(path), _SE_FILE_OBJECT, flags,
        _C.byref(owner) if expected_owner is not None else None, None, _C.byref(acl), None, _C.byref(security),
    )
    try:
        if status or not acl.value or not security.value:
            raise AtomicFileError(f"私有 DACL 读回失败（Win32 {status}）。")
        if expected_owner is not None:
            if not owner.value:
                raise AtomicFileError(f"读取对象所有者失败（Win32 {status}）。")
            if _sid_text(owner, "转换对象所有者 SID 失败。") != expected_owner:
                raise AtomicFileError("对象所有者不是当前用户，拒绝私密持久化。")
        text = W.LPWSTR()
        if not adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            security, _SDDL_REVISION_1, _DACL_SECURITY_INFORMATION, _C.byref(text), None,
        ):
            raise AtomicFileError("私有 DACL 转换失败。")
        try:
            return str(text.value or "")
        finally:
            _local_free(text)
    finally:
        if security.value:
            _local_free(security)


def _assert_private_acl(path: Path, *, directory: bool) -> str:
    """核对是否仅授权当前用户，并确认 DACL 受保护以及目录继承符合预期。"""
    _assert_safe_path(path)
    sid = _current_user_sid()
    return _check_dacl(_read_acl_sddl(path, expected_owner=sid), sid, directory)


def _check_dacl(sddl: str, sid: str, directory: bool) -> str:
    aces = re.findall(r"\(([^()]*)\)", sddl)
    if len(aces) != 1:
        raise AtomicFileError("私有 DACL 存在额外或缺失的访问主体。")
    fields = aces[0].split(";")
    if len(fields) != 6 or fields[0] != "A" or fields[2] != "FA" or fields[5] != sid:
        raise AtomicFileError("私有 DACL 与当前用户完整权限不一致。")
    flags = fields[1]
    if directory:
        if not sddl.startswith("D:P") or "OI" not in flags or "CI" not in flags:
            raise AtomicFileError("私有目录缺少受保护或可继承 DACL。")
    elif flags not in ("", "ID"):
        raise AtomicFileError("私有文件继承标志无效。")
    return sddl


def _open_private_dir(path: Path, *, initial: bool = False) -> tuple[int, str]:
    """同一次打开拒绝重解析点，只在新建时指定权限，并从同一对象读回权限。"""
    from .mxc_bridge import NativeOpenError, open_plain_handle

    name = _absolute_name(path)
    kernel = _file_kernel()
    if kernel.GetDriveTypeW(name[:3]) != 3:
        raise AtomicFileError("私有目录必须位于固定本地卷。")
    sid = _current_user_sid()
    adv = _advapi32()
    descriptor = _C.c_void_p()
    sddl = f"D:P(A;OICI;FA;;;{sid})"
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, _SDDL_REVISION_1, _C.byref(descriptor), None
    ):
        raise AtomicFileError("无法构造私有目录安全描述符。")
    try:
        # FILE_OPEN_IF + FILE_DIRECTORY_FILE。共享读写，允许其他项目同时创建文件，禁止共享删除。
        handle = open_plain_handle(name, access=0x120082 if initial else 0x120080,
                                   sharing=3, disposition=3, options=0x21, security=descriptor)
    except (ValueError, OSError) as error:
        if initial and isinstance(error, NativeOpenError) and error.status == 0xc000003a:
            raise FileNotFoundError("私有目录的父目录不存在。") from error
        raise AtomicFileError("无法打开或创建私有目录。") from error
    finally:
        _local_free(descriptor)
    _check_directory_handle(handle)
    try:
        return handle, _check_dacl(_read_acl_sddl(handle, expected_owner=sid), sid, True)
    except BaseException:
        kernel.CloseHandle(handle)
        raise


def _open_plain_file(path: Path, *, create_guard: bool) -> Any:
    """用 Windows 原生打开接口解析绝对 NT 路径，在同一次操作中拒绝重解析。

    系统结构按 ABI 对齐，RootDirectory 设为空。这个入口只打开路径，不写入调用方内容。
    """
    from .mxc_bridge import open_plain_handle

    _assert_safe_path(path)
    access = 0x100000 | 0x80 | 1 | (0x10000 if create_guard else 0)
    options = 0x20 | 0x40 | 0x200000 | (0x1000 if create_guard else 0)
    try:
        return open_plain_handle(_absolute_name(path), access=access,
                                 sharing=1 if create_guard else 3, disposition=2 if create_guard else 1,
                                 options=options)
    except (OSError, ValueError) as error:
        raise AtomicFileError("私密文件原子打开被拒绝。") from error


def _open_directory_pin(
    path: Path, *, readonly: bool = False, require_add_file: bool = False,
) -> Any:
    """打开并固定最后一个目录组件，遇到重解析点时拒绝继续。"""
    kernel = _file_kernel()
    access = 0x80
    if require_add_file:
        access |= 0x2  # FILE_ADD_FILE，由宿主当前访问令牌核验创建子文件的权利。
    sharing = 1 if readonly else 1 | 2  # 不开放 FILE_SHARE_DELETE，使已固定的目录无法在操作期间被其他进程删除。
    handle = kernel.CreateFileW(
        _native_name(path), access, sharing, None, _OPEN_EXISTING,
        _FILE_FLAG_BACKUP_SEMANTICS | 0x00200000, None,
    )
    if handle in (None, 0, _C.c_void_p(-1).value):
        raise AtomicFileError(f"无法固定私密目录边界（Win32 {_C.get_last_error()}）。")
    return _check_directory_handle(handle)


def _check_directory_handle(handle: int) -> int:
    kernel = _file_kernel()
    attributes = (_C.c_ulong * 2)()
    if not kernel.GetFileInformationByHandleEx(handle, 9, attributes, _C.sizeof(attributes)):
        error = _C.get_last_error()
        kernel.CloseHandle(handle)
        raise AtomicFileError(f"无法核验目录句柄（Win32 {error}）。")
    if not attributes[0] & 0x10 or attributes[0] & 0x400:
        kernel.CloseHandle(handle)
        raise AtomicFileError("目录句柄不是普通目录，拒绝重解析点。")
    return handle


class PrivateDirectory:
    """在整个 I/O 生命周期中保持已核验的目录链稳定。

    祖先目录的句柄禁止共享删除。可写模式持有不可移除的空文件，让目标目录保持非空，避免被改成联接点；创建该文件时由 OBJ_DONT_REPARSE 覆盖此前的空目录窗口。
    只读模式持有调用方要求存在的文件。
    """

    def __init__(
        self, path: Path, *, readonly: bool = False, anchor_file: str | None = None,
    ) -> None:
        self.path = local_path(path)
        self.acl = ""
        self._handles: list[Any] = []
        self._guard: Any = None
        self._readonly = readonly
        self._anchor_file = anchor_file

    def __enter__(self) -> "PrivateDirectory":
        _assert_safe_path(self.path)
        try:
            for ancestor in reversed(self.path.parents):
                self._handles.append(_open_directory_pin(ancestor))
            if self._readonly:
                self._handles.append(_open_directory_pin(self.path, readonly=True))
                if (
                    self._anchor_file is None
                    or not re.fullmatch(r"[\w.-]+", self._anchor_file)
                    or self._anchor_file in (".", "..")
                ):
                    raise AtomicFileError("只读目录必须指定一个已存在的普通文件锚。")
                anchor = self.path / self._anchor_file
                self._handles.append(_open_plain_file(anchor, create_guard=False))
                self.acl = _assert_private_acl(self.path, directory=True)
                verify_private_file(anchor)
                return self
            handle, self.acl = _open_private_dir(self.path)
            self._handles.append(handle)
            guard = self.path / f".ruocun-guard-{uuid.uuid4().hex}.tmp"
            self._guard = _open_plain_file(guard, create_guard=True)
            _assert_safe_path(self.path)
            return self
        except BaseException as error:
            try:
                self.close()
            except AtomicFileError as close_error:
                error.directory_close_error = close_error  # type: ignore[attr-defined]
            raise

    def close(self) -> None:
        kernel = _file_kernel()
        errors: list[int] = []
        if self._guard is not None:
            if not kernel.CloseHandle(self._guard):
                errors.append(_C.get_last_error())
            else:
                self._guard = None
        retained: list[Any] = []
        for handle in reversed(self._handles):
            if not kernel.CloseHandle(handle):
                errors.append(_C.get_last_error())
                retained.append(handle)
        self._handles = list(reversed(retained))
        if errors:
            raise AtomicFileError(f"目录边界句柄关闭未确认（Win32 {errors}）。")

    def __exit__(self, _kind: object, error: BaseException | None, _trace: object) -> None:
        try:
            self.close()
        except AtomicFileError as close_error:
            if error is None:
                raise
            error.directory_close_error = close_error  # type: ignore[attr-defined]


def write_first_private_file(path: Path, payload: bytes) -> None:
    """用同一目录句柄核验权限并排他新建文件。拒绝覆盖抢先出现的文件。"""
    from .mxc_bridge import create_stdout_file

    parent = path.parent
    # 对 Win32 可能拒绝或规范化的名字，仍由与下次读取相同的接口决定能否创建。
    if len(os.path.abspath(path).encode("utf-16-le")) >= 520 or path.name.endswith((".", " ")):
        _assert_safe_path(parent.parent)
        parent.parent.mkdir(parents=True, exist_ok=True)
        ensure_private_dir(parent)
        with path.open("xb") as output:
            output.write(payload)
        return
    try:
        handle, _ = _open_private_dir(parent, initial=True)
    except FileNotFoundError:
        _assert_safe_path(parent.parent)
        parent.parent.mkdir(parents=True, exist_ok=True)
        handle, _ = _open_private_dir(parent, initial=True)
    # 先固定新文件，再确认目录关闭。任一步失败都不能留下可生效的授权。
    with ExitStack() as resources:
        try:
            stream = resources.enter_context(create_stdout_file(path.name, root=handle))
        finally:
            if not _file_kernel().CloseHandle(handle):
                raise AtomicFileError("目录边界句柄关闭未确认。")
        if stream.write(payload) != len(payload):
            raise OSError("首次私有文件写入不完整。")


def ensure_private_dir(path: Path) -> str:
    """创建或验证私有目录，保持已有目录的 ACL。"""
    with PrivateDirectory(path) as directory:
        return directory.acl


def verify_private_file(path: Path) -> str:
    """验证目标是普通私有文件，拒绝重解析点和硬链接别名。"""
    path = local_path(path)
    _assert_safe_path(path)
    info = path.lstat()
    if not path.is_file() or info.st_nlink != 1:
        raise AtomicFileError("私密文件不是单一链接的普通文件。")
    return _assert_private_acl(path, directory=False)


def sync_directory(path: Path) -> str:
    """用可读写的 Win32 目录句柄调用 FlushFileBuffers。

    本机仅用 GENERIC_READ 刷新目录时发生错误 5，加入 GENERIC_WRITE 后可用。刷新失败由上层转换为持久确认未完成。
    """
    if sys.platform != "win32":
        raise AtomicFileError("目录同步仅在 Windows 已验证。")

    kernel = _file_kernel()
    handle = kernel.CreateFileW(
        _native_name(path), _GENERIC_READ | _GENERIC_WRITE, _FILE_SHARE_ALL, None,
        _OPEN_EXISTING, _FILE_FLAG_BACKUP_SEMANTICS, None,
    )
    invalid = _C.c_void_p(-1).value
    if handle is None or handle in (0, invalid):
        raise AtomicFileError(
            f"无法以目录 RW 句柄打开父目录（Win32 {_C.get_last_error()}）。"
        )
    try:
        if not kernel.FlushFileBuffers(handle):
            raise AtomicFileError(
                f"目录 FlushFileBuffers 失败（Win32 {_C.get_last_error()}）。"
            )
    finally:
        kernel.CloseHandle(handle)
    return "win32:CreateFileW(GENERIC_READ|GENERIC_WRITE,FILE_FLAG_BACKUP_SEMANTICS)+FlushFileBuffers"


def atomic_publish(
    file: Path,
    data: bytes | Iterable[bytes],
    *,
    require_durability: bool = True,
    sync_directory_fn: Callable[[Path], str] | None = None,
) -> PublishReceipt:
    """在受保护的父目录内原子发布新内容，返回替换和目录同步的回执。

    先核验临时文件 ACL，再写入完整内容并刷新文件，然后原子替换。替换调用未返回时保留结果未知的证据。
    如果替换已生效而同步失败，回执描述可见但未获持久确认。严格调用方通过 require_durability 要求抛出带回执的异常。
    """
    with PrivateDirectory(file.parent) as directory:
        return _atomic_publish_pinned(
            file.absolute(), data, directory.acl,
            require_durability=require_durability,
            sync_directory_fn=sync_directory_fn,
        )


def _atomic_publish_pinned(
    file: Path, data: bytes | Iterable[bytes], acl: str, *, require_durability: bool,
    sync_directory_fn: Callable[[Path], str] | None,
) -> PublishReceipt:
    parent = file.parent
    _assert_safe_path(file)
    tmp = parent / f".{file.name}.{uuid.uuid4().hex}.tmp"
    fd = -1
    created = False
    replacement_attempted = False
    written = 0

    def publish_receipt(replaced: bool | None, durability: Literal["confirmed", "unconfirmed"],
                        directory_sync: str, note: str) -> PublishReceipt:
        return PublishReceipt(str(file), str(tmp), replaced, durability, written, directory_sync, note)

    try:
        fd = os.open(local_path(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        created = True
        # 写入任何敏感字节前先读回临时文件继承的私有 ACL。
        _assert_private_acl(tmp, directory=False)
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            for chunk in (data,) if isinstance(data, bytes) else data:
                stream.write(chunk)
                written += len(chunk)
            stream.flush()
            os.fsync(stream.fileno())
        replacement_attempted = True
        os.replace(local_path(tmp), local_path(file))
    except BaseException as exc:
        cleanup_error: BaseException | None = None
        if fd != -1:
            try:
                os.close(fd)
            except BaseException as close_exc:
                cleanup_error = close_exc
        retained_path: str | None = None
        if created:
            try:
                local_path(tmp).unlink()
            except FileNotFoundError:
                pass
            except BaseException as cleanup_exc:
                retained_path = str(tmp)
                cleanup_error = cleanup_exc
        receipt = None
        if replacement_attempted:
            receipt = publish_receipt(None, "unconfirmed", "not confirmed",
                                      "替换调用未返回，发布结果未知；不得假设旧值仍在。")
        if not isinstance(exc, Exception):
            exc.retained_path = retained_path  # type: ignore[attr-defined]
            exc.cleanup_error = cleanup_error  # type: ignore[attr-defined]
            exc.replacement_uncertain = replacement_attempted  # type: ignore[attr-defined]
            exc.publish_receipt = receipt  # type: ignore[attr-defined]
            raise
        raise AtomicPublishPreReplaceError(
            retained_path, cleanup_error, replacement_attempted, receipt
        ) from exc

    # 替换已经成功返回，后续失败只影响持久确认，文件发布已可见。
    sync_fn = sync_directory_fn or sync_directory
    try:
        sync_note = sync_fn(parent)
        file_acl = _assert_private_acl(file, directory=False)
    except BaseException as exc:
        receipt = publish_receipt(True, "unconfirmed", "failed",
                                  "发布已可见、持久确认未完成；不伪报未执行、不盲删候选。")
        if not isinstance(exc, Exception):
            # 继续抛出原始取消或退出异常，
            # 同时附上已经可见的发布回执供上层核对。
            exc.publish_receipt = receipt  # type: ignore[attr-defined]
            raise
        if require_durability:
            raise PublishDurabilityError(
                receipt, "发布已可见、持久确认未完成（同步/ACL 失败）。"
            ) from exc
        return receipt

    return publish_receipt(True, "confirmed", f"{sync_note}; parent_acl={acl}; file_acl={file_acl}",
                           "原子替换与目录持久确认完成；不承诺断电不丢。")


__all__ = [
    "PublishDurabilityError",
    "AtomicPublishPreReplaceError",
    "ensure_private_dir",
    "sync_directory",
    "atomic_publish",
    "PrivateDirectory",
    "verify_private_file",
    "local_path",
]
