import os
import shutil

from station.prototypes.voice_policy import ffmpeg_path


def require_command(command, message):
    if not command:
        raise RuntimeError(message)
    executable = str(command[0] or "").strip()
    if not executable:
        raise RuntimeError(message)
    if os.path.sep in executable or (os.path.altsep and os.path.altsep in executable):
        path = os.path.expanduser(executable)
        if not os.path.isfile(path) or not os.access(path, os.X_OK):
            raise RuntimeError(message)
        return path
    found = shutil.which(executable)
    if not found:
        raise RuntimeError(message)
    return found


def require_directory(path, message):
    resolved = os.path.expanduser(str(path or ""))
    if not resolved or not os.path.isdir(resolved):
        raise RuntimeError(message)
    return resolved


def require_file(path, message):
    resolved = os.path.expanduser(str(path or ""))
    if not resolved or not os.path.isfile(resolved):
        raise RuntimeError(message)
    return resolved


def require_python(python, message):
    raw = str(python or "").strip()
    if not raw:
        raise RuntimeError(message)
    if os.path.sep in raw or (os.path.altsep and os.path.altsep in raw) or os.path.isabs(raw):
        path = os.path.expanduser(raw)
        if not os.path.isfile(path) or not os.access(path, os.X_OK):
            raise RuntimeError(message)
        return path
    found = shutil.which(raw)
    if not found:
        raise RuntimeError(message)
    return found


def require_ffmpeg_for_voice(reply_mode):
    mode = (reply_mode or "off").strip().lower() or "off"
    if mode == "off":
        return
    if not ffmpeg_path():
        raise RuntimeError("ffmpeg is required for voice replies")


def require_import(module, message):
    try:
        __import__(module)
    except ImportError as exc:
        raise RuntimeError(message) from exc


def require_hermes_runtime(settings):
    root = require_directory(
        settings.hermes_root,
        "Hermes root not found: %s" % settings.hermes_root,
    )
    require_file(
        os.path.join(root, "tui_gateway", "entry.py"),
        "Hermes tui_gateway is missing under %s" % root,
    )
    require_python(
        settings.hermes_python,
        "Hermes python not found: %s" % settings.hermes_python,
    )
    return root
