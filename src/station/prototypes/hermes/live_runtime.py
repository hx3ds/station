import json
import sys


def _payload():
    raw = sys.stdin.read()
    if not raw.strip():
        raise SystemExit("live payload is empty")
    payload = json.loads(raw)
    if type(payload) is not dict:
        raise SystemExit("live payload must be an object")
    return payload


def _fail(error):
    return {"ok": False, "error": str(error or "live credential unavailable")}


def _xai_token(*, prefer_api_key, model=""):
    from hermes_cli.auth_xai import resolve_xai_http_credentials

    creds = resolve_xai_http_credentials(prefer_api_key=prefer_api_key)
    token = str(creds.get("api_key") or "").strip()
    if not token:
        return _fail("xAI live credential is missing")
    return {
        "ok": True,
        "engine": "grok-live",
        "transport": "websocket",
        "token": token,
        "base_url": str(creds.get("base_url") or "https://api.x.ai/v1").rstrip("/"),
        "model": (model or "").strip() or "grok-voice-latest",
        "voice": "ara",
        "openai": False,
    }


def _gpt_credential(provider):
    from speech.voice.live import _api_key, _chatgpt_sign_in, _nous_login

    name = (provider or "").strip().lower()
    if name == "openai-codex":
        return _chatgpt_sign_in(False)
    if name == "openai":
        return _api_key({})
    if name == "nous":
        return _nous_login(False).credential
    return None


def _gpt_ready(provider):
    cred = _gpt_credential(provider)
    if cred is None or not str(getattr(cred, "bearer", "") or "").strip():
        return _fail("GPT-Live credential is missing")
    return {
        "ok": True,
        "engine": "gpt-live",
        "transport": "webrtc",
        "provider": (provider or "").strip().lower(),
    }


def _resolve(payload):
    engine = str(payload.get("engine") or "").strip()
    provider = str(payload.get("provider") or "").strip().lower()
    kind = str(payload.get("kind") or "").strip().lower()
    model = str(payload.get("model") or "").strip()
    try:
        if engine == "grok-live" or provider in {"xai", "xai-oauth", "grok"}:
            return _xai_token(prefer_api_key=(kind == "key" or provider == "xai"), model=model)
        if provider in {"openai-codex", "openai", "nous"} or engine == "gpt-live":
            if provider in {"openai-codex", "openai", "nous"}:
                return _gpt_ready(provider)
            for candidate in ("openai-codex", "openai", "nous"):
                ready = _gpt_ready(candidate)
                if ready.get("ok"):
                    return ready
            return _fail("GPT-Live credential is missing")
    except Exception as exc:
        return _fail(exc)
    return _fail("no live credential for this engine")


def _apply_gpt_live_model(model):
    import os
    from pathlib import Path

    pin = (model or "").strip()
    if not pin:
        return None
    home = (os.environ.get("HERMES_HOME") or "").strip()
    if not home:
        return None
    path = Path(home) / "config.yaml"
    original = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            loaded = {}
        if type(loaded) is dict:
            original = loaded
    config = json.loads(json.dumps(original))
    voice = dict(config.get("voice") or {})
    gpt_live = dict(voice.get("gpt_live") or {})
    gpt_live["model"] = pin
    voice["gpt_live"] = gpt_live
    config["voice"] = voice
    path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    return original


def _restore_config(original):
    import os
    from pathlib import Path

    if original is None:
        return
    home = (os.environ.get("HERMES_HOME") or "").strip()
    if not home:
        return
    path = Path(home) / "config.yaml"
    path.write_text(json.dumps(original, indent=2) + "\n", encoding="utf-8")


def _open(payload):
    provider = str(payload.get("provider") or "").strip().lower()
    sdp = str(payload.get("sdp") or "")
    model = str(payload.get("model") or "").strip()
    if not sdp.startswith("v=0"):
        return _fail("GPT-Live SDP offer is missing")
    saved = None
    try:
        from speech.voice.live import SESSION_REQUEST_TIMEOUT_S, _open_and_track

        cred = _gpt_credential(provider)
        if cred is None:
            return _fail("GPT-Live credential is missing")
        saved = _apply_gpt_live_model(model)
        result = _open_and_track(cred, sdp, None, SESSION_REQUEST_TIMEOUT_S)
    except Exception as exc:
        return _fail(exc)
    finally:
        _restore_config(saved)
    transport = result.get("transport") if type(result.get("transport")) is dict else {}
    answer = str(transport.get("sdp") or "").strip()
    if not answer.startswith("v=0"):
        return _fail("GPT-Live session creation returned no SDP answer")
    session = result.get("session") if type(result.get("session")) is dict else {}
    return {
        "ok": True,
        "engine": "gpt-live",
        "sdp": answer,
        "protocol": str(result.get("protocol") or "live"),
        "session_id": str(session.get("id") or ""),
        "release_id": str(result.get("release_id") or ""),
    }


def _release(payload):
    release_id = str(payload.get("release_id") or "").strip()
    if not release_id:
        return {"ok": True}
    try:
        from speech.voice.live import release_session

        outcome = release_session(release_id)
    except Exception as exc:
        return _fail(exc)
    return {"ok": True, "outcome": outcome}


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in {"resolve", "open", "release"}:
        raise SystemExit("usage: live_runtime resolve|open|release")
    command = sys.argv[1]
    payload = _payload()
    if command == "resolve":
        result = _resolve(payload)
    elif command == "open":
        result = _open(payload)
    else:
        result = _release(payload)
    sys.stdout.write(json.dumps(result))
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
