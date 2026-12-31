"""Station chat tool. The handler calls back into the Station process."""

import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_CONFIG_LOCK = threading.Lock()

_TOOL_TASKS = {
    "vision_analyze": "vision",
    "video_analyze": "video_understand",
    "web_search": "web_search",
    "web_extract": "web_extract",
    "x_search": "x_search",
    "image_generate": "image_gen",
    "text_to_speech": "tts",
    "video_generate": "video_gen",
    "xai_video_edit": "video_gen",
    "xai_video_extend": "video_gen",
}

_RETRY_MARKERS = (
    "401",
    "403",
    "unauthorized",
    "forbidden",
    "quota",
    "rate limit",
    "rate_limit",
    "payment",
    "insufficient",
    "invalid api key",
    "invalid_api_key",
    "authentication",
    "billing",
    "credits",
    "no credential",
    "not configured",
    "missing api",
    "api key",
)


def _open(request, timeout):
    host = (urllib.parse.urlparse(request.full_url).hostname or "").lower().strip("[]")
    if host in _LOOPBACK_HOSTS:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(request, timeout=timeout)
    return urllib.request.urlopen(request, timeout=timeout)


_SCHEMA = {
    "name": "send_message",
    "description": (
        "Send text and optional files into a started chat. "
        "Use it to tell a user about progress or anything worth noticing, including the user who started this turn and other users. "
        "Do not use this for that user's only or final reply; that must be a normal assistant message with no tool calls, which ends the turn. "
        "user_id must be a sender user_id from that chat. "
        "files are Station file_ids or local paths. "
        "Cannot start a chat."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "acct_id": {"type": "string"},
            "chat_id": {"type": "string"},
            "user_id": {"type": "string"},
            "text": {"type": "string"},
            "files": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["acct_id", "chat_id", "user_id", "text"],
    },
}


def _send_message(args, **_kwargs):
    if type(args) is str:
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            return json.dumps({"ok": False, "error": "send_message arguments are not JSON"})
    if type(args) is not dict:
        args = {}
    url = (os.environ.get("STATION_SEND_URL") or "").strip()
    token = (os.environ.get("STATION_SEND_TOKEN") or "").strip()
    model_id = (os.environ.get("STATION_MODEL_ID") or "").strip()
    if not url or not token or not model_id:
        return json.dumps({"ok": False, "error": "send_message is not connected to Station"})
    files = args.get("files")
    if files is None:
        files = []
    if type(files) is not list:
        return json.dumps({"ok": False, "error": "files must be a list"})
    body = {
        "model_id": model_id,
        "acct_id": args.get("acct_id") or "",
        "chat_id": args.get("chat_id") or "",
        "user_id": args.get("user_id") or "",
        "text": args.get("text") or "",
        "files": files,
    }
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Station-Send-Token": token,
        },
        method="POST",
    )
    try:
        with _open(request, 60) as response:
            return response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace").strip()
        return detail or json.dumps({"ok": False, "error": "send_message failed"})
    except (OSError, urllib.error.URLError) as exc:
        return json.dumps({"ok": False, "error": str(exc)})


def _hermes_home():
    home = (os.environ.get("HERMES_HOME") or "").strip()
    return Path(home) if home else None


def _load_json(path):
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if type(data) is dict else {}


