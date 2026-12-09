"""User / project / global settings store.

Persists the Settings drawer fields (Voice / MCP / Cloud / Metrics
+ Coder sub-mode) in three layers:

  - **In-memory cache** (this module) for the live process
  - **JSON file on disk** at ``<data_dir>/settings.json`` so the
    server can be restarted without losing the user's knobs
  - **Per-project overrides** stored on ``Project.metadata`` for
    things that need to follow a project (e.g. Coder mode)

The frontend talks to ``/api/settings`` (global) and
``/api/projects/{id}/settings`` (per-project). This module owns
the file I/O and the in-memory mirror.
"""
from __future__ import annotations

import json
import logging
import os
import stat
import threading
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Default settings (mirrors web/src/stores/settingsStore.ts)
# ---------------------------------------------------------------------------


@dataclass
class VoiceSettings:
    ttsProvider: str = "edge"          # "edge" | "mock"
    ttsVoice: str = "en-US-AriaNeural"
    sttProvider: str = "mock"          # "mock" | "whisper"
    sttLanguage: str = "en"
    autoPlay: bool = False
    # The settings drawer's voice panel persists these five alongside the
    # rest, and every one of them is read back on each synthesis request
    # (api/routes/voice.py takes rate/volume/pitch per call, and the panel's
    # sliders are the only place they can come from). A field the front end
    # writes and this dataclass does not declare is not a missing feature --
    # it is a save that dies with a TypeError and takes the whole settings
    # payload down with it, including the parts that did work.
    voiceMode: bool = False
    rate: int = 0            # percent, -90..200, engine reads "+10%"
    volume: int = 0          # percent, -100..100
    pitch: int = 0           # Hz offset, -100..100
    engine: str = "auto"     # "auto" | "edge"


@dataclass
class UpdateSettings:
    """R38.9: whether the app may ask GitHub for a newer release.

    The *apply* step is never covered by this flag — it always needs an
    explicit click — and the download only happens then either.
    """
    check: bool = True


@dataclass
class McpSettings:
    enabledServers: list = field(default_factory=lambda: ["filesystem"])
    permissionPrompt: bool = True


@dataclass
class CloudSettings:
    s3Bucket: str = ""
    s3Region: str = "us-east-1"
    s3Endpoint: str = ""
    addressingStyle: str = "auto"     # auto | virtual | path


@dataclass
class MetricsSettings:
    showInFooter: bool = True


@dataclass
class WeComSettings:
    """企业微信「自建应用」双向通道配置 (R38.6 §35).

    只保存用户在企业微信后台创建自建应用时得到的 5 个值 + 一个启用
    开关，全部不硬编码。``corp_secret`` / ``token`` /
    ``encoding_aes_key`` 是敏感值：读取配置的 API 必须脱敏后再返回，
    也绝不能写进日志。字段名与 ``kairos/wecom.py:WeComConfig`` 对齐，
    方便互相映射。
    """
    corp_id: str = ""
    corp_secret: str = ""
    agent_id: str = ""
    token: str = ""
    encoding_aes_key: str = ""
    enabled: bool = False


@dataclass
class OpenAIProviderConfig:
    """R37+: per-provider config (OpenAI-compatible).

    Mirrors ``web/src/stores/settingsStore.ts:OpenAIConfig`` so the
    frontend's POST /api/projects/settings is round-tripped to disk
    without losing data. ``endpoint_url`` is the full URL the test
    probe hits (R38.5 — the user owns the path); ``base_url`` is
    used by the orchestrator's actual chat calls.
    """
    endpointUrl: str = "https://api.openai.com/v1/chat/completions"
    baseUrl: str = "https://api.openai.com/v1"
    apiKey: str = ""
    model: str = "gpt-4o"


@dataclass
class AnthropicProviderConfig:
    """R37+: per-provider config (Anthropic-compatible)."""
    endpointUrl: str = "https://api.anthropic.com/v1/messages"
    baseUrl: str = "https://api.anthropic.com"
    apiKey: str = ""
    model: str = "claude-3-5-sonnet-latest"


