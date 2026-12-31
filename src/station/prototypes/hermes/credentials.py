import json
import os
import re
import subprocess
import time
from pathlib import Path

from station.prototypes.boundary import ext_dict, ext_str
from station.prototypes.fs_paths import write_atomic

from .config import DEVICE_CODE_PROVIDERS, hermes_home_path

SAVES_NAME = "credential_saves.json"
CAPABILITY_CACHE_NAME = "capability_cache.json"

PROVIDER_DEFAULT_MODELS = {
    "xai": "grok-4.6",
    "xai-oauth": "grok-4.6",
    "openai-codex": "gpt-6-sol",
    "openai": "gpt-6-sol",
    "nous": "z-ai/glm-5.3",
    "minimax": "MiniMax-M4",
    "minimax-oauth": "MiniMax-M4",
}

_VISION_NAME = re.compile(
    r"(vision|[-_./]vl\b|llava|pixtral|gpt-4o|gpt-4\.1|gpt-5|gpt-6|grok-|gemini|"
    r"claude-(?:3|4|opus|sonnet|haiku)|qwen[\w.-]*vl|minimax-m[3-9])",
    re.IGNORECASE,
)
_MINIMAX_MAJOR = re.compile(r"minimax[-_]?m(\d+)", re.IGNORECASE)

KEY_CHAT_PROVIDERS = {
    "xai_api_key": "xai",
    "openai_api_key": "openai",
    "minimax_api_key": "minimax",
    "openrouter_api_key": "openrouter",
    "anthropic_api_key": "anthropic",
    "groq_api_key": "groq",
    "mistral_api_key": "mistral",
    "google_api_key": "google",
    "gemini_api_key": "gemini",
}

OAUTH_CHAT_PROVIDERS = {
    "nous": "nous",
    "openai-codex": "openai-codex",
    "minimax-oauth": "minimax-oauth",
    "xai-oauth": "xai-oauth",
}

TASKS = (
    "chat",
    "vision",
    "stt",
    "tts",
    "image_gen",
    "web_search",
    "web_extract",
    "x_search",
    "video_understand",
    "video_gen",
    "live_voice",
)

MODEL_TASKS = (
    "chat",
    "vision",
    "stt",
    "tts",
    "image_gen",
    "video_understand",
    "video_gen",
    "live_voice",
)

NO_MODEL_TASKS = (
    "web_search",
    "web_extract",
    "x_search",
)

TASK_MODEL_PROVIDERS = (
    "xai",
    "openai",
    "openai-codex",
    "nous",
    "minimax",
)

TASK_PROVIDER_ALIASES = {
    "xai": "xai",
    "xai-oauth": "xai",
    "grok": "xai",
    "openai": "openai",
    "openai-codex": "openai-codex",
    "codex": "openai-codex",
    "chatgpt": "openai-codex",
    "gpt": "openai-codex",
    "nous": "nous",
    "minimax": "minimax",
    "minimax-oauth": "minimax",
}

TASK_COMMANDS = tuple("/%s" % name for name in TASKS)


def saves_path(storage_dir):
    return Path(storage_dir).resolve() / SAVES_NAME


def load_saves(storage_dir):
    path = saves_path(storage_dir)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if type(data) is not dict:
        return {}
    out = {}
    for key, value in data.items():
        if type(key) is str and type(value) in (int, float) and value > 0:
            out[key] = float(value)
    return out


def record_save(storage_dir, cred_id, *, saved_at=None):
    cred_id = (cred_id or "").strip()
    if not cred_id:
        return
    saves = load_saves(storage_dir)
    saves[cred_id] = float(saved_at if saved_at is not None else time.time())
    write_atomic(str(saves_path(storage_dir)), json.dumps(saves, indent=2) + "\n")


def drop_save(storage_dir, cred_id):
    cred_id = (cred_id or "").strip()
    if not cred_id:
        return
    saves = load_saves(storage_dir)
    if cred_id not in saves:
        return
    saves.pop(cred_id, None)
    write_atomic(str(saves_path(storage_dir)), json.dumps(saves, indent=2) + "\n")


def oauth_cred_id(provider):
    return "oauth:%s" % (provider or "").strip()


def key_cred_id(slot):
    return "key:%s" % (slot or "").strip()


KEY_PROVIDER_SLOTS = {
    "xai": "xai_api_key",
    "xai-oauth": "xai_api_key",
    "grok": "xai_api_key",
    "openai": "openai_api_key",
    "openai-codex": "openai_api_key",
    "codex": "openai_api_key",
    "chatgpt": "openai_api_key",
    "gpt": "openai_api_key",
    "minimax": "minimax_api_key",
    "minimax-oauth": "minimax_api_key",
    "openrouter": "openrouter_api_key",
    "anthropic": "anthropic_api_key",
    "claude": "anthropic_api_key",
    "groq": "groq_api_key",
    "mistral": "mistral_api_key",
    "google": "google_api_key",
    "gemini": "gemini_api_key",
}

