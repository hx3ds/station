import os
import shutil
import subprocess
import tempfile

from station import logger
from station.errors import ExternalError

VOICE_REPLY_MODES = frozenset({"voice_only", "all", "off"})

def parse_voice_reply_mode(value, *, default="voice_only"):
    mode = value.strip().lower() or default
    if mode not in VOICE_REPLY_MODES:
        raise ExternalError("voice.reply_mode must be voice_only, all, or off")
    return mode

def should_send_voice_reply(*, reply_mode, incoming_had_audio):
    if reply_mode == "all":
        return True
    if reply_mode == "off":
        return False
    return bool(incoming_had_audio)

def _is_executable(path):
    return bool(path) and os.path.isfile(path) and os.access(path, os.X_OK)


def _ffmpeg_in_dir(directory):
    for rel in ("ffmpeg", os.path.join("bin", "ffmpeg")):
        path = os.path.join(directory, rel)
        if _is_executable(path):
            return path
    return ""


def _hermes_tool_roots():
    roots = []
    runtime = (os.environ.get("HERMES_RUNTIME_DIR") or "").strip()
    if runtime:
        roots.append(os.path.expanduser(runtime))
    roots.append(os.path.expanduser("~/.hermes/tools"))
    seen = set()
    out = []
    for root in roots:
        if root and root not in seen:
            seen.add(root)
            out.append(root)
    return out


def ffmpeg_path():
    found = shutil.which("ffmpeg")
    if found:
        return found
    candidates = []
    for root in _hermes_tool_roots():
        if _is_executable(os.path.join(root, "ffmpeg")):
            candidates.append(os.path.join(root, "ffmpeg"))
        if not os.path.isdir(root):
            continue
        try:
            names = sorted(os.listdir(root))
        except OSError:
            continue
        for name in names:
            if name != "ffmpeg" and not name.startswith("ffmpeg-"):
                continue
            path = os.path.join(root, name)
            if os.path.isdir(path):
                hit = _ffmpeg_in_dir(path)
                if hit:
                    candidates.append(hit)
    if candidates:
        return candidates[-1]
    for path in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/usr/bin/ffmpeg"):
        if _is_executable(path):
            return path
    return ""


def audio_file_suffix(content_type):
    mime = (content_type or "").split(";")[0].strip().lower()
    return {
        "audio/mpeg": ".mp3",
        "audio/mp3": ".mp3",
        "audio/wav": ".wav",
        "audio/x-wav": ".wav",
        "audio/wave": ".wav",
        "audio/mp4": ".m4a",
        "audio/aac": ".aac",
        "audio/flac": ".flac",
        "audio/webm": ".webm",
        "audio/ogg": ".ogg",
        "audio/opus": ".ogg",
    }.get(mime, ".mp3")


def transcode_audio_to_ogg_opus(audio_bytes):
    if not audio_bytes:
        return b""
    ffmpeg = ffmpeg_path()
    if not ffmpeg:
        raise ExternalError("ffmpeg is required to transcode voice audio")
    src = ""
    dst = ""
    try:
        fd, src = tempfile.mkstemp(prefix="voice_src_", suffix=".bin")
        os.close(fd)
        with open(src, "wb") as f:
            f.write(audio_bytes)
        fd, dst = tempfile.mkstemp(prefix="voice_transcode_", suffix=".ogg")
        os.close(fd)
        result = subprocess.run(
            [
                ffmpeg,
                "-v",
                "error",
                "-y",
                "-i",
                src,
                "-acodec",
                "libopus",
                "-ac",
                "1",
                "-b:a",
                "32k",
                "-vbr",
                "on",
                "-application",
                "voip",
                "-compression_level",
                "10",
                dst,
            ],
            capture_output=True,
            timeout=60,
            stdin=subprocess.DEVNULL,
        )
        if result.returncode != 0 or os.path.getsize(dst) <= 0:
            err = (result.stderr or b"").decode("utf-8", "replace")[:500]
            raise ExternalError("ffmpeg voice transcode failed code=%s error=%s" % (result.returncode, err))
        with open(dst, "rb") as f:
            return f.read()
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        logger.error("voice transcode failed error=%s", exc)
        raise ExternalError("voice transcode failed error=%s" % exc) from exc
    finally:
        for path in (src, dst):
            if path and os.path.exists(path):
                try:
                    os.unlink(path)
                except OSError as exc:
                    logger.error("voice transcode cleanup failed path=%s error=%s", path, exc)

def is_ogg_opus_audio(audio_bytes, content_type=""):
    mime = (content_type or "").split(";")[0].strip().lower()
    if "ogg" in mime or mime == "audio/opus":
        return True
    return bool(audio_bytes) and audio_bytes[:4] == b"OggS"