@dataclass
class Settings:
    """The full settings blob. Mirrors the frontend store."""
    voice: VoiceSettings = field(default_factory=VoiceSettings)
    mcp: McpSettings = field(default_factory=McpSettings)
    cloud: CloudSettings = field(default_factory=CloudSettings)
    metrics: MetricsSettings = field(default_factory=MetricsSettings)
    updates: UpdateSettings = field(default_factory=UpdateSettings)
    # R38.6 §35: 企业微信自建应用双向通道。5 个凭据 + 启用开关，
    # 由 /api/wecom/config 写入、由回调路由读取。
    wecom: WeComSettings = field(default_factory=WeComSettings)
    ollama_base_url: str = ""          # http://127.0.0.1:11434 by default
    # New: free-form provider config keyed by model name. Used by
    # the cost / provider system to look up the API key env var.
    provider_env_map: Dict[str, str] = field(default_factory=dict)
    # Round 8: active LLM provider. "openai" | "anthropic" | "ollama"
    # | "deepseek" | "custom" — drives the model router.
    active_provider: str = "openai"
    # Round 8: provider panel — exposed to the frontend as a nested
    # ``provider`` object on the wire (matches
    # web/src/stores/settingsStore.ts:ProviderSettings). Stored flat
    # on disk for backwards-compat with earlier settings.json files.
    provider_ollama_base_url: str = "http://127.0.0.1:11434"
    provider_ollama_model: str = "qwen2.5-coder:7b"
    provider_api_key_env: str = "OPENAI_API_KEY"
    # R37+: per-provider (openai / anthropic) full configs. Stored
    # nested in the wire ``provider`` object so the frontend can
    # round-trip everything in one POST. Pre-existing flat fields
    # above are kept for backwards-compat with older settings.json.
    provider_openai: OpenAIProviderConfig = field(
        default_factory=OpenAIProviderConfig)
    provider_anthropic: AnthropicProviderConfig = field(
        default_factory=AnthropicProviderConfig)
    # Round 8: per-tier memory scope. "user" memories follow
    # the user across projects; "project" stay with one project;
    # "session" are kept in-memory only for the current loop.
    memory_user_path: str = ""        # file path; "" → default
    memory_project_path: str = ""     # file path; "" → default
    # Global sandbox switch (see kairos/access_control.py). When True the
    # terminal + file tools stop confining themselves to the project
    # directory and may touch any file / run any command (shell pipelines
    # included). The KAIROS_FULL_ACCESS env var forces it on regardless of
    # this value. Defaults to False so behaviour is unchanged.
    fullAccess: bool = False


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


def _tighten_data_dir_acl(data_dir: Path) -> None:
    """Best-effort Windows ACL tightening for the data dir (item 6, short-term).

    The implementation lives in ``kairos.data_dir_acl`` so the API startup
    path tightens the directory too, not only a settings save -- a user who
    never opens the settings drawer otherwise keeps the default
    ``Everyone:(OI)(CI)(F)`` on a folder holding their API keys.

    Order matters and is enforced there: grant first, strip inheritance
    second, verify last (see that module's docstring for why). Never raises.
    Not a substitute for the long-term secrets store (see
    docs/SECURITY_THREAT_MODEL.md section 7.4).
    """
    try:
        from kairos.data_dir_acl import harden

        harden(data_dir)
    except Exception as exc:  # noqa: BLE001 - a save must never fail on this
        logger.debug("settings: ACL tightening failed: %s", exc)