KEY_PROVIDER_OPTIONS = (
    "xai",
    "openai",
    "minimax",
    "openrouter",
    "anthropic",
    "groq",
    "mistral",
    "google",
    "gemini",
)

SLOT_CHAT_PROVIDERS = {
    "xai_api_key": "xai",
    "openai_api_key": "openai",
    "minimax_api_key": "minimax",
    "openrouter_api_key": "openrouter",
    "anthropic_api_key": "anthropic",
    "groq_api_key": "groq",
    "mistral_api_key": "mistral",
    "google_api_key": "google",
    "gemini_api_key": "gemini",
}


def infer_key_slot_from_prefix(value):
    text = (value or "").strip()
    if text.startswith("xai-") or text.startswith("crsr_"):
        return "xai_api_key"
    if text.startswith("sk-or-"):
        return "openrouter_api_key"
    if text.startswith("sk-ant-"):
        return "anthropic_api_key"
    if text.startswith("gsk_"):
        return "groq_api_key"
    if text.startswith("sk-"):
        return "openai_api_key"
    return ""


def slot_for_key_provider(provider):
    return KEY_PROVIDER_SLOTS.get((provider or "").strip().lower(), "")


def normalize_task_provider(name):
    return TASK_PROVIDER_ALIASES.get((name or "").strip().lower(), "")


def pin_provider_for_cred(cred):
    family = _capability_family(cred)
    if family == "xai":
        return "xai"
    if family == "openai-codex":
        return "openai-codex"
    if family == "openai":
        return "openai"
    if family == "nous":
        return "nous"
    if family in {"minimax", "minimax-oauth"}:
        return "minimax"
    return ""


def load_task_models(storage_dir):
    if not storage_dir:
        return {}
    from station.prototypes.model_config import load_overlay

    overlay = load_overlay(storage_dir)
    data = overlay.get("task_models")
    if type(data) is not dict:
        return {}
    out = {}
    for task, providers in data.items():
        if type(task) is not str or type(providers) is not dict:
            continue
        pins = {}
        for provider, model in providers.items():
            if type(provider) is str and type(model) is str and provider.strip() and model.strip():
                pins[provider.strip().lower()] = model.strip()
        if pins:
            out[task.strip().lower()] = pins
    return out


def pinned_model(storage_dir, task, provider):
    task_name = (task or "").strip().lower()
    pin_provider = normalize_task_provider(provider) or (provider or "").strip().lower()
    if not task_name or not pin_provider:
        return ""
    return (load_task_models(storage_dir).get(task_name) or {}).get(pin_provider, "")


def pinned_model_for_cred(storage_dir, task, cred):
    return pinned_model(storage_dir, task, pin_provider_for_cred(cred))


def cred_with_task_model(cred, task, storage_dir=""):
    if type(cred) is not dict:
        return cred
    model = pinned_model_for_cred(storage_dir, task, cred) if storage_dir else ""
    if not model:
        return cred
    out = dict(cred)
    out["model"] = model
    return out


def parse_task_model_command(task, args):
    task_name = (task or "").strip().lower()
    text = (args or "").strip()
    if task_name not in TASKS:
        return {"task": task_name, "provider": "", "model": "", "action": "unknown_task"}
    if task_name in NO_MODEL_TASKS:
        return {"task": task_name, "provider": "", "model": "", "action": "no_model"}
    if not text:
        return {"task": task_name, "provider": "", "model": "", "action": "show"}
    parts = text.split(None, 1)
    provider = normalize_task_provider(parts[0])
    if not provider:
        return {"task": task_name, "provider": parts[0].strip().lower(), "model": "", "action": "unknown_provider"}
    rest = parts[1].strip() if len(parts) == 2 else ""
    if not rest:
        return {"task": task_name, "provider": provider, "model": "", "action": "missing"}
    if rest.lower() == "reset":
        return {"task": task_name, "provider": provider, "model": "", "action": "reset"}
    return {"task": task_name, "provider": provider, "model": rest, "action": "set"}


def parse_model_command(args):
    from station.prototypes.hermes.catalog import chat_provider_name

    text = (args or "").strip()
    if not text:
        return {"task": "", "provider": "", "model": "", "action": "list_current", "chat_model": ""}
    first = text.split(None, 1)[0].strip().lower()
    if first in TASKS:
        rest = text.split(None, 1)[1] if " " in text else ""
        parsed = parse_task_model_command(first, rest)
        parsed["chat_model"] = ""
        return parsed
    provider = chat_provider_name(first)
    if provider:
        rest = text.split(None, 1)[1].strip() if " " in text else ""
        if not rest:
            return {"task": "", "provider": provider, "model": "", "action": "list_provider", "chat_model": ""}
        return {"task": "", "provider": provider, "model": rest, "action": "set_provider_model", "chat_model": rest}
    return {"task": "", "provider": "", "model": "", "action": "chat_name", "chat_model": text}


