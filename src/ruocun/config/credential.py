"""解析原生账户的凭据，选择系统凭据库或配置文件保存密钥。

系统凭据库确认写入后，配置只记录引用及来源。写入结果不明时交给调用方核实，避免在可能已存入系统的情况下再保存一份明文。
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Mapping, Protocol

from .compat import use_keychain_enabled
from .profiles import ProfilesConfig, ResolvedCredential, _resolve_profile
from .profiles_store import addProfile

if TYPE_CHECKING:
    from ..platform.windows.credentials import CredentialBackend

KEYREF_PREFIX = "keychain:"
NEW_KEYCHAIN_SERVICE = "ruocun-api-key"

LookupStatus = Literal["found", "not-found", "refused", "timeout-unconfirmed", "error-unconfirmed"]
StoredKind = Literal["system", "file"]


@dataclass(frozen=True)
class SecretLookup:
    status: LookupStatus
    secret: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class SecretStoreResult:
    stored: Literal["system", "file", "unknown"]
    status: Literal["stored", "refused", "timeout-unconfirmed", "error-unconfirmed"] = "stored"


class CredentialWriteUnconfirmed(RuntimeError):
    """系统凭据写入结果未确认，调用方须先核实原操作。"""


class KeychainPort(Protocol):
    def get(self, service: str, account: str) -> SecretLookup: ...

    def set(self, service: str, account: str, secret: str) -> SecretStoreResult: ...

    def delete(self, service: str, account: str) -> None: ...


@dataclass
class MemoryKeychain:
    """供合成运行使用的内存凭据库。"""

    secrets: dict[tuple[str, str], str] = field(default_factory=dict, repr=False)
    calls: list[tuple[str, str, str]] = field(default_factory=list)
    last_lookup: SecretLookup | None = None
    refuse: bool = False
    timeout_unconfirmed: bool = False

    def get(self, service: str, account: str) -> SecretLookup:
        self.calls.append(("get", service, account))
        lookup = self._lookup(service, account)
        self.last_lookup = lookup
        return lookup

    def _lookup(self, service: str, account: str) -> SecretLookup:
        if self.timeout_unconfirmed:
            return SecretLookup("timeout-unconfirmed")
        if self.refuse:
            return SecretLookup("refused")
        value = self.secrets.get((service, account))
        return SecretLookup("found", value) if value is not None else SecretLookup("not-found")

    def set(self, service: str, account: str, secret: str) -> SecretStoreResult:
        self.calls.append(("set", service, account))
        if self.timeout_unconfirmed:
            return SecretStoreResult("unknown", "timeout-unconfirmed")
        if self.refuse:
            return SecretStoreResult("file", "refused")
        self.secrets[(service, account)] = secret
        return SecretStoreResult("system", "stored")

    def delete(self, service: str, account: str) -> None:
        self.calls.append(("delete", service, account))
        self.secrets.pop((service, account), None)


@dataclass
class UnavailableKeychain:
    """用确定的失败结果表示系统凭据后端不可用。"""

    def get(self, service: str, account: str) -> SecretLookup:
        return SecretLookup("not-found")

    def set(self, service: str, account: str, secret: str) -> SecretStoreResult:
        return SecretStoreResult("file", "refused")

    def delete(self, service: str, account: str) -> None:
        return None


_FAILURE_TEXT: dict[str, str] = {
    "not-found": "系统凭据未找到（not-found），请重新配置账户",
    "refused": "系统凭据访问被拒绝（refused），请检查权限后重新配置",
    "timeout-unconfirmed": "系统凭据查询超时、结果未确认（timeout-unconfirmed），请重新配置或稍后重试",
    "error-unconfirmed": "系统凭据查询出错、结果未确认（error-unconfirmed），请重新配置或稍后重试",
}


def describeFailure(lookup: SecretLookup) -> str:
    """整理安全的凭据失败说明。"""
    return _FAILURE_TEXT.get(lookup.status, "")


def account_for(profile_name: str) -> str:
    return f"ruocun/{profile_name}"


def key_ref_for(profile_name: str) -> str:
    return f"{KEYREF_PREFIX}{account_for(profile_name)}"


def _native_account(cfg: ProfilesConfig, name: str, key_ref: object) -> str | None:
    if not name or key_ref != key_ref_for(name):
        return None
    ruocun_meta = cfg.get("_ruocun")
    origins: Any = (
        ruocun_meta.get("credentialOrigins", {}) if isinstance(ruocun_meta, dict) else {}
    )
    record = origins.get(name) if isinstance(origins, dict) else None
    if (isinstance(record, dict) and record.get("keyRef") == key_ref
            and record.get("service") != NEW_KEYCHAIN_SERVICE):
        return None
    return account_for(name)


def resolveCredential(
    cfg: ProfilesConfig,
    kc: KeychainPort,
) -> ResolvedCredential | None:
    def lookup(name: str, reference: object) -> str | None:
        account = _native_account(cfg, name, reference)
        if account is None:
            return None
        result = kc.get(NEW_KEYCHAIN_SERVICE, account)
        return result.secret if result.status == "found" else None

    return _resolve_profile(cfg, lookup)


def persistKey(
    cfg: ProfilesConfig,
    name: str,
    meta: Mapping[str, Any],
    key: str,
    kc: KeychainPort,
    *,
    prefer_keychain: bool,
) -> tuple[ProfilesConfig, StoredKind]:
    """按系统凭据写入结果构造账户配置。"""
    if prefer_keychain:
        account = account_for(name)
        key_ref = key_ref_for(name)
        # 先验证名称可新增，再写入系统凭据，以免覆盖同名账户的密钥。
        new_cfg = addProfile(cfg, name, {**meta, "keyRef": key_ref})
        result = kc.set(NEW_KEYCHAIN_SERVICE, account, key)
        # 系统写入可能已经成功。只有明确知道未写入时才允许落到文件中。
        if result.status in ("timeout-unconfirmed", "error-unconfirmed"):
            raise CredentialWriteUnconfirmed(
                f"系统凭据写入结果未知（{result.status}），请确认后再操作")
        if result.status == "stored" and result.stored == "system":
            previous = new_cfg.get("_ruocun")
            metadata = dict(previous) if isinstance(previous, dict) else {}
            old_origins = metadata.get("credentialOrigins")
            origins = dict(old_origins) if isinstance(old_origins, dict) else {}
            origins[name] = {"keyRef": key_ref, "service": NEW_KEYCHAIN_SERVICE}
            metadata["credentialOrigins"] = origins
            new_cfg["_ruocun"] = metadata
            return new_cfg, "system"
    return addProfile(cfg, name, {**meta, "key": key}), "file"


def createKeychain(
    environ: Mapping[str, str], *, backend: CredentialBackend | None = None,
    timeout_seconds: float = 8.0,
) -> KeychainPort:
    if sys.platform != "win32" or not use_keychain_enabled(environ):
        return UnavailableKeychain()
    from ..platform.windows.credentials import (
        Win32CredentialBackend,
        WindowsCredentialStore,
    )

    try:
        selected = backend if backend is not None else Win32CredentialBackend()
    except OSError:
        return UnavailableKeychain()
    return WindowsCredentialStore(selected, timeout_seconds=timeout_seconds)