class SettingsStore:
    """Thread-safe settings with disk persistence."""

    def __init__(self, path: Optional[Path] = None) -> None:
        # Default location: <repo>/data/settings.json — the SAME file
        # the model router reads (kairos/llm/model_router.py
        # settings_path()). Previously this defaulted to CWD-relative
        # "./settings.json", so the SettingsDrawer's saved provider
        # config landed in a different file depending on how the
        # backend was launched — after a restart (different CWD) the
        # saved LLM settings were silently gone. Anchoring to the
        # repo-absolute data dir makes persistence survive ANY launch
        # method, and puts the drawer's provider config in the file
        # the model router actually reads. KAIROS_DATA_DIR still
        # overrides it.
        if path is None:
            data_dir = Path(os.environ.get(
                "KAIROS_DATA_DIR",
                Path(__file__).resolve().parent.parent / "data",
            ))
            path = data_dir / "settings.json"
        self.path = path
        self._lock = threading.Lock()
        self._settings = Settings()
        self._load()

    # -- file I/O -------------------------------------------------------

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            logger.warning("settings: failed to load %s: %s", self.path, exc)
            return
        self._settings = _from_dict(raw)

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Merge, don't replace: data/settings.json also holds
            # legacy keys owned by other subsystems (api_keys,
            # custom_models, role_mappings, loop_config). A plain
            # replace would silently wipe the user's custom models /
            # role assignments on every SettingsDrawer save.
            existing: Dict[str, Any] = {}
            if self.path.is_file():
                try:
                    existing = json.loads(self.path.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    existing = {}
            merged = {**existing, **_to_dict(self._settings)}
            self.path.write_text(
                json.dumps(merged, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            # settings.json holds live LLM API keys and WeCom callback
            # secrets. Restrict it to the owner (0600). On Windows chmod
            # only covers the read-only bit; deployments needing a real ACL
            # should set one on data/ via icacls. Never log the contents.
            try:
                os.chmod(self.path, stat.S_IRUSR | stat.S_IWUSR)
            except OSError as exc:
                logger.debug("settings: could not tighten %s permissions: %s",
                             self.path.name, exc)
            # Short-term hardening (item 6): chmod 0600 above is not a real
            # ACL on Windows, so also tighten data/ itself. Best-effort
            # only -- never raises (see _tighten_data_dir_acl).
            _tighten_data_dir_acl(self.path.parent)
        except OSError as exc:
            logger.warning("settings: failed to save %s: %s", self.path, exc)

    # -- public ---------------------------------------------------------

    def get(self) -> Settings:
        with self._lock:
            return _clone(self._settings)

    def update(self, patch: Dict[str, Any]) -> Settings:
        """Merge *patch* (partial dict) into the current settings.

        The patch can include any of the top-level sections
        (``voice``, ``mcp``, ``cloud``, ``metrics``,
        ``ollama_base_url``, ``provider_env_map``,
        ``active_provider``, ``provider``,
        ``provider_openai``, ``provider_anthropic``).
        Sections not in the patch are left untouched. Within a
        section, only the keys present in the patch are updated.

        The ``provider`` section is accepted as a nested dict
        (matching the frontend ``ProviderSettings``) and split into
        the flat ``active_provider`` / ``provider_ollama_base_url``
        / ``provider_ollama_model`` / ``provider_api_key_env``
        fields on disk. R37+ also persists the per-provider openai /
        anthropic configs (endpointUrl, baseUrl, apiKey, model) so
        the user's LLM settings survive a backend restart.
        """
        with self._lock:
            current = _to_dict(self._settings)
            for section, sub in patch.items():
                if isinstance(sub, dict):
                    # 遮罩占位串（抽屉回传）绝不能覆盖磁盘上的真密钥。
                    sub = _strip_masked_keys(sub)
                    for _nested_name in ("openai", "anthropic"):
                        if isinstance(sub.get(_nested_name), dict):
                            sub[_nested_name] = _strip_masked_keys(
                                sub[_nested_name])
                if section in ("ollama_base_url", "provider_env_map",
                               "fullAccess"):
                    current[section] = sub
                    continue
                if section == "active_provider":
                    current["active_provider"] = sub
                    # Keep nested provider.active in sync so the
                    # SettingsDrawer reads the new value back.
                    if isinstance(current.get("provider"), dict):
                        current["provider"] = dict(current["provider"], active=sub)
                    continue
                if section == "provider" and isinstance(sub, dict):
                    # Nested provider panel from the SettingsDrawer.
                    # We keep both the flat and nested forms in sync so
                    # ``_from_dict(current)`` re-reads the new values
                    # regardless of which shape wins.
                    nested_now = (
                        current.get("provider") if isinstance(current.get("provider"), dict) else {}
                    )
                    flat_active = current.get("active_provider", "openai")
                    flat_url = current.get("provider_ollama_base_url", "http://127.0.0.1:11434")
                    flat_model = current.get("provider_ollama_model", "qwen2.5-coder:7b")
                    flat_key = current.get("provider_api_key_env", "OPENAI_API_KEY")
                    if "active" in sub:
                        flat_active = sub["active"]
                    if "ollamaBaseUrl" in sub:
                        flat_url = sub["ollamaBaseUrl"]
                    if "ollamaModel" in sub:
                        flat_model = sub["ollamaModel"]
                    if "apiKeyEnv" in sub:
                        flat_key = sub["apiKeyEnv"]
                    current["active_provider"] = flat_active
                    current["provider_ollama_base_url"] = flat_url
                    current["provider_ollama_model"] = flat_model
                    current["provider_api_key_env"] = flat_key
                    current["provider"] = {
                        "active": flat_active,
                        "ollamaBaseUrl": flat_url,
                        "ollamaModel": flat_model,
                        "apiKeyEnv": flat_key,
                    }
                    # R37+: persist the per-provider openai / anthropic
                    # configs (endpointUrl, baseUrl, apiKey, model).
                    # Without this, the user's LLM settings were lost
                    # on backend restart (the new keys were silently
                    # dropped by the older update() code).
                    if isinstance(sub.get("openai"), dict):
                        current["provider_openai"] = dict(
                            current.get("provider_openai") or {}, **sub["openai"])
                        if isinstance(current.get("provider"), dict):
                            current["provider"] = dict(
                                current["provider"],
                                openai=current["provider_openai"])
                    if isinstance(sub.get("anthropic"), dict):
                        current["provider_anthropic"] = dict(
                            current.get("provider_anthropic") or {}, **sub["anthropic"])
                        if isinstance(current.get("provider"), dict):
                            current["provider"] = dict(
                                current["provider"],
                                anthropic=current["provider_anthropic"])
                    # Avoid a stale read from the prior nested block.
                    _ = nested_now
                    continue
                if section == "provider_openai" and isinstance(sub, dict):
                    # Top-level provider_openai (alternative to nested).
                    current["provider_openai"] = dict(
                        current.get("provider_openai") or {}, **sub)
                    continue
                if section == "provider_anthropic" and isinstance(sub, dict):
                    # Top-level provider_anthropic (alternative to nested).
                    current["provider_anthropic"] = dict(
                        current.get("provider_anthropic") or {}, **sub)
                    continue
                if section not in current or not isinstance(sub, dict):
                    continue
                if not isinstance(current.get(section), dict):
                    current[section] = {}
                current[section].update(sub)
            self._settings = _from_dict(current)
            self._save()
            return _clone(self._settings)

    def reset(self) -> Settings:
        with self._lock:
            self._settings = Settings()
            self._save()
            return _clone(self._settings)


# ---------------------------------------------------------------------------
# (de)serialization
# ---------------------------------------------------------------------------


_MASK_MARKERS = ('...', '***', '…', '•')


def _looks_like_masked_key(value: Any) -> bool:
    """``True`` 当 value 是遮罩后的占位串（或空串），不是真密钥。

    Settings 抽屉把密钥渲染成 ``sk-1234...abcd`` 形状；保存抽屉状态时
    这个占位串会被 POST 回来。早期代码把它盲目 merge 进 settings.json，
    真密钥就被假值覆盖，下一次 LLM 调用直接 401（AuthenticationError）。
    空串同样按「没填」处理 —— 抽屉没动过的字段不该清掉已存的值。
    """
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text:
        return True
    return any(marker in text for marker in _MASK_MARKERS)


def _strip_masked_keys(sub: dict) -> dict:
    """从传入的补丁里摘掉遮罩 / 空的 ``apiKey``（其余字段照旧）。"""
    out = dict(sub)
    for field_name in ("apiKey", "api_key"):
        if field_name in out and _looks_like_masked_key(out[field_name]):
            out.pop(field_name, None)
    return out


def _to_dict(s: Settings) -> dict:
    return {
        "voice": asdict(s.voice),
        "mcp": {
            "enabledServers": list(s.mcp.enabledServers),
            "permissionPrompt": s.mcp.permissionPrompt,
        },
        "cloud": asdict(s.cloud),
        "metrics": asdict(s.metrics),
        "updates": asdict(s.updates),
        # R38.6 §35: 企业微信自建应用配置（含敏感值，落盘在 data/，
        # 不回显、不打日志；GET /api/wecom/config 会脱敏）。
        "wecom": asdict(s.wecom),
        "ollama_base_url": s.ollama_base_url,
        "provider_env_map": dict(s.provider_env_map),
        "active_provider": s.active_provider,
        # Nested provider panel — mirrors web/src/stores/settingsStore.ts
        # ProviderSettings so the SettingsDrawer can read/write the
        # whole object with one POST. R37+ includes the full openai /
        # anthropic per-provider configs (endpointUrl, baseUrl, apiKey,
        # model). The legacy ollama fields stay for backwards-compat.
        "provider": {
            "active": s.active_provider,
            "ollamaBaseUrl": s.provider_ollama_base_url,
            "ollamaModel": s.provider_ollama_model,
            "apiKeyEnv": s.provider_api_key_env,
            "openai": asdict(s.provider_openai),
            "anthropic": asdict(s.provider_anthropic),
        },
        # R37+: also keep the per-provider configs at the top level so
        # older readers (and the migration code) can find them.
        "provider_openai": asdict(s.provider_openai),
        "provider_anthropic": asdict(s.provider_anthropic),
        "memory_user_path": s.memory_user_path,
        "memory_project_path": s.memory_project_path,
        "fullAccess": bool(s.fullAccess),
    }


# ---------------------------------------------------------------------------
# Redacted public view + HTTP patch guard (security P0-3 / P2-2)
# ---------------------------------------------------------------------------

_MASKED_VALUE = "••••••"
_SECRET_FIELDS = {
    "wecom": ("corp_secret", "token", "encoding_aes_key"),
    "provider_openai": ("apiKey",),
    "provider_anthropic": ("apiKey",),
}
#: A change to one of these fields via HTTP needs an explicit confirmation
#: header. A simple CSRF POST cannot set a custom header (it triggers a CORS
#: preflight), which is what makes this a real second factor.
_SENSITIVE_PATCH_FIELDS = frozenset({
    "corp_secret", "token", "encoding_aes_key", "apiKey",
    "baseUrl", "endpointUrl",
})


def _masked_block(block: Dict[str, Any], fields) -> Dict[str, Any]:
    out = dict(block)
    for name in fields:
        value = out.get(name)
        out[name] = _MASKED_VALUE if value else ""
        out[f"has_{name}"] = bool(value)
    return out


def public_dict(s: Settings) -> dict:
    """The wire view of settings: never contains a live credential.

    Masked values use ``_MASK_MARKERS`` so the Settings drawer can POST the
    whole object back without overwriting the stored secret (see
    :func:`_strip_masked_keys`). ``has_*`` booleans let the UI show whether a
    value is configured.
    """
    data = _to_dict(s)
    # `secret_fields`, not `fields`: the module imports `dataclasses.fields`
    # at the top, and shadowing it here made a later reader think the call
    # below was this loop variable (ruff F402).
    for section, secret_fields in _SECRET_FIELDS.items():
        if isinstance(data.get(section), dict):
            data[section] = _masked_block(data[section], secret_fields)
    nested = data.get("provider")
    if isinstance(nested, dict):
        nested = dict(nested)
        for sub in ("openai", "anthropic"):
            if isinstance(nested.get(sub), dict):
                nested[sub] = _masked_block(nested[sub], ("apiKey",))
        data["provider"] = nested
    return data


def patch_requires_confirm(patch: Dict[str, Any], current: Dict[str, Any]) -> bool:
    """True when an HTTP patch would *change* a stored secret or endpoint.

    Returning the masked placeholder (or an empty value) is not a change:
    ``_strip_masked_keys`` drops it in ``update()``. Only a real new value
    different from the on-disk one requires ``X-Kairos-Confirm-Sensitive``.
    """
    def walk(node: Any, baseline: Any) -> bool:
        if not isinstance(node, dict):
            return False
        for key, value in node.items():
            old = baseline.get(key) if isinstance(baseline, dict) else None
            if (key in _SENSITIVE_PATCH_FIELDS and isinstance(value, str)
                    and not _looks_like_masked_key(value) and value != old):
                return True
            if isinstance(value, dict) and walk(value, old):
                return True
        return False

    return walk(patch, current)


def _provider_block(nested: Any, flat: Any, key: str) -> Dict[str, Any]:
    """The per-provider config mapping for ``key``.

    Prefers ``provider.<key>`` (the current wire format), falls back to the
    flat top-level copy (older settings.json files), then to an empty dict.
    Returns a real dict in every case, so ``**block`` is always a splat of a
    mapping — an inferred ``Any | dict | None`` is not.
    """
    inner = nested.get(key) if isinstance(nested, dict) else None
    if isinstance(inner, dict):
        return inner
    return flat if isinstance(flat, dict) else {}


def _provider_config(raw: Dict[str, Any], cls: Any) -> Any:
    """Build a provider dataclass from an untrusted mapping.

    The backend's own GET (``public_dict`` / ``_masked_block``) adds read-only
    markers such as ``has_apiKey`` to ``provider.openai``. The frontend then
    POSTs that very object back on Save. Splatting it into the dataclass made
    ``OpenAIProviderConfig(**raw)`` raise ``TypeError: unexpected keyword
    argument 'has_apiKey'`` — HTTP 500, LLM settings impossible to save.

    Keep only declared fields, ignoring every unknown key. The same rule is
    applied to legacy JSON on load, so a stale/foreign key can never break
    the whole settings file (mirrors the ``WeComSettings`` handling above).
    """
    known = {f.name for f in fields(cls)}
    return cls(**{k: v for k, v in (raw or {}).items() if k in known})


def _from_dict(d: dict) -> Settings:
    voice = VoiceSettings(**(d.get("voice") or {}))
    mcp_raw = d.get("mcp") or {}
    mcp = McpSettings(
        enabledServers=list(mcp_raw.get("enabledServers") or ["filesystem"]),
        permissionPrompt=bool(mcp_raw.get("permissionPrompt", True)),
    )
    cloud = CloudSettings(**(d.get("cloud") or {}))
    metrics = MetricsSettings(**(d.get("metrics") or {}))
    updates = UpdateSettings(**(d.get("updates") or {}))
    # R38.6 §35: 企业微信配置。只取已知字段，避免旧文件里出现未知键
    # 时把整个 settings 加载搞崩。
    wecom_raw = d.get("wecom") or {}
    wecom = WeComSettings(
        corp_id=str(wecom_raw.get("corp_id") or ""),
        corp_secret=str(wecom_raw.get("corp_secret") or ""),
        agent_id=str(wecom_raw.get("agent_id") or ""),
        token=str(wecom_raw.get("token") or ""),
        encoding_aes_key=str(wecom_raw.get("encoding_aes_key") or ""),
        enabled=bool(wecom_raw.get("enabled", False)),
    )
    # Provider panel: prefer nested ``provider`` object; fall back to
    # the flat ``active_provider`` field (older settings.json files).
    nested_provider = d.get("provider") or {}
    # R37+: openai / anthropic per-provider configs. Prefer the nested
    # ``provider.openai`` object (the new wire format), fall back to
    # the top-level ``provider_openai`` (some legacy code paths), and
    # finally to defaults.
    openai_raw = _provider_block(nested_provider, d.get("provider_openai"), "openai")
    anthropic_raw = _provider_block(nested_provider, d.get("provider_anthropic"),
                                    "anthropic")
    return Settings(
        voice=voice, mcp=mcp, cloud=cloud, metrics=metrics, updates=updates,
        wecom=wecom,
        ollama_base_url=str(d.get("ollama_base_url", "")),
        provider_env_map=dict(d.get("provider_env_map") or {}),
        active_provider=str(
            nested_provider.get("active")
            or d.get("active_provider")
            or "openai"
        ),
        provider_ollama_base_url=str(
            nested_provider.get("ollamaBaseUrl")
            or d.get("provider_ollama_base_url")
            or "http://127.0.0.1:11434"
        ),
        provider_ollama_model=str(
            nested_provider.get("ollamaModel")
            or d.get("provider_ollama_model")
            or "qwen2.5-coder:7b"
        ),
        provider_api_key_env=str(
            nested_provider.get("apiKeyEnv")
            or d.get("provider_api_key_env")
            or "OPENAI_API_KEY"
        ),
        provider_openai=_provider_config(openai_raw, OpenAIProviderConfig),
        provider_anthropic=_provider_config(anthropic_raw, AnthropicProviderConfig),
        memory_user_path=str(d.get("memory_user_path") or ""),
        memory_project_path=str(d.get("memory_project_path") or ""),
        fullAccess=bool(d.get("fullAccess", False)),
    )


def _clone(s: Settings) -> Settings:
    return _from_dict(_to_dict(s))


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------


_store: Optional[SettingsStore] = None
_store_lock = threading.Lock()


def get_store() -> SettingsStore:
    global _store
    if _store is None:
        with _store_lock:
            if _store is None:
                _store = SettingsStore()
    return _store


def reset_store() -> None:
    global _store
    _store = None
