import importlib.util
import json
import os
import sys

# Codex login imports hermes_bootstrap indirectly (Happy Eyeballs). That module
# re-execs this script under Hermes's managed interpreter with -I, which drops
# the venv and therefore ruamel. Importing it first runs activate_dependencies
# in the restarted process before any hermes_cli import, matching tui_gateway.
import hermes_bootstrap

hermes_bootstrap.harden_import_path()

_STATION_SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
_XAI_USAGE_PATH = os.path.join(_STATION_SRC, "station", "prototypes", "xai_usage.py")
_xai_usage_spec = importlib.util.spec_from_file_location("station_xai_usage", _XAI_USAGE_PATH)
_xai_usage = importlib.util.module_from_spec(_xai_usage_spec)
_xai_usage_spec.loader.exec_module(_xai_usage)
format_xai_usage_lines = _xai_usage.format_xai_usage_lines
xai_billing_exhausted = _xai_usage.xai_billing_exhausted
XAI_BILLING_URL = _xai_usage.XAI_BILLING_URL
XAI_SETTINGS_URL = _xai_usage.XAI_SETTINGS_URL


def _emit(payload):
    sys.__stdout__.write(json.dumps(payload) + "\n")
    sys.__stdout__.flush()


def _seconds(value, default):
    if type(value) is int and value > 0:
        return value
    if type(value) is str and value.isdigit():
        return int(value)
    return default


def _status(provider):
    from hermes_cli.auth import (
        get_codex_auth_status,
        get_minimax_oauth_auth_status,
        get_nous_auth_status,
        get_xai_oauth_auth_status,
    )
    readers = {
        "nous": get_nous_auth_status,
        "openai-codex": get_codex_auth_status,
        "minimax-oauth": get_minimax_oauth_auth_status,
        "xai-oauth": get_xai_oauth_auth_status,
    }
    reader = readers.get(provider)
    if reader is None:
        raise SystemExit("unsupported Hermes provider %s" % provider)
    state = reader()
    logged_in = False
    if type(state) is dict:
        logged_in = bool(state.get("logged_in"))
    _emit({"logged_in": logged_in})


def _clear(provider):
    from hermes_cli.auth import clear_provider_auth
    clear_provider_auth(provider)
    _emit({"cleared": True})


def _provider_default_model(provider):
    from hermes_cli.models import get_default_model_for_provider

    return (get_default_model_for_provider(provider) or "").strip()


def _login_nous():
    from hermes_cli.auth import _save_active_provider_state, _update_config_for_provider
    from hermes_cli.auth_nous import _nous_device_code_login

    shown = {"done": False}

    def on_verification(url, code):
        shown["done"] = True
        _emit({
            "user_code": code,
            "verification_uri": url,
            "verification_uri_complete": url,
            "expires_in": 900,
        })

    state = _nous_device_code_login(open_browser=False, on_verification=on_verification)
    if not shown["done"]:
        raise SystemExit("Nous login finished without a device code")
    _save_active_provider_state("nous", state)
    model = _provider_default_model("nous")
    _update_config_for_provider("nous", state["inference_base_url"], default_model=model or None)
    _emit({"model": model})


def _login_codex():
    from hermes_cli.auth import _save_codex_tokens, _update_config_for_provider, _utc_now_z
    from hermes_cli.auth_codex import (
        _codex_base_url,
        _codex_exchange_authorization_code,
        _codex_poll_authorization_code,
        _codex_request_device_code,
    )
    from hermes_cli.auth_constants import CODEX_OAUTH_CLIENT_ID

    issuer = "https://auth.openai.com"
    device = _codex_request_device_code(issuer, CODEX_OAUTH_CLIENT_ID)
    _emit({
        "user_code": device["user_code"],
        "verification_uri": "%s/codex/device" % issuer,
        "verification_uri_complete": "",
        "expires_in": _seconds(device.get("expires_in"), 900),
    })
    code = _codex_poll_authorization_code(
        issuer,
        device_auth_id=device["device_auth_id"],
        user_code=device["user_code"],
        poll_interval=device["interval"],
    )
    tokens = _codex_exchange_authorization_code(issuer, CODEX_OAUTH_CLIENT_ID, code)
    saved = {
        "access_token": tokens.get("access_token", ""),
        "refresh_token": tokens.get("refresh_token", ""),
    }
    base_url = _codex_base_url()
    _save_codex_tokens(saved, _utc_now_z())
    model = _provider_default_model("openai-codex")
    _update_config_for_provider("openai-codex", base_url, default_model=model or None)
    _emit({"model": model})