def _save_json(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _chain_for(task):
    home = _hermes_home()
    payload = _load_json(home / "media_chain.json" if home else None)
    names = payload.get(task)
    if type(names) is not list:
        return []
    return [item.strip() if type(item) is str else "" for item in names]


def _model_for(task, provider):
    home = _hermes_home()
    payload = _load_json(home / "media_chain.json" if home else None)
    models = payload.get("models")
    if type(models) is not dict:
        return ""
    task_models = models.get(task)
    if type(task_models) is not dict:
        return ""
    value = task_models.get(provider)
    return value.strip() if type(value) is str else ""


def _result_text(result):
    if result is None:
        return ""
    if type(result) is dict:
        return json.dumps(result, ensure_ascii=False)
    return str(result)


def _parsed_result(result):
    if type(result) is dict:
        return result
    if type(result) is str:
        text = result.strip()
        if text.startswith("{") or text.startswith("["):
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                return None
            return data if type(data) is dict else None
    return None


def _retryable(result):
    parsed = _parsed_result(result)
    if type(parsed) is dict:
        if parsed.get("success") is True:
            return False
        if parsed.get("ok") is True and not parsed.get("error"):
            return False
        if parsed.get("success") is False or parsed.get("ok") is False or parsed.get("error"):
            text = _result_text(parsed).lower()
            return (not text) or any(marker in text for marker in _RETRY_MARKERS)
    text = _result_text(result).lower()
    if not text:
        return True
    if any(marker in text for marker in ("success\": true", '"success": true')):
        return False
    return any(marker in text for marker in _RETRY_MARKERS)


def _set_or_clear(section, key, value):
    if value:
        section[key] = value
    else:
        section.pop(key, None)


def _apply_provider(task, provider):
    home = _hermes_home()
    if home is None:
        return
    path = home / "config.yaml"
    config = _load_json(path)
    model = _model_for(task, provider)
    if task in {"vision", "video_understand"}:
        auxiliary = dict(config.get("auxiliary") or {})
        vision = dict(auxiliary.get("vision") or {})
        if provider:
            vision["provider"] = provider
        _set_or_clear(vision, "model", model)
        auxiliary["vision"] = vision
        config["auxiliary"] = auxiliary
    elif task == "web_search":
        web = dict(config.get("web") or {})
        if provider:
            web["search_backend"] = provider
        else:
            web.pop("search_backend", None)
        config["web"] = web
    elif task == "web_extract":
        web = dict(config.get("web") or {})
        if provider:
            web["extract_backend"] = provider
        else:
            web.pop("extract_backend", None)
        config["web"] = web
    elif task == "x_search":
        section = dict(config.get("x_search") or {})
        if provider:
            section["provider"] = provider
        config["x_search"] = section
    elif task == "image_gen":
        section = dict(config.get("image_gen") or {})
        if provider:
            section["provider"] = provider
            block = dict(section.get(provider) or {})
            _set_or_clear(block, "model", model)
            if block:
                section[provider] = block
            else:
                section.pop(provider, None)
        _set_or_clear(section, "model", model)
        config["image_gen"] = section
    elif task == "tts":
        section = dict(config.get("tts") or {})
        if provider:
            section["provider"] = provider
            block = dict(section.get(provider) or {})
            if provider == "xai":
                _set_or_clear(block, "voice_id", model)
            else:
                _set_or_clear(block, "model", model)
            if block:
                section[provider] = block
            else:
                section.pop(provider, None)
        config["tts"] = section
    elif task == "video_gen":
        section = dict(config.get("video_gen") or {})
        if provider:
            section["provider"] = provider
        _set_or_clear(section, "model", model)
        config["video_gen"] = section
    _save_json(path, config)


def _dispatch(tool_name, args, kwargs):
    from tools.registry import registry

    return registry.dispatch(tool_name, args if type(args) is dict else {}, **kwargs)


def _tool_execution(tool_name, args, next_call, **kwargs):
    task = _TOOL_TASKS.get(tool_name)
    if not task:
        return next_call()
    chain = _chain_for(task)
    if len(chain) <= 1:
        result = next_call()
        if len(chain) == 1 or not _retryable(result):
            return result
        return result
    last = None
    original = None
    home = _hermes_home()
    if home is not None:
        original = _load_json(home / "config.yaml")
    with _CONFIG_LOCK:
        try:
            for index, provider in enumerate(chain):
                _apply_provider(task, provider)
                if index == 0:
                    result = next_call()
                else:
                    result = _dispatch(tool_name, args, kwargs)
                last = result
                if not _retryable(result):
                    return result
            return last
        finally:
            if home is not None and original:
                _save_json(home / "config.yaml", original)


def _station_origin():
    home = _hermes_home()
    path = home / "cron" / "station_origin.json" if home else None
    data = _load_json(path)
    return data if type(data) is dict else {}


def _parse_station_target(ref):
    text = (ref or "").strip()
    if not text:
        origin = _station_origin()
        acct = (origin.get("acct_id") or "").strip()
        chat = (origin.get("chat_id") or "").strip()
        user = (origin.get("user_id") or "").strip()
        if acct and chat:
            return "%s/%s" % (acct, chat), user or None
        return None
    parts = [part for part in text.split("/") if part]
    if len(parts) < 2:
        return None
    chat_id = "%s/%s" % (parts[0], parts[1])
    thread = parts[2] if len(parts) > 2 else None
    return chat_id, thread


async def _station_standalone_send(pconfig, chat_id, message, thread_id=None, media_files=None, **_kwargs):
    origin = _station_origin()
    raw = (chat_id or "").strip()
    parsed = _parse_station_target(raw) if raw else _parse_station_target("")
    if parsed is None:
        return {"error": "station cron target needs acct_id/chat_id"}
    target, extra_user = parsed
    acct_id, _, rest = target.partition("/")
    user_id = (thread_id or extra_user or origin.get("user_id") or rest or "").strip()
    files = []
    if media_files:
        for item in media_files:
            if type(item) is str and item.strip():
                files.append(item.strip())
            elif type(item) is dict:
                path = (item.get("path") or item.get("file") or "").strip()
                if path:
                    files.append(path)
    try:
        return json.loads(_send_message({
            "acct_id": acct_id,
            "chat_id": rest,
            "user_id": user_id,
            "text": message or "",
            "files": files,
        }))
    except json.JSONDecodeError:
        return {"error": "station send_message returned non-JSON"}


class _StationCronAdapter:
    supports_async_delivery = True

    def __init__(self, config=None):
        self.config = config

    async def send(self, chat_id, message, **kwargs):
        return await _station_standalone_send(self.config, chat_id, message, **kwargs)


def _station_connected(_config=None):
    return bool((os.environ.get("STATION_SEND_URL") or "").strip())


def register(ctx) -> None:
    ctx.register_tool(
        name="send_message",
        toolset="station",
        schema=_SCHEMA,
        handler=_send_message,
        description=_SCHEMA["description"],
        emoji="💬",
    )
    ctx.register_middleware("tool_execution", _tool_execution)
    ctx.register_platform(
        name="station",
        label="Station",
        adapter_factory=_StationCronAdapter,
        check_fn=lambda: True,
        is_connected=_station_connected,
        standalone_sender_fn=_station_standalone_send,
        parse_target_ref_fn=_parse_station_target,
        cron_deliver_env_var="STATION_HOME_CHANNEL",
        emoji="📡",
    )
