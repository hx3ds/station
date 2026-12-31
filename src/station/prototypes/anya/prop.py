import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from station.prototypes.boundary import ext_mapping_get

CLIP = 8000
PROP_TOOL_NAMES = frozenset({
    "prop_status",
    "prop_record",
    "prop_channels",
    "prop_payloads",
    "prop_session",
    "prop_simulate",
    "prop_job",
    "prop_runs",
})
PROP_NOTES = (
    "This turn uses Prop. Plan in Prop. Execute the next due row. "
    "Write measured results back. Adjust from those results. "
    "If Prop cannot represent the campaign, extend Prop. "
    "Store lasting findings with add_memory."
)
PROP_AVAILABLE = "Prop tools are available for a channel campaign."

_PROCESS = None


def station_root():
    return Path(__file__).resolve().parents[4]


def prop_options(raw):
    block = ext_mapping_get(raw or {}, "prop", (dict,), {}) or {}
    root = str(block.get("root") or "prop").strip() or "prop"
    root_path = Path(root)
    if not root_path.is_absolute():
        root_path = (station_root() / root_path).resolve()
    python = str(block.get("python") or "").strip()
    if not python:
        venv = root_path / ".venv" / "bin" / "python"
        python = str(venv) if venv.is_file() else sys.executable
    return {
        "enabled": bool(block.get("enabled", False)),
        "url": str(block.get("url") or "http://127.0.0.1:8766").rstrip("/"),
        "root": root_path,
        "python": python,
        "autostart": bool(block.get("autostart", False)),
    }


def clip_result(value, limit=CLIP):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= limit:
        if isinstance(value, str):
            return value
        return value
    clipped = text[: limit - 20] + "…[clipped]"
    return clipped


