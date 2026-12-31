import json
import sys


def _payload():
    raw = sys.stdin.read()
    if not raw.strip():
        raise SystemExit("capability payload is empty")
    payload = json.loads(raw)
    if type(payload) is not dict:
        raise SystemExit("capability payload must be an object")
    return payload


def _nous_vision(model):
    try:
        from hermes_cli.models_reasoning_caps import nous_model_supports_vision

        verdict = nous_model_supports_vision(model, allow_fetch=True)
        if verdict is None:
            verdict = nous_model_supports_vision(model, allow_fetch=True)
        return verdict
    except Exception:
        return None


def _lookup(payload):
    provider = str(payload.get("provider") or "").strip()
    model = str(payload.get("model") or "").strip()
    vision = None
    video = None
    if provider.lower() in {"nous", "nous-portal", "nousresearch"}:
        vision = _nous_vision(model)
    if vision is None:
        try:
            from agent.image_routing import _lookup_supports_vision

            vision = _lookup_supports_vision(provider, model)
        except Exception:
            vision = None
    try:
        from agent.media_input import decide_media_input_mode

        mode = decide_media_input_mode(
            "video",
            provider,
            model,
            {"agent": {"video_input_mode": "auto"}},
        )
        if mode == "native":
            video = True
        elif vision is True:
            video = True
        elif vision is False or mode == "text":
            video = False if vision is False else None
    except Exception:
        video = None
    if video is None and vision is not None:
        video = vision
    return {"ok": True, "vision": vision, "video": video}


def main():
    if len(sys.argv) != 2 or sys.argv[1] != "lookup":
        raise SystemExit("usage: capability_runtime lookup")
    sys.stdout.write(json.dumps(_lookup(_payload())))
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