def parse_key_command(args):
    text = (args or "").strip()
    if not text:
        return {"provider": "", "key": "", "slot": "", "inferred": False, "error": "missing"}
    parts = text.split(None, 1)
    provider = parts[0].strip().lower()
    if provider in {"nous", "nous-portal"}:
        return {"provider": provider, "key": parts[1].strip() if len(parts) == 2 else "", "slot": "", "inferred": False, "error": "oauth"}
    slot = slot_for_key_provider(provider)
    if slot:
        key = parts[1].strip() if len(parts) == 2 else ""
        if key:
            return {"provider": provider, "key": key, "slot": slot, "inferred": False, "error": ""}
        return {"provider": provider, "key": "", "slot": slot, "inferred": False, "error": "missing"}
    slot = infer_key_slot_from_prefix(text)
    if slot:
        return {"provider": SLOT_CHAT_PROVIDERS.get(slot, ""), "key": text, "slot": slot, "inferred": True, "error": ""}
    return {"provider": "", "key": text, "slot": "", "inferred": False, "error": "need_provider"}


def list_oauth_providers(storage_dir):
    path = hermes_home_path(storage_dir) / "auth.json"
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    data = ext_dict("hermes auth", data) if type(data) is dict else {}
    providers = data.get("providers")
    if type(providers) is not dict:
        return []
    found = []
    for name in DEVICE_CODE_PROVIDERS:
        entry = providers.get(name)
        if entry:
            found.append(name)
    return found


def _auth_active_provider(storage_dir):
    path = hermes_home_path(storage_dir) / "auth.json"
    if not path.is_file():
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    if type(data) is not dict:
        return ""
    return ext_str("hermes auth active_provider", data.get("active_provider")).strip()


def _config_provider_model(storage_dir):
    path = hermes_home_path(storage_dir) / "config.yaml"
    if not path.is_file():
        return "", ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "", ""
    if type(data) is not dict:
        return "", ""
    model = data.get("model")
    if type(model) is not dict:
        return "", ""
    return (
        ext_str("hermes config model.provider", model.get("provider")).strip(),
        ext_str("hermes config model.default", model.get("default")).strip(),
    )


def stored_keys(keys):
    found = []
    mapping = keys if type(keys) is dict else {}
    for slot in KEY_CHAT_PROVIDERS:
        value = mapping.get(slot)
        if type(value) is str and value.strip():
            found.append(slot)
    return found


def _capability_family(cred):
    provider = (cred.get("chat_provider") or cred.get("provider") or "").strip().lower()
    if provider in {"xai", "xai-oauth", "grok", "grok-oauth"}:
        return "xai"
    if provider in {"openai-codex"}:
        return "openai-codex"
    if provider in {"openai"}:
        return "openai"
    if provider == "nous":
        return "nous"
    if provider == "minimax-oauth":
        return "minimax-oauth"
    if provider == "minimax":
        return "minimax"
    if provider in {"custom", "local"}:
        return "local"
    return provider


def capability_cache_path(storage_dir):
    return Path(storage_dir).resolve() / CAPABILITY_CACHE_NAME


def load_capability_cache(storage_dir):
    path = capability_cache_path(storage_dir)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if type(data) is dict else {}


def _cache_key(provider, model):
    return "%s:%s" % ((provider or "").strip().lower(), (model or "").strip())


def minimax_m3_or_later(model):
    text = (model or "").strip()
    if not text:
        return True
    match = _MINIMAX_MAJOR.search(text.replace(" ", ""))
    if match is None:
        return False
    return int(match.group(1)) >= 3


def _name_sees_images(model):
    text = (model or "").strip()
    if not text:
        return None
    if _VISION_NAME.search(text):
        return True
    lowered = text.lower()
    if "minimax-m2" in lowered or lowered.endswith("-text") or "instruct-text" in lowered:
        return False
    return None


def _cached_flag(storage_dir, provider, model, field):
    if not storage_dir or not provider or not model:
        return None
    entry = load_capability_cache(storage_dir).get(_cache_key(provider, model))
    if type(entry) is not dict:
        return None
    value = entry.get(field)
    if value is True or value is False:
        return value
    return None


def _lookup_provider_name(cred):
    family = _capability_family(cred)
    if family == "xai":
        return "xai-oauth" if cred.get("kind") == "oauth" else "xai"
    if family == "openai-codex":
        return "openai-codex"
    if family == "openai":
        return "openai"
    if family == "nous":
        return "nous"
    if family == "minimax-oauth":
        return "minimax-oauth"
    if family == "minimax":
        return "minimax"
    if family == "local":
        return "custom"
    return (cred.get("chat_provider") or cred.get("provider") or "").strip()


def cred_sees_images(cred, storage_dir=""):
    family = _capability_family(cred)
    model = (cred.get("model") or "").strip()
    if family in {"xai", "openai-codex", "openai"}:
        return True
    if family in {"minimax", "minimax-oauth"}:
        return minimax_m3_or_later(model)
    if family not in {"nous", "local"}:
        return False
    cached = _cached_flag(storage_dir, _lookup_provider_name(cred), model, "vision")
    if cached is not None:
        return cached
    named = _name_sees_images(model)
    if named is not None:
        return named
    return False


