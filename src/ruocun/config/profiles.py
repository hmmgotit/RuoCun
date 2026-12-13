"""定义账户配置格式，并查询账户所属提供商的模型能力。

模型目录提供上下文窗口、图像能力和输出上限。账户配置保存本地选择并兼容读取旧结构，系统凭据引用交由 credential 解析。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal, TypedDict, cast

Provider = Literal["deepseek", "anthropic", "openai", "volcengine", "qianfan", "zhipu"]


class ModelInfo(TypedDict, total=False):
    id: str
    contextWindow: int
    vision: bool
    maxOutputTokens: int


# 账户由提供商、端点、模型和凭据组成，也允许保存扩展字段。
Profile = dict[str, Any]
ProfilesConfig = dict[str, Any]


class ResolvedCredential(TypedDict):
    key: str
    provider: Provider
    baseUrl: str
    model: str
    source: str


DEFAULTS: dict[Provider, dict[str, str]] = {
    "deepseek": {"baseUrl": "https://api.deepseek.com", "model": "deepseek-v4-pro"},
    "volcengine": {
        "baseUrl": "https://ark.cn-beijing.volces.com/api/coding/v3",
        "model": "deepseek-v4-pro",
    },
    "qianfan": {
        "baseUrl": "https://qianfan.baidubce.com/v2/tokenplan/personal",
        "model": "deepseek-v4-pro",
    },
    "zhipu": {
        "baseUrl": "https://open.bigmodel.cn/api/coding/paas/v4",
        "model": "glm-5.3",
    },
    "anthropic": {"baseUrl": "https://api.anthropic.com", "model": "claude-opus-5-5"},
    "openai": {"baseUrl": "https://api.openai.com/v1", "model": "gpt-6-astra"},
}

DEFAULT_CONTEXT_WINDOW = 1_000_000


def _models(*names: str, window: int = DEFAULT_CONTEXT_WINDOW,
            vision: bool = False, output: int | None = None) -> list[ModelInfo]:
    """相邻同规格的模型共用声明。返回独立记录，未声明的能力保持缺省。"""
    specs: ModelInfo = {"contextWindow": window}
    if vision:
        specs["vision"] = True
    if output is not None:
        specs["maxOutputTokens"] = output
    return [{"id": name, **specs} for name in names]


MODELS_BY_PROVIDER: dict[Provider, list[ModelInfo]] = {
    "deepseek": [
        *_models("deepseek-v4-pro"),
        *_models("deepseek-flash", vision=True),
    ],
    "volcengine": [
        *_models("deepseek-v4-pro", "deepseek-v4-flash"),
        *_models("deepseek-v4.1-flash", "deepseek-v4.1-flash-economy", vision=True),
        *_models("doubao-seed-2.1-pro", "doubao-seed-2.1-lite", window=1_024_000, vision=True),
        *_models("doubao-seed-2.0-mini", window=256_000, vision=True),
        *_models("doubao-seed-evolving", window=1_024_000, vision=True),
        *_models("glm-5.3"),
        *_models("glm-5.3-flash", "kimi-k2.8-preview", "kimi-k3", vision=True),
        *_models("ark-code-latest", window=256_000, vision=True, output=32_000),
    ],
    "qianfan": [
        *_models("deepseek-v4-pro"),
        *_models("deepseek-v4.1-flash-1017", "deepseek-v4.1-flash", vision=True),
        *_models("deepseek-v4-pro-0813", "deepseek-v4-flash-0731", "glm-5.3"),
        *_models("glm-5.3-flash", vision=True),
        *_models("glm-5.2"),
        *_models("glm-5.1", window=198_000),
        *_models("kimi-k2.6", window=256_000, vision=True),
        *_models("ernie-5.1", window=128_000, output=65_536),
    ],
    "zhipu": [
        *_models("glm-5.3"),
        *_models("glm-5.3-flash", vision=True),
    ],
    "anthropic": _models("claude-opus-5-5", "claude-fable-5-1", "claude-sonnet-5-5",
                         "claude-haiku-5-5", vision=True),
    "openai": [
        *_models("gpt-6-astra", "gpt-6.1-sol", "gpt-6-luna", window=1_050_000, vision=True, output=128_000),
        *_models("gpt-5", window=400_000, vision=True, output=128_000),
    ],
}

# 自定义网关借用已知模型的上下文窗口估算，模型选项仍由网关提供。
LEGACY_MODELS: list[ModelInfo] = [
    *_models("glm-5.2", window=200_000),
    *_models("glm-5.1"),
    *_models("kimi-k2.7-code", window=256_000, vision=True, output=32_000),
    *_models("minimax-m3", vision=True),
]

_catalog = [info for group in (*MODELS_BY_PROVIDER.values(), LEGACY_MODELS) for info in group]
MODEL_INDEX: dict[str, ModelInfo] = {info["id"].lower(): info for info in _catalog}
VISION_MODEL_IDS: list[str] = list(dict.fromkeys(info["id"] for info in _catalog if info.get("vision") is True))
VISION_MODELS: frozenset[str] = frozenset(VISION_MODEL_IDS)


def supportsVision(model: str) -> bool:
    """仅对模型目录明确标注支持图像的模型返回真。"""
    info = MODEL_INDEX.get(model.lower())
    return info is not None and info.get("vision") is True


def modelInfoFor(
    model: str, provider: Provider | None = None, baseUrl: str | None = None,
) -> ModelInfo | None:
    normalized = baseUrl.rstrip("/") if baseUrl else baseUrl
    if provider is None and baseUrl:
        for key, default in DEFAULTS.items():
            if default["baseUrl"] == normalized:
                provider = key
                break
    if provider is None or baseUrl is not None and normalized != DEFAULTS[provider]["baseUrl"]:
        return MODEL_INDEX.get(model.lower())
    models = MODELS_BY_PROVIDER[provider]
    name = model.lower()
    for info in models:
        if info["id"].lower() == name:
            return info
    return MODEL_INDEX.get(name)


def contextWindowFor(
    model: str, provider: Provider | None = None, baseUrl: str | None = None,
) -> int:
    info = modelInfoFor(model, provider, baseUrl)
    return info["contextWindow"] if info is not None else DEFAULT_CONTEXT_WINDOW


def outputLimitFor(model: str, requested: int, baseUrl: str | None = None) -> int:
    """读取已知模型的输出上限，供请求预算使用。"""
    info = modelInfoFor(model, None, baseUrl)
    cap = info.get("maxOutputTokens") if info is not None else None
    return min(requested, cap) if cap is not None else requested


def migrateConfig(raw: object) -> ProfilesConfig:
    """将旧账户结构整理为 v2，现有 v2 数据按原结构读取。"""
    legacy = raw if isinstance(raw, dict) else {}
    if legacy.get("version") == 2:
        return dict(legacy)
    profiles = {}
    api_key = legacy.get("apiKey")
    if isinstance(api_key, str) and api_key:
        defaults = DEFAULTS["deepseek"]
        base_url, model = legacy.get("baseUrl"), legacy.get("model")
        profiles["default"] = {
            "provider": "deepseek",
            "baseUrl": base_url if isinstance(base_url, str) else defaults["baseUrl"],
            "model": model if isinstance(model, str) else defaults["model"],
            "key": api_key,
        }
    return {"version": 2, "activeProfile": "default", "profiles": profiles}


def resolveActive(cfg: ProfilesConfig) -> ResolvedCredential | None:
    """从激活账户中解析内联密钥。没有有效值时交由调用方处理。"""
    return _resolve_profile(cfg, None)


def _resolve_profile(cfg: ProfilesConfig, fallback: Callable[[str, object], str | None] | None) -> ResolvedCredential | None:
    active = cfg.get("activeProfile")
    profiles_map = cfg.get("profiles")
    if not isinstance(active, str) or not isinstance(profiles_map, dict):
        return None
    p = profiles_map.get(active)
    if not isinstance(p, dict):
        return None
    key = p.get("key")
    if not isinstance(key, str) or not key:
        if fallback is None or not (key := fallback(active, p.get("keyRef"))):
            return None
    return cast(ResolvedCredential, {
        "key": key,
        "provider": p.get("provider"),
        "baseUrl": p.get("baseUrl"),
        "model": p.get("model"),
        "source": f"profile:{active}",
    })
