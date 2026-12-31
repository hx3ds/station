import json

from station.config.config import merge_nested
from station.prototypes.hermes.credentials import (
    media_config,
    refresh_model_capabilities,
    write_media_chain,
)


def hermes_thinking_flag(settings):
    effort = (settings.reasoning_effort or "").strip().lower()
    if not effort:
        return None
    if effort == "none":
        return False
    return True


def stamp_reasoning_effort(agent, settings):
    effort = (settings.reasoning_effort or "").strip()
    if effort:
        agent["reasoning_effort"] = effort
    else:
        agent.pop("reasoning_effort", None)
    return agent


def hermes_config_payload(settings, *, storage_dir):
    hermes_approvals = settings.approvals_mode or "off"
    if hermes_approvals == "always":
        hermes_approvals = "off"
    config = {
        "approvals": {"mode": hermes_approvals},
        "terminal": {"cwd": settings.workspace_dir},
        "plugins": {"enabled": ["station-chat"]},
        "compression": {
            "enabled": True,
            "threshold": 0.25,
            "protect_last_n": 20,
            "in_place": True,
        },
    }
    model_cfg = {}
    provider = settings.gateway_provider()
    model_name = settings.model
    if provider:
        model_cfg["provider"] = provider
    if model_name:
        model_cfg["default"] = model_name
    if settings.uses_local_llm():
        if settings.local_llm_base_url:
            model_cfg["base_url"] = settings.local_llm_base_url
        if settings.local_llm_api_key:
            model_cfg["api_key"] = settings.local_llm_api_key
        model_cfg["context_length"] = max(settings.local_llm_context_window or 0, 65536)
        if settings.local_llm_max_output:
            model_cfg["max_tokens"] = settings.local_llm_max_output
        config["auxiliary"] = {"title_generation": {"enabled": False}}
        if settings.local_llm_base_url:
            provider = {
                "name": settings.gateway_provider(),
                "base_url": settings.local_llm_base_url,
                "api_key": settings.local_llm_api_key or "local",
                "model": model_name,
            }
            thinking = hermes_thinking_flag(settings)
            if thinking is not None:
                provider["extra_body"] = {"chat_template_kwargs": {"enable_thinking": thinking}}
            config["custom_providers"] = [provider]
    if settings.reasoning_effort:
        model_cfg["reasoning_effort"] = settings.reasoning_effort
    if model_cfg:
        config["model"] = model_cfg
    refresh_model_capabilities(
        storage_dir,
        keys=settings.keys or {},
        hermes_python=settings.hermes_python,
        hermes_root=settings.hermes_root,
        chat_provider=settings.gateway_provider(),
        chat_model=settings.model,
    )
    media = media_config(
        storage_dir,
        keys=settings.keys or {},
        video=bool(settings.video_enabled),
        live=bool(settings.live_voice),
        local_chat=settings.uses_local_llm(),
        chat_provider=settings.gateway_provider(),
        chat_model=settings.model,
    )
    config = merge_nested(config, media)
    disabled = [item for item in (settings.disabled_toolsets or []) if item]
    if not settings.video_enabled:
        for name in ("video", "video_gen"):
            if name not in disabled:
                disabled.append(name)
    else:
        disabled = [name for name in disabled if name not in {"video", "video_gen"}]
    config["disabled_toolsets"] = disabled
    agent = dict(config.get("agent") or {})
    agent["disabled_toolsets"] = disabled
    if "image_input_mode" not in agent:
        agent["image_input_mode"] = "native"
    stamp_reasoning_effort(agent, settings)
    config["agent"] = agent
    merged = merge_nested(config, settings.config_overrides)
    disabled = [item for item in (merged.get("disabled_toolsets") or []) if item]
    if settings.video_enabled:
        disabled = [name for name in disabled if name not in {"video", "video_gen"}]
    else:
        for name in ("video", "video_gen"):
            if name not in disabled:
                disabled.append(name)
    merged["disabled_toolsets"] = disabled
    agent = dict(merged.get("agent") or {})
    agent["disabled_toolsets"] = disabled
    if not agent.get("image_input_mode"):
        agent["image_input_mode"] = (media.get("agent") or {}).get("image_input_mode") or "native"
    stamp_reasoning_effort(agent, settings)
    agent["stream_first_byte_seconds"] = 100
    merged["agent"] = agent
    if not settings.live_voice:
        voice = dict(merged.get("voice") or {})
        voice["voice_chat_mode"] = "chained"
        merged["voice"] = voice
    return merged


def write_hermes_config(*, hermes_home, settings, storage_dir, payload=None):
    hermes_home.mkdir(parents=True, exist_ok=True)
    refresh_model_capabilities(
        storage_dir,
        keys=settings.keys or {},
        hermes_python=settings.hermes_python,
        hermes_root=settings.hermes_root,
        chat_provider=settings.gateway_provider(),
        chat_model=settings.model,
    )
    if payload is None:
        payload = hermes_config_payload(settings, storage_dir=storage_dir)
    (hermes_home / "config.yaml").write_text(
        json.dumps(payload, indent=2),
        encoding="utf-8",
    )
    write_media_chain(
        hermes_home,
        storage_dir,
        keys=settings.keys or {},
        video=bool(settings.video_enabled),
        live=bool(settings.live_voice),
        chat_provider=settings.gateway_provider(),
        chat_model=settings.model,
    )