def cred_takes_video(cred, storage_dir=""):
    family = _capability_family(cred)
    model = (cred.get("model") or "").strip()
    if family == "local":
        return False
    if family in {"minimax", "minimax-oauth"}:
        return minimax_m3_or_later(model)
    if family not in {"xai", "openai-codex", "openai", "nous"}:
        return False
    cached = _cached_flag(storage_dir, _lookup_provider_name(cred), model, "video")
    if cached is not None:
        return cached
    if family == "nous":
        return cred_sees_images(cred, storage_dir)
    named = _name_sees_images(model)
    if named is False:
        return False
    return True


def supports_task(cred, task, *, storage_dir=""):
    checked = cred_with_task_model(cred, task, storage_dir) if task in {"vision", "video_understand"} else cred
    family = _capability_family(checked)
    if task == "chat":
        return True
    if task == "vision":
        return cred_sees_images(checked, storage_dir)
    if task == "stt":
        return family in {"xai", "openai-codex", "openai", "nous"}
    if task == "tts":
        return family in {"xai", "openai-codex", "openai", "nous", "minimax"}
    if task == "image_gen":
        return family in {"xai", "openai-codex", "openai", "nous"}
    if task == "web_search":
        return family in {"xai", "openai-codex", "nous"}
    if task == "web_extract":
        return family == "nous"
    if task == "x_search":
        return family == "xai"
    if task == "video_understand":
        return cred_takes_video(checked, storage_dir)
    if task == "video_gen":
        return family in {"xai", "nous"}
    if task == "live_voice":
        return family in {"xai", "openai-codex", "openai", "nous"}
    return False


