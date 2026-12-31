from dataclasses import dataclass
from pathlib import Path
import json
import os
import subprocess

from station import logger
from station.prototypes.boundary import ext_dict, ext_mapping_get, ext_require, ext_str
from station.prototypes.launch_settings import (
    XAI_PROVIDERS,
    apply_local_provider_env,
    ensure_loopback_no_proxy,
    child_process_env,
    collect_provider_env,
    launch_sections,
    merge_launch_settings,
    resolve_local_llm,
    split_provider_model,
    uses_xai as provider_uses_xai,
    voice_settings_from_mapping,
)

HERMES_ROOT = Path(__file__).resolve().parents[5] / "hermes-agent"
HERMES_CUSTOM_PROVIDER = "custom"
DEFAULT_TUI_TOOLSETS = ("file", "terminal", "web", "vision", "image_gen", "memory", "station", "cronjob")
DEVICE_CODE_PROVIDERS = ("nous", "openai-codex", "minimax-oauth", "xai-oauth")


def hermes_home_path(storage_dir):
    return Path(storage_dir).resolve() / "hermes_home"


def _saved_device_provider(provider, model=""):
    provider = (provider or "").strip()
    if provider not in DEVICE_CODE_PROVIDERS and provider not in XAI_PROVIDERS:
        return None
    return {"provider": provider, "model": (model or "").strip()}


def _provider_from_config(path):
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    data = ext_dict("hermes config", data)
    model = data.get("model")
    if model is None:
        return None
    model = ext_dict("hermes config model", model)
    return _saved_device_provider(
        ext_str("hermes config model.provider", model.get("provider")),
        ext_str("hermes config model.default", model.get("default")),
    )


def _provider_from_auth(path):
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    data = ext_dict("hermes auth", data)
    providers = data.get("providers")
    if type(providers) is not dict:
        return None
    active = ext_str("hermes auth active_provider", data.get("active_provider"))
    if active not in providers:
        return None
    return _saved_device_provider(active)


def load_saved_provider(storage_dir, *, keys=None):
    from station.prototypes.hermes.credentials import last_saved_credential

    cred = last_saved_credential(storage_dir, keys=keys)
    if cred is not None:
        return {
            "provider": cred["chat_provider"],
            "model": cred.get("model") or "",
            "kind": cred.get("kind") or "",
        }
    home = hermes_home_path(storage_dir)
    return _provider_from_config(home / "config.yaml") or _provider_from_auth(home / "auth.json")