def _login_xai():
    import httpx

    from hermes_cli.auth import _update_config_for_provider, unsuppress_credential_source
    from hermes_cli.auth_xai import (
        _save_xai_oauth_tokens,
        _token_pair,
        _xai_oauth_discovery,
        _xai_oauth_inference_base_url,
        _xai_oauth_poll_device_token,
        _xai_oauth_request_device_code,
        _xai_tokens_from_payload,
    )

    discovery = _xai_oauth_discovery(20.0)
    with httpx.Client(timeout=httpx.Timeout(20.0), headers={"Accept": "application/json"}) as client:
        device = _xai_oauth_request_device_code(client)
        interval = int(device["interval"])
        uri = str(device.get("verification_uri_complete") or device["verification_uri"])
        _emit({
            "user_code": str(device["user_code"]),
            "verification_uri": str(device["verification_uri"]),
            "verification_uri_complete": uri,
            "expires_in": _seconds(device.get("expires_in"), 300),
        })
        payload = _xai_oauth_poll_device_token(
            client,
            token_endpoint=discovery["token_endpoint"],
            device_code=str(device["device_code"]),
            expires_in=int(device["expires_in"]),
            poll_interval=interval,
        )
    access_token, refresh_token = _token_pair(payload)
    tokens = _xai_tokens_from_payload(payload, access_token, refresh_token)
    base_url = _xai_oauth_inference_base_url()
    _save_xai_oauth_tokens(tokens, discovery=discovery, last_refresh=None, auth_mode="oauth_device_code")
    unsuppress_credential_source("xai-oauth", "device_code")
    model = _provider_default_model("xai-oauth")
    _update_config_for_provider("xai-oauth", base_url, default_model=model or None)
    _emit({"model": model})


def _login_minimax():
    import httpx

    from hermes_cli.auth import PROVIDER_REGISTRY, _update_config_for_provider
    from hermes_cli.auth_minimax import (
        _minimax_expiry_fields,
        _minimax_pkce_pair,
        _minimax_poll_token,
        _minimax_request_user_code,
        _minimax_save_auth_state,
    )
    from hermes_cli.auth_constants import MINIMAX_OAUTH_SCOPE

    pconfig = PROVIDER_REGISTRY["minimax-oauth"]
    portal_base_url = pconfig.portal_base_url
    inference_base_url = pconfig.inference_base_url
    verifier, challenge, state = _minimax_pkce_pair()
    with httpx.Client(timeout=httpx.Timeout(15.0), headers={"Accept": "application/json"}, follow_redirects=True) as client:
        code_data = _minimax_request_user_code(
            client,
            portal_base_url=portal_base_url,
            client_id=pconfig.client_id,
            code_challenge=challenge,
            state=state,
        )
        expired = _seconds(code_data.get("expired_in"), 900)
        if expired > 86400:
            expired = 900
        _emit({
            "user_code": str(code_data["user_code"]),
            "verification_uri": str(code_data["verification_uri"]),
            "verification_uri_complete": str(code_data.get("verification_uri_complete") or ""),
            "expires_in": expired,
        })
        interval_raw = code_data.get("interval")
        token_data = _minimax_poll_token(
            client,
            portal_base_url=portal_base_url,
            client_id=pconfig.client_id,
            user_code=str(code_data["user_code"]),
            code_verifier=verifier,
            expired_in=int(code_data["expired_in"]),
            interval_ms=int(interval_raw) if interval_raw is not None else None,
        )
    auth_state = {
        "provider": "minimax-oauth",
        "region": "global",
        "portal_base_url": portal_base_url,
        "inference_base_url": inference_base_url,
        "client_id": pconfig.client_id,
        "scope": MINIMAX_OAUTH_SCOPE,
        "token_type": token_data.get("token_type", "Bearer"),
        "access_token": token_data["access_token"],
        "refresh_token": token_data["refresh_token"],
        "resource_url": token_data.get("resource_url"),
        **_minimax_expiry_fields(token_data["expired_in"]),
    }
    _minimax_save_auth_state(auth_state)
    model = _provider_default_model("minimax-oauth")
    _update_config_for_provider("minimax-oauth", inference_base_url, default_model=model or None)
    _emit({"model": model})


def _logged_in(provider):
    from hermes_cli.auth import (
        get_codex_auth_status,
        get_minimax_oauth_auth_status,
        get_nous_auth_status,
        get_xai_oauth_auth_status,
    )
    readers = {
        "nous": get_nous_auth_status,
        "openai-codex": get_codex_auth_status,
        "minimax-oauth": get_minimax_oauth_auth_status,
        "xai-oauth": get_xai_oauth_auth_status,
    }
    reader = readers.get(provider)
    if reader is None:
        raise SystemExit("unsupported Hermes provider %s" % provider)
    state = reader()
    return type(state) is dict and bool(state.get("logged_in"))