def _hermes_lookup(provider, model, *, hermes_python, hermes_root, hermes_home):
    if not provider or not model or not hermes_python or not hermes_root:
        return None
    root = Path(hermes_root)
    if not root.is_dir():
        return None
    env = os.environ.copy()
    env["HERMES_HOME"] = str(hermes_home)
    env["HERMES_PYTHON_SRC_ROOT"] = str(root)
    env["PYTHONPATH"] = str(root)
    script = Path(__file__).resolve().parent / "capability_runtime.py"
    try:
        proc = subprocess.run(
            [str(hermes_python), str(script), "lookup"],
            cwd=str(root),
            env=env,
            input=json.dumps({"provider": provider, "model": model}),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return None
    try:
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
    except json.JSONDecodeError:
        return None
    return payload if type(payload) is dict else None


def _hermes_lookup_retry(provider, model, *, hermes_python, hermes_root, hermes_home):
    payload = None
    for attempt in range(3):
        payload = _hermes_lookup(
            provider,
            model,
            hermes_python=hermes_python,
            hermes_root=hermes_root,
            hermes_home=hermes_home,
        )
        if payload is not None and (payload.get("vision") is True or payload.get("vision") is False):
            return payload
        if attempt < 2:
            time.sleep(0.4)
    return payload


def refresh_model_capabilities(storage_dir, *, keys=None, hermes_python="", hermes_root="", chat_provider="", chat_model=""):
    cache = load_capability_cache(storage_dir)
    home = hermes_home_path(storage_dir)
    changed = False
    creds = collect_credentials(
        storage_dir,
        keys=keys,
        chat_provider=chat_provider,
        chat_model=chat_model,
        storage_dir_for_caps=False,
    )
    if chat_provider in {"custom", "local"} or (chat_model and not creds):
        creds.append({
            "kind": "local",
            "provider": "custom",
            "chat_provider": "custom",
            "model": chat_model,
        })
    for cred in creds:
        family = _capability_family(cred)
        if family not in {"nous", "local", "xai", "openai-codex", "openai"}:
            continue
        provider = _lookup_provider_name(cred)
        models = [(cred.get("model") or "").strip()]
        for task in ("vision", "video_understand"):
            pin = pinned_model_for_cred(storage_dir, task, cred)
            if pin and pin not in models:
                models.append(pin)
        for model in models:
            if not provider or not model:
                continue
            key = _cache_key(provider, model)
            cached = cache.get(key)
            if type(cached) is dict and (cached.get("vision") is True or cached.get("vision") is False):
                continue
            payload = _hermes_lookup_retry(
                provider,
                model,
                hermes_python=hermes_python,
                hermes_root=hermes_root,
                hermes_home=home,
            )
            if payload is None:
                continue
            if payload.get("vision") is not True and payload.get("vision") is not False:
                continue
            cache[key] = {
                "vision": payload.get("vision"),
                "video": payload.get("video"),
            }
            changed = True
    if changed:
        write_atomic(str(capability_cache_path(storage_dir)), json.dumps(cache, indent=2) + "\n")
    return cache


def stt_provider_name(cred):
    family = _capability_family(cred)
    if family == "xai":
        return "xai"
    if family in {"openai-codex", "openai"}:
        return "openai"
    if family == "nous":
        return "nous"
    return ""


def tts_provider_name(cred):
    family = _capability_family(cred)
    if family == "xai":
        return "xai"
    if family in {"openai-codex", "openai"}:
        return "openai"
    if family == "nous":
        return "nous"
    if family == "minimax":
        return "minimax"
    return ""


def vision_provider_name(cred):
    family = _capability_family(cred)
    if family == "xai":
        return "xai-oauth" if cred.get("kind") == "oauth" else "xai"
    if family == "openai-codex":
        return "openai-codex"
    if family == "openai":
        return "openai"
    if family == "nous":
        return "nous"
    if family in {"minimax-oauth", "minimax"}:
        return "minimax" if family == "minimax" else "minimax-oauth"
    return ""


def image_provider_name(cred):
    family = _capability_family(cred)
    if family == "xai":
        return "xai"
    if family == "openai-codex":
        return "openai-codex"
    if family == "openai":
        return "openai"
    if family == "nous":
        return "nous"
    return ""


def web_search_backend(cred):
    family = _capability_family(cred)
    if family == "xai":
        return "xai"
    if family == "openai-codex":
        return "openai-native"
    if family == "nous":
        return "nous"
    return ""


def web_extract_backend(cred):
    if _capability_family(cred) == "nous":
        return "nous"
    return ""


def x_search_provider_name(cred):
    if _capability_family(cred) != "xai":
        return ""
    if cred.get("kind") == "oauth":
        return "xai-oauth"
    return "xai"


def video_provider_name(cred):
    family = _capability_family(cred)
    if family == "xai":
        return "xai"
    if family == "nous":
        return "nous"
    return ""


def live_voice_mode(cred):
    family = _capability_family(cred)
    if family == "xai":
        return "grok-live"
    if family in {"openai-codex", "openai", "nous"}:
        return "gpt-live"
    return ""


def _resolved_model(provider, stored_model, *, config_provider, config_model, chat_provider, chat_model):
    if stored_model:
        return stored_model
    provider_name = (provider or "").strip().lower()
    if chat_model and provider_name and provider_name in {
        (chat_provider or "").strip().lower(),
        (config_provider or "").strip().lower(),
    }:
        return chat_model
    if config_model and provider_name and provider_name == (config_provider or "").strip().lower():
        return config_model
    return PROVIDER_DEFAULT_MODELS.get(provider_name, "")


def collect_credentials(storage_dir, *, keys=None, chat_provider="", chat_model="", storage_dir_for_caps=True):
    saves = load_saves(storage_dir)
    config_provider, config_model = _config_provider_model(storage_dir)
    if chat_provider:
        config_provider = chat_provider
    if chat_model:
        config_model = chat_model
    active = _auth_active_provider(storage_dir)
    creds = []
    caps_dir = storage_dir if storage_dir_for_caps else ""
    for provider in list_oauth_providers(storage_dir):
        cred_id = oauth_cred_id(provider)
        saved_at = saves.get(cred_id, 0.0)
        if not saved_at:
            if provider == config_provider or provider == active:
                saved_at = 1.0
        chat = OAUTH_CHAT_PROVIDERS.get(provider, provider)
        stored = config_model if provider == config_provider or chat == config_provider else ""
        cred = {
            "id": cred_id,
            "kind": "oauth",
            "provider": provider,
            "chat_provider": chat,
            "slot": "",
            "model": _resolved_model(
                chat,
                stored,
                config_provider=config_provider,
                config_model=config_model,
                chat_provider=chat_provider,
                chat_model=chat_model,
            ),
            "saved_at": saved_at,
        }
        chat_pin = pinned_model_for_cred(storage_dir, "chat", cred)
        if chat_pin:
            cred["model"] = chat_pin
        cred["sees_images"] = cred_sees_images(cred, caps_dir)
        cred["takes_video"] = cred_takes_video(cred, caps_dir)
        creds.append(cred)
    for slot in stored_keys(keys):
        cred_id = key_cred_id(slot)
        chat = KEY_CHAT_PROVIDERS[slot]
        stored = config_model if chat == config_provider else ""
        cred = {
            "id": cred_id,
            "kind": "key",
            "provider": chat,
            "chat_provider": chat,
            "slot": slot,
            "model": _resolved_model(
                chat,
                stored,
                config_provider=config_provider,
                config_model=config_model,
                chat_provider=chat_provider,
                chat_model=chat_model,
            ),
            "saved_at": saves.get(cred_id, 0.0),
        }
        chat_pin = pinned_model_for_cred(storage_dir, "chat", cred)
        if chat_pin:
            cred["model"] = chat_pin
        cred["sees_images"] = cred_sees_images(cred, caps_dir)
        cred["takes_video"] = cred_takes_video(cred, caps_dir)
        creds.append(cred)
    creds.sort(key=lambda item: (item["saved_at"], item["id"]), reverse=True)
    return creds


def last_saved_credential(storage_dir, *, keys=None, chat_provider="", chat_model=""):
    creds = collect_credentials(storage_dir, keys=keys, chat_provider=chat_provider, chat_model=chat_model)
    return creds[0] if creds else None


def task_chain(storage_dir, task, *, keys=None, chat_provider="", chat_model=""):
    return [
        cred
        for cred in collect_credentials(storage_dir, keys=keys, chat_provider=chat_provider, chat_model=chat_model)
        if supports_task(cred, task, storage_dir=storage_dir)
    ]


def first_for_task(storage_dir, task, *, keys=None, chat_provider="", chat_model=""):
    chain = task_chain(storage_dir, task, keys=keys, chat_provider=chat_provider, chat_model=chat_model)
    return chain[0] if chain else None


def has_x_search_credential(storage_dir, *, keys=None):
    return first_for_task(storage_dir, "x_search", keys=keys) is not None


def fallback_chat_providers(storage_dir, *, keys=None, primary_provider="", chat_provider="", chat_model=""):
    primary = (primary_provider or "").strip()
    out = []
    seen = {primary} if primary else set()
    for cred in task_chain(storage_dir, "chat", keys=keys, chat_provider=chat_provider, chat_model=chat_model):
        provider = cred["chat_provider"]
        if provider in seen:
            continue
        seen.add(provider)
        item = {"provider": provider}
        if cred.get("model"):
            item["model"] = cred["model"]
        out.append(item)
    return out


def _unique_names(storage_dir, task, mapper, *, keys=None, chat_provider="", chat_model=""):
    names = []
    for cred in task_chain(storage_dir, task, keys=keys, chat_provider=chat_provider, chat_model=chat_model):
        name = mapper(cred)
        if name and name not in names:
            names.append(name)
    return names


def task_provider_names(storage_dir, task, *, keys=None, chat_provider="", chat_model=""):
    mapper = {
        "stt": stt_provider_name,
        "tts": tts_provider_name,
        "vision": vision_provider_name,
        "image_gen": image_provider_name,
        "web_search": web_search_backend,
        "web_extract": web_extract_backend,
        "x_search": x_search_provider_name,
        "video_understand": vision_provider_name,
        "video_gen": video_provider_name,
        "live_voice": live_voice_mode,
    }.get(task)
    if mapper is None:
        return []
    return _unique_names(storage_dir, task, mapper, keys=keys, chat_provider=chat_provider, chat_model=chat_model)


def live_voice_attempts(storage_dir, *, keys=None):
    attempts = []
    seen = set()
    for cred in task_chain(storage_dir, "live_voice", keys=keys):
        engine = live_voice_mode(cred)
        if not engine:
            continue
        key = (engine, cred["id"])
        if key in seen:
            continue
        seen.add(key)
        item = {
            "engine": engine,
            "cred_id": cred["id"],
            "kind": cred.get("kind") or "",
            "provider": cred.get("chat_provider") or cred.get("provider") or "",
        }
        pin = pinned_model_for_cred(storage_dir, "live_voice", cred)
        if pin:
            item["model"] = pin
        attempts.append(item)
    return attempts


def _task_mapper(task):
    return {
        "stt": stt_provider_name,
        "tts": tts_provider_name,
        "vision": vision_provider_name,
        "image_gen": image_provider_name,
        "web_search": web_search_backend,
        "web_extract": web_extract_backend,
        "x_search": x_search_provider_name,
        "video_understand": vision_provider_name,
        "video_gen": video_provider_name,
        "live_voice": live_voice_mode,
        "chat": lambda cred: cred.get("chat_provider") or cred.get("provider") or "",
    }.get(task)


def task_model_map(storage_dir, task, *, keys=None, chat_provider="", chat_model=""):
    mapper = _task_mapper(task)
    models = {}
    if mapper is None:
        return models
    for cred in task_chain(storage_dir, task, keys=keys, chat_provider=chat_provider, chat_model=chat_model):
        name = mapper(cred)
        pin = pinned_model_for_cred(storage_dir, task, cred)
        if name and pin and name not in models:
            models[name] = pin
        pin_provider = pin_provider_for_cred(cred)
        if pin_provider and pin and pin_provider not in models:
            models[pin_provider] = pin
    return models


def _pin_for_backend(storage_dir, task, backend, mapper, *, keys=None, chat_provider="", chat_model=""):
    if not backend:
        return ""
    for cred in task_chain(storage_dir, task, keys=keys, chat_provider=chat_provider, chat_model=chat_model):
        if mapper(cred) == backend:
            return pinned_model_for_cred(storage_dir, task, cred)
    return pinned_model(storage_dir, task, backend)


def _write_provider_model(section, provider, model, *, key="model"):
    if not provider or not model:
        return
    block = dict(section.get(provider) or {})
    block[key] = model
    section[provider] = block


def media_chain_payload(storage_dir, *, keys=None, video=False, live=False, chat_provider="", chat_model=""):
    payload = {
        "vision": task_provider_names(storage_dir, "vision", keys=keys, chat_provider=chat_provider, chat_model=chat_model),
        "web_search": task_provider_names(storage_dir, "web_search", keys=keys),
        "web_extract": task_provider_names(storage_dir, "web_extract", keys=keys),
        "x_search": task_provider_names(storage_dir, "x_search", keys=keys),
        "image_gen": task_provider_names(storage_dir, "image_gen", keys=keys),
        "tts": speech_providers(storage_dir, "tts", keys=keys),
        "video_understand": task_provider_names(
            storage_dir, "video_understand", keys=keys, chat_provider=chat_provider, chat_model=chat_model
        ) if video else [],
        "video_gen": task_provider_names(storage_dir, "video_gen", keys=keys) if video else [],
        "live_voice": [item["engine"] for item in live_voice_attempts(storage_dir, keys=keys)] if live else [],
        "live_attempts": live_voice_attempts(storage_dir, keys=keys) if live else [],
        "models": {
            "vision": task_model_map(storage_dir, "vision", keys=keys, chat_provider=chat_provider, chat_model=chat_model),
            "video_understand": task_model_map(
                storage_dir, "video_understand", keys=keys, chat_provider=chat_provider, chat_model=chat_model
            ) if video else {},
            "image_gen": task_model_map(storage_dir, "image_gen", keys=keys),
            "video_gen": task_model_map(storage_dir, "video_gen", keys=keys) if video else {},
            "stt": task_model_map(storage_dir, "stt", keys=keys),
            "tts": task_model_map(storage_dir, "tts", keys=keys),
            "live_voice": task_model_map(storage_dir, "live_voice", keys=keys) if live else {},
            "chat": task_model_map(storage_dir, "chat", keys=keys, chat_provider=chat_provider, chat_model=chat_model),
        },
    }
    if not payload["web_search"] or payload["web_search"][-1] != "":
        payload["web_search"] = list(payload["web_search"]) + [""]
    if not payload["web_extract"] or payload["web_extract"][-1] != "":
        payload["web_extract"] = list(payload["web_extract"]) + [""]
    return payload


def write_media_chain(hermes_home, storage_dir, *, keys=None, video=False, live=False, chat_provider="", chat_model=""):
    path = Path(hermes_home) / "media_chain.json"
    write_atomic(
        str(path),
        json.dumps(
            media_chain_payload(
                storage_dir,
                keys=keys,
                video=video,
                live=live,
                chat_provider=chat_provider,
                chat_model=chat_model,
            ),
            indent=2,
        ) + "\n",
    )
    return path


def chat_sees_images(storage_dir, *, keys=None, local_chat=False, chat_provider="", chat_model=""):
    last = last_saved_credential(storage_dir, keys=keys, chat_provider=chat_provider, chat_model=chat_model)
    if last is not None:
        return cred_sees_images(last, storage_dir)
    if local_chat:
        cred = {
            "kind": "local",
            "provider": "custom",
            "chat_provider": "custom",
            "model": chat_model,
        }
        return cred_sees_images(cred, storage_dir)
    return True


def media_config(storage_dir, *, keys=None, video=False, live=False, local_chat=False, chat_provider="", chat_model=""):
    stt_names = speech_providers(storage_dir, "stt", keys=keys)
    tts_names = speech_providers(storage_dir, "tts", keys=keys)
    vision_names = task_provider_names(
        storage_dir, "vision", keys=keys, chat_provider=chat_provider, chat_model=chat_model
    )
    image_names = image_providers(storage_dir, keys=keys)
    search_names = task_provider_names(storage_dir, "web_search", keys=keys)
    extract_names = task_provider_names(storage_dir, "web_extract", keys=keys)
    xsearch_names = task_provider_names(storage_dir, "x_search", keys=keys)
    video_names = task_provider_names(storage_dir, "video_gen", keys=keys) if video else []
    live_attempts = live_voice_attempts(storage_dir, keys=keys) if live else []
    last = last_saved_credential(storage_dir, keys=keys, chat_provider=chat_provider, chat_model=chat_model)
    sees = chat_sees_images(
        storage_dir,
        keys=keys,
        local_chat=local_chat,
        chat_provider=chat_provider,
        chat_model=chat_model,
    )
    config = {
        "agent": {
            "image_input_mode": "native" if sees else "text",
            "video_input_mode": "native" if (video and last is not None and cred_takes_video(last, storage_dir)) else "text",
        },
        "stt": {
            "enabled": True,
            "provider": stt_names[0] if stt_names else "local",
            "fallback_providers": stt_names[1:],
        },
        "tts": {
            "provider": tts_names[0] if tts_names else "edge",
            "fallback_providers": tts_names[1:],
        },
        "voice": {
            "voice_chat_mode": live_attempts[0]["engine"] if live_attempts else "chained",
            "live_fallback": [item["engine"] for item in live_attempts[1:]],
        },
        "web": {},
        "fallback_providers": fallback_chat_providers(
            storage_dir,
            keys=keys,
            primary_provider=(last or {}).get("chat_provider") or "",
            chat_provider=chat_provider,
            chat_model=chat_model,
        ),
    }
    if vision_names:
        vision_cfg = {
            "provider": vision_names[0],
            "fallback_providers": vision_names[1:],
        }
        vision_model = _pin_for_backend(
            storage_dir,
            "vision",
            vision_names[0],
            vision_provider_name,
            keys=keys,
            chat_provider=chat_provider,
            chat_model=chat_model,
        )
        if vision_model:
            vision_cfg["model"] = vision_model
        config["auxiliary"] = {"vision": vision_cfg}
    if image_names:
        image_cfg = {
            "provider": image_names[0],
            "fallback_providers": image_names[1:],
        }
        image_model = _pin_for_backend(storage_dir, "image_gen", image_names[0], image_provider_name, keys=keys)
        if image_model:
            image_cfg["model"] = image_model
            _write_provider_model(image_cfg, image_names[0], image_model)
        config["image_gen"] = image_cfg
    if search_names:
        config["web"]["search_backend"] = search_names[0]
        config["web"]["search_fallbacks"] = search_names[1:]
    if extract_names:
        config["web"]["extract_backend"] = extract_names[0]
        config["web"]["extract_fallbacks"] = extract_names[1:]
    if xsearch_names:
        config["x_search"] = {
            "provider": xsearch_names[0],
            "fallback_providers": xsearch_names[1:],
        }
    if video and video_names:
        video_cfg = {
            "provider": video_names[0],
            "fallback_providers": video_names[1:],
        }
        video_model = _pin_for_backend(storage_dir, "video_gen", video_names[0], video_provider_name, keys=keys)
        if video_model:
            video_cfg["model"] = video_model
        config["video_gen"] = video_cfg
    for name in stt_names:
        if name in {"local", "edge"}:
            continue
        stt_model = _pin_for_backend(storage_dir, "stt", name, stt_provider_name, keys=keys)
        if stt_model:
            _write_provider_model(config["stt"], name, stt_model)
            if name == "nous":
                _write_provider_model(config["stt"], "openai", stt_model)
    for name in tts_names:
        if name in {"local", "edge"}:
            continue
        tts_model = _pin_for_backend(storage_dir, "tts", name, tts_provider_name, keys=keys)
        if tts_model:
            key = "voice_id" if name == "xai" else "model"
            _write_provider_model(config["tts"], name, tts_model, key=key)
            if name == "nous":
                _write_provider_model(config["tts"], "openai", tts_model)
    if live_attempts:
        live_model = live_attempts[0].get("model") or ""
        if live_model:
            engine = live_attempts[0].get("engine") or ""
            section = "grok_live" if engine == "grok-live" else "gpt_live"
            live_block = dict(config["voice"].get(section) or {})
            live_block["model"] = live_model
            config["voice"][section] = live_block
    return config


def speech_providers(storage_dir, task, *, keys=None):
    names = []
    mapper = stt_provider_name if task == "stt" else tts_provider_name
    for cred in task_chain(storage_dir, task, keys=keys):
        name = mapper(cred)
        if name and name not in names:
            names.append(name)
    names.append("local" if task == "stt" else "edge")
    return names


def speech_attempts(storage_dir, task, *, keys=None):
    attempts = []
    mapper = stt_provider_name if task == "stt" else tts_provider_name
    seen = set()
    for cred in task_chain(storage_dir, task, keys=keys):
        name = mapper(cred)
        if not name or name in seen:
            continue
        seen.add(name)
        item = {"provider": name}
        pin = pinned_model_for_cred(storage_dir, task, cred)
        if pin:
            item["model"] = pin
        attempts.append(item)
    attempts.append({"provider": "local" if task == "stt" else "edge"})
    return attempts


def image_providers(storage_dir, *, keys=None):
    names = []
    for cred in task_chain(storage_dir, "image_gen", keys=keys):
        name = image_provider_name(cred)
        if name and name not in names:
            names.append(name)
    return names


def image_attempts(storage_dir, *, keys=None):
    attempts = []
    seen = set()
    for cred in task_chain(storage_dir, "image_gen", keys=keys):
        name = image_provider_name(cred)
        if not name or name in seen:
            continue
        seen.add(name)
        item = {"provider": name}
        pin = pinned_model_for_cred(storage_dir, "image_gen", cred)
        if pin:
            item["model"] = pin
        attempts.append(item)
    return attempts


def toolsets_for(*, base, storage_dir, keys=None, video=False, disabled=None):
    names = [name for name in base if name]
    disabled_set = {item.strip().lower() for item in (disabled or []) if item and item.strip()}
    disabled_set.discard("vision")
    if video:
        disabled_set.discard("video")
        disabled_set.discard("video_gen")
    else:
        disabled_set.update({"video", "video_gen"})
    if "vision" not in names:
        names.append("vision")
    if "image_gen" not in names and "image_gen" not in disabled_set:
        names.append("image_gen")
    if "tts" not in names and "tts" not in disabled_set:
        names.append("tts")
    if has_x_search_credential(storage_dir, keys=keys) and "x_search" not in names:
        names.append("x_search")
    if video:
        for name in ("video", "video_gen"):
            if name not in names:
                names.append(name)
    out = []
    seen = set()
    for name in names:
        key = name.strip().lower()
        if not key or key in seen or key in disabled_set:
            continue
        seen.add(key)
        out.append(name)
    return out
