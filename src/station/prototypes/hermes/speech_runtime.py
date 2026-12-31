import json
import sys


def _payload():
    raw = sys.stdin.read()
    if not raw.strip():
        raise SystemExit("speech payload is empty")
    payload = json.loads(raw)
    if type(payload) is not dict:
        raise SystemExit("speech payload must be an object")
    return payload


def _retryable(result):
    if type(result) is not dict:
        return True
    if result.get("success"):
        return False
    text = " ".join(
        str(result.get(key) or "")
        for key in ("error", "error_type", "message", "status")
    ).lower()
    tokens = ("401", "403", "unauthorized", "quota", "rate limit", "payment", "forbidden", "invalid api key")
    return (not text) or any(token in text for token in tokens) or True


def _attempt(item):
    if type(item) is dict:
        provider = item.get("provider")
        model = item.get("model")
        return (
            provider.strip() if type(provider) is str else "",
            model.strip() if type(model) is str else "",
        )
    if type(item) is str:
        return item.strip(), ""
    return "", ""


def _transcribe_one(file_path, provider, model=""):
    from speech.transcription.transcriber import transcribe_audio

    if provider:
        from speech.transcription.transcriber import _load_stt_config
        stt_config = dict(_load_stt_config() or {})
        stt_config["provider"] = provider
        if model:
            section_name = "openai" if provider == "nous" else provider
            section = dict(stt_config.get(section_name) or {})
            section["model"] = model
            stt_config[section_name] = section
            if provider == "nous":
                nous = dict(stt_config.get("nous") or {})
                nous["model"] = model
                stt_config["nous"] = nous
        result = transcribe_audio(file_path, model=model or None, route=(provider, stt_config))
    else:
        result = transcribe_audio(file_path)
    if type(result) is not dict:
        raise SystemExit("transcribe result must be an object")
    return result


def _transcribe(payload):
    file_path = payload.get("file_path")
    if type(file_path) is not str or not file_path.strip():
        return {"success": False, "transcript": "", "error": "file_path is required"}
    providers = payload.get("providers")
    if type(providers) is not list or not providers:
        providers = [None]
    last = {"success": False, "transcript": "", "error": "no STT provider available"}
    for item in providers:
        name, model = _attempt(item)
        try:
            result = _transcribe_one(file_path, name, model)
        except Exception as exc:
            last = {"success": False, "transcript": "", "error": str(exc)}
            continue
        transcript = result.get("transcript")
        transcript = transcript.strip() if type(transcript) is str else ""
        if result.get("success") and transcript:
            return result
        last = result
        if not _retryable(result):
            continue
    if last.get("success"):
        return last
    try:
        from speech.transcription.transcriber import transcribe_audio_local_fallback
        fallback = transcribe_audio_local_fallback(file_path)
        if type(fallback) is dict and fallback.get("success") and (fallback.get("transcript") or "").strip():
            return fallback
    except Exception:
        pass
    return last


def _synthesize_one(text, output_path, provider, model=""):
    import tools.tts_tool as tts_tool

    original = tts_tool._load_tts_config

    def _load():
        cfg = dict(original() or {})
        if provider:
            cfg["provider"] = provider
            if model:
                section_name = "openai" if provider == "nous" else provider
                section = dict(cfg.get(section_name) or {})
                if provider == "xai":
                    section["voice_id"] = model
                else:
                    section["model"] = model
                cfg[section_name] = section
                if provider == "nous":
                    nous = dict(cfg.get("nous") or {})
                    nous["model"] = model
                    cfg["nous"] = nous
        return cfg

    tts_tool._load_tts_config = _load
    try:
        raw = tts_tool.text_to_speech_tool(text, output_path=output_path)
    finally:
        tts_tool._load_tts_config = original
    result = json.loads(raw)
    if type(result) is not dict:
        raise SystemExit("synthesize result must be an object")
    return result


def _synthesize(payload):
    text = payload.get("text")
    output_path = payload.get("output_path")
    if type(text) is not str or not text.strip():
        return {"success": False, "error": "text is required"}
    if type(output_path) is not str or not output_path.strip():
        return {"success": False, "error": "output_path is required"}
    providers = payload.get("providers")
    if type(providers) is not list or not providers:
        providers = [None]
    last = {"success": False, "error": "no TTS provider available"}
    for item in providers:
        name, model = _attempt(item)
        try:
            result = _synthesize_one(text, output_path, name, model)
        except Exception as exc:
            last = {"success": False, "error": str(exc)}
            continue
        if result.get("success"):
            return result
        last = result
    return last


def main():
    if len(sys.argv) != 2:
        raise SystemExit("usage: speech_runtime transcribe|synthesize")
    command = sys.argv[1]
    payload = _payload()
    if command == "transcribe":
        result = _transcribe(payload)
    elif command == "synthesize":
        result = _synthesize(payload)
    else:
        raise SystemExit("unknown speech command")
    sys.stdout.write(json.dumps(result))
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