def _query_provider_default_model(*, provider, hermes_root, hermes_python, workspace_dir):
    root = Path(hermes_root)
    if not root.is_dir() or not hermes_python:
        return ""
    home = hermes_home_path(workspace_dir)
    home.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["HERMES_HOME"] = str(home)
    env["HERMES_PYTHON_SRC_ROOT"] = str(root)
    env["PYTHONPATH"] = str(root)
    script = Path(__file__).resolve().parent / "provider_auth.py"
    try:
        proc = subprocess.run(
            [hermes_python, str(script), "default-model", provider],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.error("Hermes default model lookup failed provider=%s error=%s", provider, exc)
        return ""
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        logger.error("Hermes default model lookup failed provider=%s error=%s", provider, detail)
        return ""
    line = (proc.stdout or "").strip().splitlines()
    if not line:
        return ""
    try:
        payload = json.loads(line[-1])
    except json.JSONDecodeError:
        logger.error("Hermes default model lookup returned invalid JSON provider=%s", provider)
        return ""
    payload = ext_dict("Hermes default model", payload)
    return ext_str("model", payload.get("model")).strip()


def _resolve_python(hermes, hermes_root):
    explicit = ext_mapping_get(hermes, "python", (str,), "").strip()
    if explicit:
        return explicit
    for rel in (".venv/bin/python", ".venv/bin/python3"):
        candidate = hermes_root / rel
        if candidate.exists():
            return str(candidate)
    return "python3"


@dataclass(slots=True)
class HermesLaunchSettings:
    hermes_root: Path
    hermes_python: str
    workspace_dir: str
    model: str
    provider: str
    reasoning_effort: str
    fast: bool
    approvals_mode: str
    voice_reply_mode: str
    extra_env: dict
    config_overrides: dict
    local_llm_base_url: str
    local_llm_api_key: str
    local_llm_context_window: int
    local_llm_max_output: int
    disabled_toolsets: list
    api_key: str
    voice: dict
    base_url: str
    enabled_toolsets: list = None
    video_enabled: bool = False
    live_voice: bool = False
    keys: dict = None
    storage_dir: str = ""

    def uses_local_llm(self):
        return bool(self.local_llm_base_url)

    def uses_xai(self):
        return provider_uses_xai(self.provider, self.model, local_llm=self.uses_local_llm())

    def gateway_provider(self):
        if self.uses_local_llm():
            return HERMES_CUSTOM_PROVIDER
        provider = (self.provider or "").strip()
        kind = provider.lower()
        if kind in {"xai-oauth", "grok-oauth"}:
            return "xai-oauth"
        if kind in {"xai", "grok"}:
            return "xai"
        if kind and kind != HERMES_CUSTOM_PROVIDER:
            return provider
        if self.uses_xai():
            return "xai-oauth"
        return ""

    def tui_toolsets(self):
        if self.enabled_toolsets is not None:
            return ",".join(str(name).strip() for name in self.enabled_toolsets if str(name).strip())
        from station.prototypes.hermes.credentials import toolsets_for

        names = toolsets_for(
            base=DEFAULT_TUI_TOOLSETS,
            storage_dir=self.storage_dir or self.workspace_dir,
            keys=self.keys or {},
            video=self.video_enabled,
            disabled=self.disabled_toolsets,
        )
        return ",".join(names)

    def apply_process_env(self, env):
        merged = child_process_env(self.extra_env, base=env)
        if self.uses_local_llm():
            merged = apply_local_provider_env(merged, base_url=self.local_llm_base_url)
        return ensure_loopback_no_proxy(merged)

    @classmethod
    def from_model_settings(cls, model_settings, *, default_workspace, config_file=None, secret_file=None, overlay=None):
        raw = merge_launch_settings(
            model_settings,
            config_file=config_file,
            secret_file=secret_file,
            overlay=overlay,
        )

        sections = launch_sections(raw, "hermes", "model", "voice", "keys", "local_llm", "config", "media")
        hermes = sections["hermes"]
        model = sections["model"]
        voice = sections["voice"]
        keys = sections["keys"]
        local_llm = sections["local_llm"]
        media = sections["media"]
        config_overrides = dict(sections["config"])
        disabled_toolsets = ext_mapping_get(config_overrides, "disabled_toolsets", (list,), None, allow_none=True)
        if disabled_toolsets is None:
            disabled_toolsets = ext_mapping_get(model, "disabled_toolsets", (list,), [])
        disabled_toolsets = [
            ext_require("disabled_toolsets[]", item, (str,)).strip()
            for item in disabled_toolsets
        ]
        disabled_toolsets = [item for item in disabled_toolsets if item]
        config_overrides["disabled_toolsets"] = disabled_toolsets
        if "memory_enabled" not in config_overrides and "memory_enabled" in model:
            config_overrides["memory_enabled"] = ext_mapping_get(model, "memory_enabled", (bool,), False)

        hermes_root = Path(
            ext_mapping_get(hermes, "root", (str,), "").strip() or str(HERMES_ROOT)
        ).expanduser()

        workspace_dir = str(Path(
            ext_mapping_get(hermes, "workspace", (str,), "").strip() or default_workspace
        ).expanduser().resolve())

        voice_reply_mode = voice_settings_from_mapping(voice)

        provider, model_id = split_provider_model(
            ext_mapping_get(model, "model", (str,), "").strip(),
            ext_mapping_get(model, "provider", (str,), "").strip(),
        )
        saved = load_saved_provider(default_workspace, keys=keys)
        if saved is not None:
            provider = saved["provider"]
            if saved.get("kind") == "key" or saved.get("model"):
                model_id = saved.get("model") or ""
            else:
                model_id = saved["model"] or model_id

        hermes_python = _resolve_python(hermes, hermes_root)
        kind = (provider or "").strip().lower()
        if not model_id and (kind in DEVICE_CODE_PROVIDERS or kind in XAI_PROVIDERS or kind in {"openai", "minimax"}):
            lookup = "xai-oauth" if kind in {"xai-oauth", "grok-oauth"} else ("xai" if kind in {"xai", "grok"} else kind)
            model_id = _query_provider_default_model(
                provider=lookup,
                hermes_root=hermes_root,
                hermes_python=hermes_python,
                workspace_dir=workspace_dir,
            ) or model_id

        extra_env = collect_provider_env(keys)
        video_enabled = ext_mapping_get(media, "video", (bool,), False)
        live_voice = ext_mapping_get(voice, "live", (bool,), False)
        if kind in DEVICE_CODE_PROVIDERS or kind in {"openai", "xai", "minimax", "openrouter", "anthropic", "groq"}:
            local_llm_base_url = ""
            local_llm_api_key = ""
            local_llm_context_window = 0
            local_llm_max_output = 0
        else:
            (
                provider,
                local_llm_base_url,
                local_llm_api_key,
                _uses_local,
                local_llm_context_window,
                local_llm_max_output,
            ) = resolve_local_llm(
                model=model,
                keys=keys,
                local_llm=local_llm,
                extra_env=extra_env,
                provider=provider,
                empty_provider=HERMES_CUSTOM_PROVIDER,
            )

        return cls(
            hermes_root=hermes_root,
            hermes_python=hermes_python,
            workspace_dir=workspace_dir,
            model=model_id,
            provider=provider,
            reasoning_effort=ext_mapping_get(model, "reasoning_effort", (str,), "").strip(),
            fast=ext_mapping_get(model, "fast", (bool,), False),
            approvals_mode=ext_mapping_get(model, "approvals_mode", (str,), "").strip() or "always",
            voice_reply_mode=voice_reply_mode,
            extra_env=extra_env,
            config_overrides=config_overrides,
            local_llm_base_url=local_llm_base_url,
            local_llm_api_key=local_llm_api_key,
            local_llm_context_window=local_llm_context_window,
            local_llm_max_output=local_llm_max_output,
            disabled_toolsets=disabled_toolsets,
            api_key=local_llm_api_key,
            voice=dict(voice),
            base_url=local_llm_base_url,
            video_enabled=video_enabled,
            live_voice=live_voice,
            keys=dict(keys),
            storage_dir=str(Path(default_workspace).expanduser().resolve()),
        )