def _open(url, data=None, method="GET", timeout=30):
    request = urllib.request.Request(
        url,
        data=None if data is None else json.dumps(data).encode("utf-8"),
        method=method,
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        try:
            body = json.loads(detail)
        except json.JSONDecodeError:
            body = {"error": detail or str(exc)}
        raise RuntimeError(body.get("error") or str(exc)) from None


def prop_up(url):
    try:
        body = _open(url + "/api/health", timeout=2)
        return bool(body.get("ok") or body.get("vintage") is not None or "sessions" in body)
    except Exception:
        return False


def ensure_prop(options):
    global _PROCESS
    if not options["enabled"]:
        return False
    if prop_up(options["url"]):
        return True
    if not options["autostart"]:
        return False
    root = options["root"]
    python = options["python"]
    if not root.is_dir():
        return False
    log_dir = station_root() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log = open(log_dir / "prop-serve.log", "a", encoding="utf-8")
    _PROCESS = subprocess.Popen(
        [python, "-m", "sim.serve"],
        cwd=str(root),
        stdout=log,
        stderr=subprocess.STDOUT,
        env={**os.environ, "PYTHONPATH": str(root)},
    )
    for _ in range(40):
        if prop_up(options["url"]):
            return True
        time.sleep(0.15)
    return prop_up(options["url"])


def stop_prop():
    global _PROCESS
    proc = _PROCESS
    _PROCESS = None
    if proc is None:
        return
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def _need(args, key):
    value = args.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ValueError("%s is required" % key)
    return value


def call_prop_tool(options, name, arguments):
    if arguments is None or arguments == "":
        arguments = {}
    if isinstance(arguments, str):
        arguments = json.loads(arguments)
    if not isinstance(arguments, dict):
        raise ValueError("arguments must be an object")
    if not options["enabled"]:
        return {"ok": False, "error": "Prop is off"}
    up = ensure_prop(options) if name != "prop_status" else prop_up(options["url"]) or (
        options["autostart"] and ensure_prop(options)
    )
    if name == "prop_status":
        if not up:
            return {"ok": True, "result": {"up": False, "error": "Prop is down"}}
        health = _open(options["url"] + "/api/health")
        health["up"] = True
        return {"ok": True, "result": clip_result(health)}
    if not up:
        return {"ok": False, "error": "Prop is down"}
    url = options["url"]
    if name == "prop_record":
        iso = str(_need(arguments, "iso")).upper()
        date = str(arguments.get("date") or arguments.get("day") or "")
        if not date:
            raise ValueError("date is required")
        query = urllib.parse.urlencode({"date": date})
        body = _open("%s/api/record/country/%s?%s" % (url, iso, query))
        q = str(arguments.get("q") or "").strip()
        if q:
            body["entities"] = _open(
                "%s/api/record/country/%s/entities?%s" % (url, iso, urllib.parse.urlencode({"q": q}))
            )
        return {"ok": True, "result": clip_result({
            "vintage": body.get("vintage"),
            "place": body.get("place"),
            "series": body.get("series"),
            "sources": body.get("sources"),
            "entities": body.get("entities"),
        })}
    if name == "prop_channels":
        action = str(arguments.get("action") or "tree")
        if action == "tree":
            body = _open(url + "/api/channels/tree")
        elif action == "graph":
            query = urllib.parse.urlencode({k: arguments[k] for k in ("focus", "date") if arguments.get(k)})
            body = _open(url + "/api/channels/graph" + (("?" + query) if query else ""))
        elif action == "get":
            cid = str(_need(arguments, "id"))
            query = urllib.parse.urlencode({"date": arguments["date"]}) if arguments.get("date") else ""
            body = _open(url + "/api/channels/" + cid + (("?" + query) if query else ""))
        elif action in ("create", "write"):
            body = _open(url + "/api/channels", arguments.get("body") or arguments, "POST")
        elif action == "update":
            cid = str(_need(arguments, "id"))
            body = _open(url + "/api/channels/" + cid, arguments.get("body") or {}, "PATCH")
        else:
            raise ValueError("unknown channel action")
        return {"ok": True, "result": clip_result(body)}
    if name == "prop_payloads":
        action = str(arguments.get("action") or "list")
        if action == "list":
            body = _open(url + "/api/payloads?compact=1")
        elif action == "get":
            body = _open(url + "/api/payloads/" + str(_need(arguments, "id")))
        elif action == "create":
            body = _open(url + "/api/payloads", arguments.get("body") or arguments, "POST")
        elif action == "update":
            pid = str(_need(arguments, "id"))
            body = _open(url + "/api/payloads/" + pid, arguments.get("body") or {}, "PATCH")
        else:
            raise ValueError("unknown payload action")
        if isinstance(body, dict) and "payloads" in body and "routes" in body:
            body = {"payloads": [
                {"id": item.get("id"), "label": item.get("label"), "scenario": item.get("scenario")}
                for item in body.get("payloads") or []
            ]}
        return {"ok": True, "result": clip_result(body)}
    if name == "prop_session":
        action = str(arguments.get("action") or "list")
        if action == "list":
            body = _open(url + "/api/sessions")
        elif action == "get":
            body = _open(url + "/api/sessions/" + str(_need(arguments, "id")))
        elif action in ("open", "create"):
            body = _open(url + "/api/sessions", arguments.get("body") or arguments, "POST")
        elif action in ("append", "update", "fork"):
            sid = str(_need(arguments, "id"))
            payload = dict(arguments.get("body") or {})
            if action == "fork":
                payload["fork"] = payload.get("fork") or {"at": arguments.get("at"), "id": arguments.get("new_id")}
            body = _open(url + "/api/sessions/" + sid, payload, "PATCH")
        else:
            raise ValueError("unknown session action")
        return {"ok": True, "result": clip_result(_compact_session(body))}
    if name == "prop_simulate":
        payload = {}
        if arguments.get("session_id") or arguments.get("session"):
            payload["session_id"] = arguments.get("session_id") or arguments.get("session")
        elif arguments.get("config"):
            payload.update(arguments.get("config") if isinstance(arguments.get("config"), dict) else {})
        else:
            payload.update(arguments)
        body = _open(url + "/api/jobs/simulate", payload, "POST")
        return {"ok": True, "result": body}
    if name == "prop_job":
        job_id = str(arguments.get("job_id") or arguments.get("id") or "")
        if not job_id:
            raise ValueError("job_id is required")
        deadline = time.time() + float(arguments.get("wait") or 30)
        body = {}
        while True:
            body = _open(url + "/api/jobs/" + job_id)
            if body.get("status") != "running" or time.time() >= deadline:
                break
            time.sleep(0.2)
        return {"ok": True, "result": clip_result(body)}
    if name == "prop_runs":
        action = str(arguments.get("action") or "list")
        if action == "list":
            body = _open(url + "/api/runs")
        else:
            run = str(_need(arguments, "name") or arguments.get("id") or "")
            if action == "summary":
                body = _open(url + "/api/runs/%s/summary" % run)
            elif action == "score":
                body = _open(url + "/api/runs/%s/score" % run)
            elif action == "log":
                body = _open(url + "/api/runs/%s/log" % run)
            elif action == "place":
                place = str(_need(arguments, "place"))
                query = urllib.parse.urlencode({"date": arguments["date"]}) if arguments.get("date") else ""
                body = _open(url + "/api/runs/%s/place/%s%s" % (run, place, ("?" + query) if query else ""))
            else:
                raise ValueError("unknown run action")
        return {"ok": True, "result": clip_result(body)}
    return {"ok": False, "error": "unknown tool"}


def _compact_session(body):
    if not isinstance(body, dict) or "log" not in body:
        return body
    growth = body.get("growth") or {}
    return {
        "id": body.get("id"),
        "scenario": body.get("scenario"),
        "label": body.get("label"),
        "points": body.get("points"),
        "parent_id": body.get("parent_id"),
        "forked_at": body.get("forked_at"),
        "channels": body.get("channels"),
        "log": body.get("log"),
        "executed": body.get("executed"),
        "actuals": body.get("actuals"),
        "states": body.get("states"),
        "score": body.get("score"),
        "bank": growth.get("bank"),
        "payloads": [
            {"id": item.get("id"), "label": item.get("label"), "carrying": item.get("carrying"), "rides": item.get("rides")}
            for item in (growth.get("payloads") or [])
        ],
        "steps": growth.get("steps"),
    }


def notes_for_turn(base_notes, working_memory, enabled):
    notes = (base_notes or "").strip()
    if not enabled:
        return notes
    text = (working_memory or "").lower()
    if any(word in text for word in ("prop", "session", "campaign", "payload", "channel")):
        return (notes + " " + PROP_NOTES).strip()
    return (notes + " " + PROP_AVAILABLE).strip()
