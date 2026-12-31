import json
import urllib.request
from urllib.error import HTTPError, URLError

from station.prototypes.hermes.config import hermes_home_path

XAI_MODELS_URL = "https://api.x.ai/v1/models"
XAI_PROXY_MODELS_URL = "https://cli-chat-proxy.grok.com/v1/models"
OPENAI_MODELS_URL = "https://api.openai.com/v1/models"

_XAI = {"xai", "xai-oauth", "grok", "grok-oauth"}
_OAUTH_XAI = {"xai-oauth", "grok-oauth"}


def chat_provider_name(name):
    text = (name or "").strip().lower()
    if text in {"xai-oauth", "grok-oauth"}:
        return "xai-oauth"
    if text in {"xai", "grok"}:
        return "xai"
    if text in {"openai-codex", "codex", "chatgpt", "gpt"}:
        return "openai-codex"
    if text == "openai":
        return "openai"
    if text in {"nous", "minimax", "minimax-oauth"}:
        return "minimax-oauth" if text == "minimax-oauth" else text
    return ""


def keep_provider_family(requested, current):
    req = (requested or "").strip().lower()
    cur = (current or "").strip().lower()
    if req == "xai" and cur in _OAUTH_XAI:
        return cur
    if req == "minimax" and cur == "minimax-oauth":
        return cur
    return req or cur


def _auth_token(storage_dir):
    path = hermes_home_path(storage_dir) / "auth.json"
    if not path.is_file():
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    if type(data) is not dict:
        return ""
    pool = data.get("credential_pool")
    if type(pool) is dict:
        entries = pool.get("xai-oauth")
        if type(entries) is list:
            for entry in entries:
                if type(entry) is dict:
                    token = entry.get("access_token")
                    if type(token) is str and token.strip():
                        return token.strip()
    providers = data.get("providers")
    if type(providers) is dict:
        block = providers.get("xai-oauth")
        if type(block) is dict:
            tokens = block.get("tokens")
            if type(tokens) is dict:
                token = tokens.get("access_token")
                if type(token) is str and token.strip():
                    return token.strip()
    return ""


def _get_json(url, token):
    request = urllib.request.Request(
        url,
        headers={"Authorization": "Bearer %s" % token, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:180]
        raise RuntimeError("models API %s: %s" % (exc.code, detail or exc.reason)) from exc
    except URLError as exc:
        raise RuntimeError("models API unreachable: %s" % exc.reason) from exc
    try:
        body = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError("models API returned non-JSON") from exc
    return body


def _rows_from_xai(body):
    items = body.get("data") if type(body) is dict else None
    rows = []
    if type(items) is not list:
        return rows
    for item in items:
        if type(item) is not dict:
            continue
        model_id = item.get("id")
        if type(model_id) is not str or not model_id.strip():
            continue
        caps = item.get("capabilities") if type(item.get("capabilities")) is dict else {}
        raw_efforts = caps.get("reasoning_effort")
        efforts = []
        if type(raw_efforts) is list:
            for level in raw_efforts:
                if type(level) is str and level.strip():
                    efforts.append(level.strip())
        default = caps.get("default_reasoning_effort")
        rows.append({
            "id": model_id.strip(),
            "efforts": efforts,
            "default_effort": default.strip() if type(default) is str else "",
        })
    return rows


def _ids_only(body):
    return [row["id"] for row in _rows_from_xai(body)]


def load_provider_catalog(storage_dir, provider, api_key=""):
    name = (provider or "").strip().lower()
    if name in _XAI:
        return _xai_catalog(storage_dir, name, api_key)
    if name == "openai":
        return _openai_catalog(api_key)
    raise RuntimeError("no official models API for %s" % (name or "(none)"))


def _xai_catalog(storage_dir, provider, api_key):
    token = ""
    if provider in _OAUTH_XAI or not (api_key or "").strip():
        token = _auth_token(storage_dir)
    if provider not in _OAUTH_XAI and (api_key or "").strip():
        token = api_key.strip()
    if not token:
        raise RuntimeError("no xAI credential for %s" % provider)
    official = _rows_from_xai(_get_json(XAI_MODELS_URL, token))
    if not official:
        raise RuntimeError("xAI models API returned no models")
    if provider not in _OAUTH_XAI:
        return official
    try:
        allowed = _ids_only(_get_json(XAI_PROXY_MODELS_URL, token))
    except RuntimeError:
        return official
    if not allowed:
        return official
    by_id = {row["id"]: row for row in official}
    chosen = []
    for model_id in allowed:
        chosen.append(by_id.get(model_id) or {"id": model_id, "efforts": [], "default_effort": ""})
    return chosen


def _openai_catalog(api_key):
    token = (api_key or "").strip()
    if not token:
        raise RuntimeError("no OpenAI API key")
    body = _get_json(OPENAI_MODELS_URL, token)
    items = body.get("data") if type(body) is dict else None
    rows = []
    if type(items) is not list:
        return rows
    for item in items:
        if type(item) is not dict:
            continue
        model_id = item.get("id")
        if type(model_id) is str and model_id.strip():
            rows.append({"id": model_id.strip(), "efforts": [], "default_effort": ""})
    if not rows:
        raise RuntimeError("OpenAI models API returned no models")
    return rows


def find_model(rows, name):
    wanted = (name or "").strip().lower()
    for row in rows:
        if row["id"].lower() == wanted:
            return row
    return None
