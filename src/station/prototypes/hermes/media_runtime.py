import json
import sys


def _payload():
    raw = sys.stdin.read()
    if not raw.strip():
        raise SystemExit("media payload is empty")
    payload = json.loads(raw)
    if type(payload) is not dict:
        raise SystemExit("media payload must be an object")
    return payload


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


def _apply_image_pin(provider, model):
    import os
    from pathlib import Path

    home = (os.environ.get("HERMES_HOME") or "").strip()
    if not home:
        return None
    path = Path(home) / "config.yaml"
    original = None
    if path.is_file():
        try:
            original = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            original = {}
    else:
        original = {}
    if type(original) is not dict:
        original = {}
    config = json.loads(json.dumps(original))
    section = dict(config.get("image_gen") or {})
    if provider:
        section["provider"] = provider
        block = dict(section.get(provider) or {})
        if model:
            block["model"] = model
            section[provider] = block
            section["model"] = model
        else:
            block.pop("model", None)
            if block:
                section[provider] = block
            section.pop("model", None)
    config["image_gen"] = section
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


def _generate_image(payload):
    prompt = payload.get("prompt")
    if type(prompt) is not str or not prompt.strip():
        return {"success": False, "image": None, "error": "prompt is required"}
    try:
        from hermes_cli.plugins import discover_plugins
        discover_plugins()
    except Exception:
        pass
    import tools.image_generation_tool as image_tool

    providers = payload.get("providers")
    if type(providers) is not list or not providers:
        providers = [None]
    last = {"success": False, "image": None, "error": "no image provider available"}
    original_read = image_tool._read_configured_image_provider
    original_plugin = image_tool._plugin_provider_name
    original_model = getattr(image_tool, "_read_configured_image_model", None)
    for item in providers:
        name, model = _attempt(item)
        saved = _apply_image_pin(name, model)

        def _read(selected=name):
            return selected or original_read()

        def _plugin(selected=name):
            configured = selected or original_read()
            if not configured or configured in ("fal", "nous"):
                return None
            return configured

        def _model(selected=model):
            return selected or (original_model() if original_model else None)

        image_tool._read_configured_image_provider = _read
        image_tool._plugin_provider_name = _plugin
        if original_model is not None:
            image_tool._read_configured_image_model = _model
        try:
            raw = image_tool.image_generate_tool(prompt.strip())
            result = json.loads(raw) if type(raw) is str else raw
        except Exception as exc:
            last = {"success": False, "image": None, "error": str(exc)}
            continue
        finally:
            image_tool._read_configured_image_provider = original_read
            image_tool._plugin_provider_name = original_plugin
            if original_model is not None:
                image_tool._read_configured_image_model = original_model
            _restore_config(saved)
        if type(result) is dict and result.get("success") and result.get("image"):
            return result
        if type(result) is dict:
            last = result
    return last


def main():
    if len(sys.argv) != 2:
        raise SystemExit("usage: media_runtime generate_image")
    command = sys.argv[1]
    payload = _payload()
    if command == "generate_image":
        result = _generate_image(payload)
    else:
        raise SystemExit("unknown media command")
    sys.stdout.write(json.dumps(result))
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