def _safe_usage_error(exc):
    import httpx

    if isinstance(exc, httpx.HTTPStatusError):
        return "HTTP %s" % exc.response.status_code
    if isinstance(exc, RuntimeError):
        text = str(exc)
        if text.startswith("minimax_status_"):
            return "status %s" % text.rsplit("_", 1)[-1]
    code = getattr(exc, "code", None)
    if type(code) is str and code.strip():
        return code.strip()
    return type(exc).__name__


def _percent(value):
    if type(value) is bool:
        return None
    if type(value) in (int, float):
        return float(value)
    if type(value) is str:
        text = value.strip().rstrip("%")
        try:
            return float(text)
        except ValueError:
            return None
    return None


def _reset_label(epoch_seconds):
    from datetime import datetime

    if type(epoch_seconds) is bool or type(epoch_seconds) not in (int, float):
        return ""
    return datetime.fromtimestamp(epoch_seconds).strftime("%b %d, %H:%M")


def _used_line(label, used, reset_epoch=None, *, status=None):
    if status == 3:
        return "%s: no limit" % label
    if used is None:
        text = "%s: unavailable" % label
    else:
        text = "%s: %d%% used" % (label, max(0, round(used)))
    reset = _reset_label(reset_epoch)
    if reset:
        text += " • resets %s" % reset
    return text


def _usage_nous():
    from agent.account_usage_nous import nous_credits_lines

    lines = nous_credits_lines(nous_route=True)
    return [line for line in lines if type(line) is str and line.strip()]


def _usage_codex():
    from agent.account_usage import fetch_account_usage, render_account_usage_lines

    snapshot = fetch_account_usage("openai-codex")
    return [line for line in render_account_usage_lines(snapshot) if type(line) is str and line.strip()]


def _xai_oauth_headers():
    from hermes_cli.auth_xai import resolve_xai_oauth_runtime_credentials, xai_grok_proxy_headers_for

    creds = resolve_xai_oauth_runtime_credentials()
    token = creds.get("api_key") if type(creds) is dict else ""
    if type(token) is not str or not token.strip():
        return None
    headers = {"Authorization": "Bearer %s" % token.strip(), "Accept": "application/json"}
    headers.update(xai_grok_proxy_headers_for("https://cli-chat-proxy.grok.com"))
    user_id = _jwt_string_claim(token, "user_id") or _jwt_string_claim(token, "sub")
    if user_id:
        headers["x-userid"] = user_id
    return headers

def _fetch_xai_json(url, headers):
    import httpx

    with httpx.Client(timeout=15.0) as client:
        response = client.get(url, headers=headers)
        response.raise_for_status()
        payload = response.json()
    if type(payload) is not dict:
        raise RuntimeError("xai response must be object")
    return payload

def _fetch_xai_billing():
    headers = _xai_oauth_headers()
    if headers is None:
        return None
    return _fetch_xai_json(XAI_BILLING_URL, headers)

def _usage_xai():
    headers = _xai_oauth_headers()
    if headers is None:
        return []
    payload = _fetch_xai_json(XAI_BILLING_URL, headers)
    plan_name = ""
    try:
        settings = _fetch_xai_json(XAI_SETTINGS_URL, headers)
    except Exception:
        settings = None
    if settings is not None:
        tier = settings.get("subscription_tier_display")
        if type(tier) is str:
            plan_name = tier.strip()
    return format_xai_usage_lines(payload, plan_name=plan_name)


def _jwt_string_claim(token, name):
    import base64

    if type(token) is not str or "." not in token:
        return ""
    parts = token.split(".")
    if len(parts) < 2:
        return ""
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except Exception:
        return ""
    if type(payload) is not dict:
        return ""
    value = payload.get(name)
    if type(value) is not str:
        return ""
    return value.strip()


