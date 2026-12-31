import json
import os
import subprocess

from station import logger
from station.prototypes.fs_paths import write_atomic

CRON_FLAG_NAME = "cron_ticker.json"
ORIGIN_NAME = "station_origin.json"
TICKER_HOME_NAME = "ticker_enabled.json"


def cron_flag_path(storage_dir):
    return os.path.join(storage_dir, CRON_FLAG_NAME)


def load_cron_enabled(storage_dir):
    path = cron_flag_path(storage_dir)
    if not os.path.isfile(path):
        return True
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read()
    except OSError as exc:
        logger.info("cron flag unreadable path=%s error=%s", path, exc)
        return True
    if not raw.strip():
        return True
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.info("cron flag unreadable path=%s error=%s", path, exc)
        return True
    if not isinstance(data, dict):
        return True
    return data.get("enabled") is not False


def save_cron_enabled(storage_dir, enabled, hermes_home=None):
    enabled = bool(enabled)
    write_atomic(cron_flag_path(storage_dir), json.dumps({"enabled": enabled}) + "\n")
    if not hermes_home:
        return
    dest = os.path.join(str(hermes_home), "cron", TICKER_HOME_NAME)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    write_atomic(dest, json.dumps({"enabled": enabled}) + "\n")


def remember_station_origin(*, hermes_home, acct_id, chat_id, user_id="", platform="", chat_type=""):
    if not hermes_home or not acct_id or not chat_id:
        return
    dest = os.path.join(str(hermes_home), "cron", ORIGIN_NAME)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    write_atomic(
        dest,
        json.dumps({
            "acct_id": acct_id,
            "chat_id": chat_id,
            "user_id": user_id or "",
            "platform": platform or "",
            "chat_type": chat_type or "",
        }) + "\n",
    )


def cronjob_call(*, hermes_python, hermes_root, hermes_home, action, **kwargs):
    payload = {"action": action}
    for key, value in kwargs.items():
        if value is not None:
            payload[key] = value
    env = os.environ.copy()
    env["HERMES_HOME"] = os.path.abspath(str(hermes_home))
    env["HERMES_GATEWAY_SESSION"] = "1"
    root = os.path.abspath(str(hermes_root))
    py_path = env.get("PYTHONPATH", "").strip()
    env["PYTHONPATH"] = "%s%s%s" % (root, os.pathsep, py_path) if py_path else root
    script = (
        "import json, sys\n"
        "from tools.cronjob_tools import cronjob\n"
        "print(cronjob(**json.loads(sys.argv[1])))\n"
    )
    try:
        proc = subprocess.run(
            [str(hermes_python), "-c", script, json.dumps(payload)],
            capture_output=True,
            text=True,
            env=env,
            timeout=90,
            cwd=root,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"success": False, "error": str(exc)}
    text = (proc.stdout or "").strip()
    if not text:
        err = (proc.stderr or "").strip() or "cronjob produced no output"
        return {"success": False, "error": err}
    try:
        data = json.loads(text.splitlines()[-1])
    except json.JSONDecodeError:
        return {"success": False, "error": text[:500]}
    return data if isinstance(data, dict) else {"success": False, "error": "bad cronjob result"}


def format_cron_jobs(result):
    if not result.get("success"):
        return result.get("error") or "cron list failed"
    jobs = result.get("jobs") or []
    if not jobs:
        return "No scheduled jobs."
    lines = []
    for job in jobs:
        job_id = str(job.get("job_id") or job.get("id") or "")
        name = job.get("name") or job_id
        state = job.get("state") or "?"
        schedule = job.get("schedule") or job.get("schedule_display") or "?"
        nxt = job.get("next_run_at") or "n/a"
        lines.append("%s  %s  %s  next %s" % (job_id[:12], name, state, nxt))
        lines.append("  %s" % schedule)
        preview = (job.get("prompt_preview") or "").strip()
        if preview:
            lines.append("  %s" % preview)
    return "\n".join(lines)