def _usage_minimax():
    import httpx
    from urllib.parse import urlparse
    from hermes_cli.auth_minimax import resolve_minimax_oauth_runtime_credentials

    creds = resolve_minimax_oauth_runtime_credentials(as_token_provider=False)
    token = creds.get("api_key") if type(creds) is dict else ""
    base_url = creds.get("base_url") if type(creds) is dict else ""
    if type(token) is not str or not token.strip():
        return []
    host = ""
    if type(base_url) is str:
        host = (urlparse(base_url).hostname or "").lower()
    if host not in {"api.minimax.io", "api.minimaxi.com"}:
        host = "api.minimax.io"
    url = "https://%s/backend/account/token_plan/remains_percent" % host
    headers = {"Authorization": "Bearer %s" % token.strip(), "Accept": "application/json"}
    with httpx.Client(timeout=15.0) as client:
        response = client.get(url, headers=headers)
        response.raise_for_status()
        payload = response.json()
    if type(payload) is not dict:
        return []
    base_resp = payload.get("base_resp")
    if type(base_resp) is dict:
        code = base_resp.get("status_code")
        if type(code) is int and code != 0:
            raise RuntimeError("minimax_status_%s" % code)
    return _minimax_usage_lines(payload)


def _minimax_usage_lines(payload):
    rows = payload.get("model_remains")
    if type(rows) is not list:
        return []
    lines = []
    for row in rows:
        if type(row) is not dict:
            continue
        name = row.get("model_name")
        prefix = ""
        if type(name) is str and name.strip() and name.strip().lower() != "general":
            prefix = "%s " % name.strip()
        interval_end = row.get("end_time")
        weekly_end = row.get("weekly_end_time")
        lines.append(_used_line(
            "%s5-hour" % prefix,
            _percent(row.get("current_interval_used_percent")),
            interval_end / 1000.0 if type(interval_end) in (int, float) and type(interval_end) is not bool else None,
            status=row.get("current_interval_status") if type(row.get("current_interval_status")) is int else None,
        ))
        lines.append(_used_line(
            "%sweekly" % prefix,
            _percent(row.get("current_weekly_used_percent")),
            weekly_end / 1000.0 if type(weekly_end) in (int, float) and type(weekly_end) is not bool else None,
            status=row.get("current_weekly_status") if type(row.get("current_weekly_status")) is int else None,
        ))
    return lines


def _usage_status(provider):
    if not _logged_in(provider):
        _emit({"logged_in": False, "exhausted": False})
        return
    if provider not in {"xai-oauth", "xai"}:
        _emit({"logged_in": True, "exhausted": None})
        return
    payload = _fetch_xai_billing()
    if payload is None:
        raise RuntimeError("xai oauth token missing")
    _emit({"logged_in": True, "exhausted": xai_billing_exhausted(payload)})

def _usage(provider):
    if not _logged_in(provider):
        _emit({"logged_in": False})
        return
    readers = {
        "nous": _usage_nous,
        "openai-codex": _usage_codex,
        "minimax-oauth": _usage_minimax,
        "xai-oauth": _usage_xai,
    }
    try:
        lines = readers[provider]()
    except Exception as exc:
        _emit({"logged_in": True, "error": _safe_usage_error(exc)})
        return
    if not lines:
        lines = ["No usage reported."]
    _emit({"logged_in": True, "lines": lines})


def _login_failure(exc):
    text = str(exc).strip()
    code = getattr(exc, "code", None)
    if code == "device_code_timeout" or "Timed out waiting for device authorization" in text:
        return "The sign-in code expired before it was approved. Finish signing in in the browser, including any CAPTCHA."
    line = text.splitlines()[0].strip() if text else ""
    if ": " in line:
        head, rest = line.split(": ", 1)
        if head.endswith(("Error", "Exception", "Expired")):
            line = rest.strip()
    if len(line) > 240:
        line = line[:240].rstrip()
    return line or "Sign-in failed"


def _login(provider):
    if provider == "nous":
        _login_nous()
        return
    if provider == "openai-codex":
        _login_codex()
        return
    if provider == "xai-oauth":
        _login_xai()
        return
    if provider == "minimax-oauth":
        _login_minimax()
        return
    raise SystemExit("unsupported Hermes provider %s" % provider)


def main():
    if len(sys.argv) != 3:
        raise SystemExit("usage: provider_auth.py status|clear|login|default-model|usage|usage-status <provider>")
    command = sys.argv[1]
    provider = sys.argv[2]
    sys.stdout = sys.stderr
    if command == "status":
        _status(provider)
        return
    if command == "clear":
        _clear(provider)
        return
    if command == "login":
        sys.stdout = open(os.devnull, "w")
        try:
            _login(provider)
        except SystemExit:
            raise
        except Exception as exc:
            sys.stderr.write(_login_failure(exc) + "\n")
            raise SystemExit(1)
        return
    if command == "default-model":
        _emit({"model": _provider_default_model(provider)})
        return
    if command == "usage":
        _usage(provider)
        return
    if command == "usage-status":
        _usage_status(provider)
        return
    raise SystemExit("unknown Hermes auth command %s" % command)


if __name__ == "__main__":
    main()
