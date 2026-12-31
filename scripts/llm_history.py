"""Render an Anya llm_history.jsonl file as one HTML page.

    python3 scripts/llm_history.py
    python3 scripts/llm_history.py fs/508/model/<id>/anya/llm_history.jsonl
    python3 scripts/llm_history.py path/to/llm_history.jsonl -o /tmp/history.html
"""

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

_WORKING_MEMORY = re.compile(r"\n*<working_memory>\n?(.*?)\n?</working_memory>\s*", re.DOTALL)
_NOTES_PREFIX = "This turn is shared by all chats."
_IMAGE_TYPES = {"image_url", "input_image", "image"}


def _text(value):
    if value is None:
        return ""
    if type(value) is str:
        return value
    if type(value) is list:
        parts = []
        for item in value:
            if type(item) is str:
                parts.append(item)
            elif type(item) is dict:
                if type(item.get("text")) is str:
                    parts.append(item["text"])
                elif type(item.get("content")) is str:
                    parts.append(item["content"])
                elif type(item.get("summary")) is str:
                    parts.append(item["summary"])
            else:
                parts.append(str(item))
        return "\n".join(part for part in parts if part)
    if type(value) is dict:
        if type(value.get("text")) is str:
            return value["text"]
        if type(value.get("summary")) in (str, list):
            return _text(value.get("summary"))
        return json.dumps(value, ensure_ascii=False, indent=2)
    return str(value)


def _pretty(value):
    if type(value) is str:
        stripped = value.strip()
        if stripped[:1] in "{[":
            try:
                value = json.loads(stripped)
            except json.JSONDecodeError:
                return value
        else:
            return value
    if type(value) in (dict, list):
        return json.dumps(value, ensure_ascii=False, indent=2)
    return _text(value)


def _images(content):
    found = []
    if type(content) is not list:
        return found
    for part in content:
        if type(part) is not dict or part.get("type") not in _IMAGE_TYPES:
            continue
        url = part.get("image_url") or part.get("url") or ""
        if type(url) is dict:
            url = url.get("url") or ""
        if type(url) is str and url:
            found.append(url)
        elif part.get("type") == "image":
            found.append("")
    return found


def _tool_name(name, arguments):
    name = name or "tool"
    if name != "tool_call":
        return name
    parsed = arguments
    if type(parsed) is str:
        try:
            parsed = json.loads(parsed)
        except json.JSONDecodeError:
            return name
    if type(parsed) is dict and type(parsed.get("calls")) is list:
        found = []
        for item in parsed["calls"]:
            if type(item) is dict and item.get("name"):
                found.append(item["name"])
        if found:
            return ", ".join(found)
    return name


def _call_fields(call):
    if type(call) is not dict:
        return {"name": "tool", "arguments": _pretty(call), "id": ""}
    fn = call.get("function") if type(call.get("function")) is dict else {}
    name = call.get("name") or fn.get("name") or "tool"
    arguments = call.get("arguments")
    if arguments in (None, ""):
        arguments = fn.get("arguments")
    return {
        "name": _tool_name(name, arguments),
        "arguments": _pretty(arguments),
        "id": call.get("id") or call.get("call_id") or "",
    }


def _message(item):
    if type(item) is not dict:
        return [{"kind": "other", "title": "message", "body": _text(item), "images": []}]
    kind = item.get("type") or item.get("role") or "message"
    if kind == "reasoning":
        body = _text(item.get("summary"))
        extra = item.get("encrypted_content")
        if extra and not body:
            body = "encrypted reasoning"
        return [{
            "kind": "reasoning",
            "title": "Reasoning",
            "body": body,
            "images": [],
            "extra": extra or "",
        }]
    if kind == "function_call":
        return [{
            "kind": "tool_call",
            "title": _tool_name(item.get("name"), item.get("arguments")),
            "body": _pretty(item.get("arguments")),
            "id": item.get("call_id") or item.get("id") or "",
            "images": [],
        }]
    if kind == "function_call_output":
        return [{
            "kind": "tool_result",
            "title": "result",
            "body": _pretty(item.get("output")),
            "id": item.get("call_id") or "",
            "images": [],
        }]
    role = item.get("role") or kind
    content = item.get("content")
    body = _text(content)
    images = _images(content)
    title = role or "message"
    memory = None
    if role == "user":
        stripped = (body or "").strip()
        if stripped.startswith("<working_memory>"):
            match = _WORKING_MEMORY.search(body or "")
            memory = match.group(1).strip() if match else ""
            title = "working memory"
            body = ((body or "")[match.end():] if match else "").strip()
        elif stripped.startswith(_NOTES_PREFIX):
            title = "notes"
        elif stripped.startswith("Unread messages remain in chat history"):
            title = "unread notice"
    if role == "tool":
        title = item.get("name") or "tool result"
        role = "tool_result"
    out = {
        "kind": role if role in {"user", "assistant", "system", "tool_result"} else (
            title if title in {"working memory", "notes", "unread notice"} else "other"
        ),
        "title": title,
        "body": body,
        "images": images,
    }
    if memory is not None:
        out["memory"] = memory
        out["kind"] = "memory"
    if title == "notes":
        out["kind"] = "notes"
    if title == "unread notice":
        out["kind"] = "unread"
    rows = [out]
    for call in item.get("tool_calls") or []:
        fields = _call_fields(call)
        rows.append({
            "kind": "tool_call",
            "title": fields["name"],
            "body": fields["arguments"],
            "id": fields["id"],
            "images": [],
        })
    return rows


def _output(message):
    if type(message) is not dict:
        return None
    calls = [_call_fields(call) for call in (message.get("tool_calls") or [])]
    reasoning = message.get("reasoning")
    if reasoning in (None, "", []):
        reasoning = message.get("reasoning_content")
    if reasoning in (None, "", []):
        reasoning = message.get("reasoning_details")
    extra = {
        key: value
        for key, value in message.items()
        if key not in {
            "role", "content", "tool_calls", "reasoning", "reasoning_content",
            "reasoning_details", "finish_reason", "usage",
        }
    }
    return {
        "role": message.get("role") or "assistant",
        "body": _text(message.get("content")),
        "images": _images(message.get("content")),
        "tool_calls": calls,
        "reasoning": _pretty(reasoning) if reasoning not in (None, "", []) else "",
        "finish": message.get("finish_reason") or "",
        "extra": extra,
    }


def _when(ts):
    if type(ts) not in (int, float):
        return ""
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def _usage(raw):
    if type(raw) is not dict:
        return {}
    kept = {}
    for key in (
        "input_tokens",
        "output_tokens",
        "reasoning_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "prompt_tokens",
        "total_tokens",
    ):
        value = raw.get(key)
        if type(value) in (int, float):
            kept[key] = int(value)
    return kept


def _tool_label(tool):
    if type(tool) is str:
        return tool or "tool"
    if type(tool) is not dict:
        return "tool"
    if tool.get("name"):
        return tool["name"]
    function = tool.get("function")
    if type(function) is dict and function.get("name"):
        return function["name"]
    return tool.get("type") or "tool"


def apply_system_delta(old, delta):
    lines = old.splitlines(keepends=True)
    for item in reversed(delta):
        lines[item["i1"]:item["i2"]] = item["lines"]
    return "".join(lines)


def resolve_system_prompt(previous, source):
    if type(source) is not dict:
        return previous or ""
    if type(source.get("system_prompt")) is str:
        return source["system_prompt"]
    if source.get("system_diff"):
        return apply_system_delta(previous or "", source["system_diff"])
    if source.get("system_same"):
        return previous or ""
    return previous or ""


def _incomplete(source, tools, system):
    messages = source.get("messages") if type(source.get("messages")) is list else []
    n_messages = source.get("n_messages")
    if type(n_messages) is int and n_messages != len(messages):
        return True
    if tools and type(tools[0]) is str:
        return True
    prompt = system or ""
    if "…[" in prompt and " chars]" in prompt:
        return True
    return False


def normalize(record, index, system):
    source = record.get("input") if type(record.get("input")) is dict else {}
    raw_messages = source.get("messages") if type(source.get("messages")) is list else []
    tools = source.get("tools") if type(source.get("tools")) is list else []
    messages = []
    names = {}
    for item in raw_messages:
        for message in _message(item):
            if message.get("kind") == "tool_call" and message.get("id"):
                names[message["id"]] = message.get("title") or "tool"
            if message.get("kind") == "tool_result" and names.get(message.get("id")):
                message = dict(message)
                message["title"] = names[message["id"]]
            messages.append(message)
    error = record.get("error") if type(record.get("error")) is dict else None
    used = source.get("used") if type(source.get("used")) is dict else {}
    return {
        "n": index + 1,
        "when": _when(record.get("ts")),
        "model": record.get("model") or "",
        "provider": record.get("provider") or "",
        "session_id": record.get("session_id") or "",
        "turn_id": record.get("turn_id") or "",
        "api_call": record.get("api_call_count"),
        "finish": record.get("finish_reason") or "",
        "error": error,
        "usage": _usage(record.get("usage")),
        "system": system or "",
        "system_same": bool(source.get("system_same")),
        "system_diff": source.get("system_diff") if type(source.get("system_diff")) is list else [],
        "tools": [{"name": _tool_label(item), "schema": item} for item in tools],
        "messages": messages,
        "n_messages": source.get("n_messages") if type(source.get("n_messages")) is int else len(raw_messages),
        "used": used,
        "wire": source.get("wire") if type(source.get("wire")) is dict else {},
        "incomplete": _incomplete(source, tools, system),
        "mismatch": record.get("config_mismatch") if type(record.get("config_mismatch")) is list else [],
        "output": _output(record.get("output")),
    }


def _preview(messages):
    skip_prefix = (
        "Current chat ",
        "Messages fetched",
        "This turn is ",
        "You have working",
        "Earlier turns",
        "<working_memory>",
        "Unread messages remain",
        "[System:",
        "[CONTEXT COMPACTION",
    )
    found = ""
    for message in messages:
        if message.get("kind") != "user" or not message.get("body"):
            continue
        body = message["body"].strip()
        if body.startswith("[CONTEXT COMPACTION"):
            continue
        for line in body.splitlines():
            line = line.strip()
            if not line or line.startswith("["):
                continue
            if line.startswith(skip_prefix):
                continue
            if line.startswith("#"):
                continue
            if " - station - " in line:
                continue
            found = line[:140]
            break
    return found


def group_turns(records):
    turns = []
    current = None

    def close():
        nonlocal current
        if current is None:
            return
        first = current["steps"][0]
        current["preview"] = _preview(first["messages"]) or "Turn"
        current["end"] = current["steps"][-1]["when"]
        turns.append(current)
        current = None

    for record in records:
        turn_id = record["turn_id"] or ("call-%s" % record["n"])
        if current is None or current["id"] != turn_id:
            close()
            current = {
                "id": turn_id,
                "when": record["when"],
                "model": record["model"],
                "provider": record["provider"],
                "steps": [],
            }
        current["steps"].append({
            "n": len(current["steps"]) + 1,
            "when": record["when"],
            "api": record["api_call"],
            "finish": record["finish"],
            "error": record["error"],
            "usage": record["usage"],
            "model": record["model"],
            "provider": record["provider"],
            "system": record["system"],
            "system_same": record["system_same"],
            "system_diff": record["system_diff"],
            "tools": record["tools"],
            "messages": record["messages"],
            "n_messages": record["n_messages"],
            "used": record["used"],
            "wire": record["wire"],
            "incomplete": record["incomplete"],
            "mismatch": record["mismatch"],
            "output": record["output"],
        })
    close()
    return turns


def load_records(path):
    records = []
    system = None
    text = path.read_text(encoding="utf-8")
    for line_no, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SystemExit("%s:%d is not JSON: %s" % (path, line_no, exc))
        if type(record) is not dict:
            raise SystemExit("%s:%d is not an object" % (path, line_no))
        source = record.get("input") if type(record.get("input")) is dict else {}
        system = resolve_system_prompt(system, source)
        records.append(normalize(record, len(records), system))
    return records


def find_default():
    root = Path.cwd()
    found = sorted(root.glob("fs/**/anya/llm_history.jsonl"), key=lambda item: item.stat().st_mtime, reverse=True)
    if not found:
        raise SystemExit("no llm_history.jsonl under ./fs — pass the file path")
    return found[0]


def render(turns, source):
    payload = json.dumps(turns, ensure_ascii=False).replace("<", "\\u003c")
    title = "LLM history · %s" % source.name
    steps = sum(len(turn["steps"]) for turn in turns)
    html = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
  :root {
    color-scheme: light;
    --bg: #f2f2f7;
    --ink: #1c1c1e;
    --muted: #8e8e93;
    --line: rgba(60,60,67,.12);
    --card: #fff;
    --fill: #e5e5ea;
    --accent: #007aff;
    --accent-soft: #e8f1ff;
    --user: #007aff;
    --memory: #ff9f0a;
    --notes: #8e8e93;
    --call: #5856d6;
    --result: #34c759;
    --reason: #ff9f0a;
    --reply: #34c759;
    --unread: #ff3b30;
    --error: #ff3b30;
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; }
  body { margin: 0; height: 100vh; overflow: hidden; color: var(--ink); background: var(--bg); font: 13px/1.4 -apple-system, BlinkMacSystemFont, "SF Pro Text", "Helvetica Neue", sans-serif; }
  button, input { font: inherit; color: inherit; }
  .layout { display: grid; grid-template-columns: 300px 1fr; height: 100vh; }
  .layout.shut { grid-template-columns: 0 1fr; }
  nav { display: flex; flex-direction: column; background: #fff; min-width: 0; overflow: hidden; border-right: 1px solid var(--line); }
  .layout.shut nav { visibility: hidden; }
  .side-head { display: flex; align-items: center; gap: 10px; padding: 14px 14px 12px; }
  .side-head h1 { margin: 0; font-size: 17px; font-weight: 650; letter-spacing: -0.03em; }
  #source { display: block; margin-top: 1px; color: var(--muted); font-size: 12px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  #nav-toggle, #nav-open { border: 0; background: var(--fill); color: var(--ink); border-radius: 50%; width: 30px; height: 30px; cursor: pointer; flex: none; display: grid; place-items: center; padding: 0; }
  #nav-toggle:hover, #nav-open:hover { background: #d1d1d6; }
  #nav-open { display: none; position: absolute; top: 10px; left: 10px; z-index: 2; background: #fff; box-shadow: 0 1px 4px rgba(0,0,0,.08); }
  .layout.shut #nav-open { display: grid; }
  .side-meta { margin: 0 12px 10px; padding: 12px; background: var(--bg); border-radius: 14px; }
  .side-meta .kicker { margin: 0 0 4px; color: var(--muted); font-size: 11px; font-weight: 600; }
  .side-meta .ask { margin: 0 0 6px; font-size: 15px; line-height: 1.3; font-weight: 650; letter-spacing: -0.02em; }
  .side-meta .detail { margin: 0; color: var(--muted); font-size: 12px; line-height: 1.45; }
  .nav-bar { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 4px 16px 6px; color: var(--muted); font-size: 12px; font-weight: 600; }
  .nav-bar button { border: 0; background: transparent; color: var(--accent); cursor: pointer; padding: 2px 0; font-size: 12px; font-weight: 500; }
  .tree { padding: 0 8px 16px; overflow: auto; min-height: 0; flex: 1; }
  .row { display: flex; align-items: center; gap: 2px; border-radius: 12px; min-width: 0; }
  .row:hover { background: #f2f2f7; }
  .row:has(.label.on) { background: var(--accent-soft); }
  .twist, .spacer { width: 22px; height: 36px; flex: none; border: 0; background: transparent; color: var(--muted); padding: 0; }
  .twist { cursor: pointer; position: relative; }
  .twist::before { content: ""; position: absolute; left: 8px; top: 14px; border: 4px solid transparent; border-left-color: #c7c7cc; }
  .twist.open::before { left: 6px; top: 16px; border: 4px solid transparent; border-top-color: #c7c7cc; }
  .label { flex: 1; min-width: 0; display: flex; align-items: center; gap: 8px; border: 0; background: transparent; text-align: left; padding: 8px 10px 8px 2px; cursor: pointer; border-radius: 12px; }
  .label .name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 14px; font-weight: 500; }
  .label.on .name { color: var(--accent); font-weight: 650; }
  .label .meta { margin-left: auto; color: var(--muted); font-size: 12px; flex: none; }
  .kids { margin: 0 0 4px 10px; }
  .kids .row { border-radius: 10px; }
  .kids .label { padding: 6px 10px 6px 2px; }
  .kids .label .name { font-size: 13px; font-weight: 450; color: #3a3a3c; }
  .kids .label.on .name { color: var(--accent); font-weight: 650; }
  main { position: relative; min-width: 0; min-height: 0; overflow: hidden; padding: 10px; display: flex; flex-direction: column; }
  #view { min-height: 0; flex: 1; display: flex; flex-direction: column; }
  .layout.shut main { padding-left: 48px; }
  .banner { background: #fff4e5; color: #9a5b00; border-radius: 12px; padding: 8px 12px; margin: 0 0 8px; font-size: 13px; }
  .pair { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; align-items: stretch; min-height: 0; flex: 1; }
  .pane { background: #fff; border-radius: 16px; overflow: auto; min-width: 0; min-height: 0; box-shadow: 0 0 0 1px var(--line); }
  .pane h3.pane-title { position: sticky; top: 0; z-index: 1; margin: 0; padding: 12px 14px 8px; font-size: 13px; font-weight: 650; letter-spacing: -0.01em; background: rgba(255,255,255,.92); backdrop-filter: blur(12px); }
  .pane .filters { display: flex; flex-wrap: wrap; gap: 6px; padding: 0 12px 10px; background: rgba(255,255,255,.92); border-bottom: 1px solid var(--line); }
  .filters button { border: 0; background: var(--fill); color: #3a3a3c; border-radius: 999px; padding: 4px 10px; font-size: 12px; cursor: pointer; }
  .filters button.on { background: var(--ink); color: #fff; }
  .pane .stack { padding: 10px; }
  .card { background: var(--bg); border-radius: 14px; margin: 0 0 8px; overflow: hidden; }
  .card header { display: flex; justify-content: space-between; gap: 8px; padding: 9px 12px 0; }
  .card header b { font-size: 12px; font-weight: 650; color: var(--muted); }
  .card header span { color: var(--muted); font-size: 12px; }
  .card .body { padding: 4px 12px 12px; white-space: pre-wrap; word-break: break-word; }
  .card pre { margin: 0; white-space: pre-wrap; word-break: break-word; font: 12px/1.45 ui-monospace, SFMono-Regular, Menlo, monospace; }
  .card.user { background: var(--accent); color: #fff; }
  .card.user header b, .card.user header span { color: rgba(255,255,255,.72); }
  .card.tool_call { background: #f3f0ff; }
  .card.tool_result { background: #eefaf1; }
  .card.reasoning { background: #fff6e8; }
  .card.memory { background: #fff8eb; }
  .card.error { background: #ffeceb; }
  .card img { display: block; max-width: 100%; border-radius: 10px; margin-top: 8px; }
  details.fold { margin: 0; }
  details.fold summary { cursor: pointer; padding: 8px 12px; color: var(--muted); font-size: 12px; }
  .tool-grid { display: grid; gap: 6px; padding: 0 10px 10px; }
  .tool-grid details { background: #fff; border-radius: 10px; }
  .tool-grid summary { cursor: pointer; padding: 8px 10px; font-weight: 600; }
  .tool-grid pre { padding: 0 10px 10px; }
  .empty { color: var(--muted); padding: 8px 4px 12px; }
  @media (max-width: 860px) {
    .layout, .layout.shut { grid-template-columns: 1fr; }
    nav { position: absolute; z-index: 3; width: min(320px, 88vw); top: 0; bottom: 0; box-shadow: 8px 0 28px rgba(0,0,0,.12); }
    .layout.shut nav { display: none; }
    .pair { grid-template-columns: 1fr; }
    .layout.shut main { padding-left: 10px; padding-top: 48px; }
  }
</style>
</head>
<body>
<div class="layout" id="layout">
  <nav>
    <div class="side-head">
      <button id="nav-toggle" type="button" aria-expanded="true" title="Hide contents"><svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M2.5 4h11M2.5 8h11M2.5 12h11" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg></button>
      <div>
        <h1>LLM history</h1>
        <span id="source"></span>
      </div>
    </div>
    <div class="side-meta" id="meta"></div>
    <div class="nav-bar"><span>Turns</span><button type="button" id="fold-all">Collapse all</button></div>
    <div class="tree" id="list"></div>
  </nav>
  <main>
    <button id="nav-open" type="button" title="Show contents"><svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M2.5 4h11M2.5 8h11M2.5 12h11" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg></button>
    <div id="view"></div>
  </main>
</div>
<script>
const SOURCE = __SOURCE__;
const TURNS = __PAYLOAD__;
const KINDS = [
  ["all", "All"],
  ["system", "System"],
  ["tools", "Tools"],
  ["memory", "Memory"],
  ["notes", "Notes"],
  ["user", "User"],
  ["assistant", "Assistant"],
  ["tool_call", "Calls"],
  ["tool_result", "Results"],
  ["reasoning", "Reasoning"],
  ["unread", "Unread"]
];

function esc(value) {
  return String(value == null ? "" : value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

function usageText(usage) {
  if (!usage) return "";
  const parts = [];
  if (usage.input_tokens != null) parts.push("in " + usage.input_tokens);
  if (usage.output_tokens != null) parts.push("out " + usage.output_tokens);
  if (usage.reasoning_tokens) parts.push("reason " + usage.reasoning_tokens);
  if (usage.cache_read_tokens) parts.push("cache " + usage.cache_read_tokens);
  return parts.join(" · ");
}

function card(kind, title, body, meta, images, extra) {
  const pics = (images || []).filter(Boolean).map(url => '<img alt="" src="' + esc(url) + '">').join("");
  const more = extra ? '<details class="fold"><summary>Encrypted reasoning</summary><pre>' + esc(extra) + '</pre></details>' : "";
  const text = body ? (kind === "tool_call" || kind === "tool_result" || kind === "system" || kind === "wire" || kind === "tools" ? "<pre>" + esc(body) + "</pre>" : esc(body)) : "";
  if (!text && !pics && !more) return "";
  return '<article class="card ' + kind + '"><header><b>' + esc(title) + '</b><span>' + esc(meta || "") + '</span></header><div class="body">' + text + pics + more + '</div></article>';
}

function toolsCard(tools) {
  if (!tools || !tools.length) return '<p class="empty">No tools in this request.</p>';
  const items = tools.map(tool => {
    const schema = tool.schema;
    const body = typeof schema === "string" ? schema : JSON.stringify(schema, null, 2);
    return '<details><summary>' + esc(tool.name || "tool") + '</summary><pre>' + esc(body) + '</pre></details>';
  }).join("");
  return '<article class="card tools"><header><b>Tools</b><span>' + tools.length + '</span></header><div class="tool-grid">' + items + '</div></article>';
}

function matchFilter(kind, filter) {
  if (filter === "all") return true;
  if (filter === "assistant") return kind === "assistant" || kind === "reply";
  return kind === filter;
}

let turnIndex = TURNS.length ? TURNS.length - 1 : 0;
let stepIndex = 0;
let filter = "all";
const openTurns = new Set(TURNS.length ? [TURNS.length - 1] : []);
let navOpen = window.innerWidth > 860;

function currentStep() {
  const turn = TURNS[turnIndex];
  if (!turn) return null;
  if (stepIndex >= turn.steps.length) stepIndex = turn.steps.length - 1;
  return turn.steps[stepIndex];
}

function previousSystem() {
  if (stepIndex > 0) return TURNS[turnIndex].steps[stepIndex - 1].system || "";
  if (turnIndex > 0) {
    const prev = TURNS[turnIndex - 1];
    return prev.steps[prev.steps.length - 1].system || "";
  }
  return "";
}

function formatSystemDiff(prev, diff) {
  const lines = String(prev || "").split(/(?<=\n)/);
  const out = [];
  (diff || []).forEach(item => {
    lines.slice(item.i1, item.i2).forEach(line => out.push("- " + String(line).replace(/\n$/, "")));
    (item.lines || []).forEach(line => out.push("+ " + String(line).replace(/\n$/, "")));
  });
  return out.join("\n");
}

function renderInput(step) {
  let html = "";
  if (matchFilter("system", filter)) {
    const meta = step.system_diff && step.system_diff.length
      ? "changed · " + (step.system || "").length + " chars"
      : (step.system_same ? "unchanged · " : "") + (step.system || "").length + " chars";
    html += card("system", "System prompt", step.system, meta);
  }
  if (step.system_diff && step.system_diff.length && matchFilter("system", filter)) {
    html += card("system", "System prompt diff", formatSystemDiff(previousSystem(), step.system_diff));
  }
  if (matchFilter("tools", filter)) {
    html += toolsCard(step.tools);
  }
  if (step.used && Object.keys(step.used).length && filter === "all") {
    html += card("wire", "Wire settings", JSON.stringify(step.used, null, 2));
  }
  if (step.wire && Object.keys(step.wire).length && filter === "all") {
    html += card("wire", "Other request fields", JSON.stringify(step.wire, null, 2));
  }
  let shown = 0;
  (step.messages || []).forEach((message, index) => {
    const kind = message.kind || "other";
    if (!matchFilter(kind, filter)) return;
    shown += 1;
    const title = message.title || kind;
    const body = kind === "memory" ? ((message.memory || "") + (message.body ? "\n\n" + message.body : "")) : (message.body || "");
    html += card(kind, title, body, "#" + (index + 1), message.images, message.extra);
  });
  if (!html) html = '<p class="empty">No input parts match this filter.</p>';
  else if (!shown && filter !== "all" && filter !== "system" && filter !== "tools") html += '<p class="empty">No messages match this filter.</p>';
  return html;
}

function renderOutput(step) {
  let html = "";
  if (step.error) {
    html += card("error", "Error", [step.error.type, step.error.message, step.error.status_code].filter(Boolean).join("\n"));
  }
  const output = step.output;
  if (!output && !step.error) return '<p class="empty">No output stored.</p>';
  if (output) {
    if (output.reasoning) {
      html += card("reasoning", "Reasoning", output.reasoning);
    }
    if (output.body || (output.images || []).length) {
      html += card("reply", "Assistant", output.body, output.finish || step.finish, output.images);
    }
    (output.tool_calls || []).forEach(tool => {
      html += card("tool_call", "Call · " + (tool.name || "tool"), tool.arguments, tool.id || "");
    });
    if (output.extra && Object.keys(output.extra).length) {
      html += card("wire", "Other output fields", JSON.stringify(output.extra, null, 2));
    }
  }
  if (!html) html = '<p class="empty">No output stored.</p>';
  return html;
}

function show(nextTurn, nextStep) {
  turnIndex = nextTurn;
  stepIndex = nextStep || 0;
  openTurns.add(turnIndex);
  const turn = TURNS[turnIndex];
  const step = currentStep();
  const chips = [
    step.when,
    step.model,
    step.provider,
    step.used && step.used.reasoning_effort ? "effort " + step.used.reasoning_effort : "",
    "call " + (step.api == null ? step.n : step.api),
    (step.n_messages || (step.messages || []).length) + " messages",
    (step.tools || []).length + " tools",
    step.finish || (step.error ? "error" : ""),
    usageText(step.usage)
  ];
  document.getElementById("meta").innerHTML = '<p class="kicker">Turn ' + (turnIndex + 1) + " · Step " + step.n + " of " + turn.steps.length + '</p><p class="ask">' + esc(turn.preview) + '</p><p class="detail">' + chips.filter(Boolean).map(esc).join(" · ") + '</p>';
  let html = "";
  if (step.incomplete) {
    html += '<div class="banner">This stored call is incomplete. The recorder kept a shortened input or output, so the full prompt is not in the log.</div>';
  }
  if (step.mismatch && step.mismatch.length) {
    html += '<div class="banner">Config mismatch: ' + esc(step.mismatch.map(item => item.key + " intended " + item.intended + ", used " + item.used).join("; ")) + '</div>';
  }
  html += '<div class="pair"><section class="pane input"><h3 class="pane-title">Input</h3>';
  html += '<div class="filters">' + KINDS.map(item => '<button type="button" data-filter="' + item[0] + '" class="' + (filter === item[0] ? "on" : "") + '">' + item[1] + '</button>').join("") + '</div>';
  html += '<div class="stack">' + renderInput(step) + '</div></section>';
  html += '<section class="pane output"><h3 class="pane-title">Output</h3><div class="stack">' + renderOutput(step) + '</div></section></div>';
  document.getElementById("view").innerHTML = html;
  renderTree();
}

function renderTree() {
  document.getElementById("list").innerHTML = TURNS.map((turn, index) => {
    const open = openTurns.has(index);
    const title = (index + 1) + ". " + turn.preview;
    const steps = turn.steps.map((step, sIndex) => {
      const on = turnIndex === index && stepIndex === sIndex ? " on" : "";
      const label = "Step " + step.n + " · " + (step.finish || (step.error ? "error" : "step"));
      return '<div class="row"><span class="spacer"></span><button type="button" class="label' + on + '" data-t="' + index + '" data-s="' + sIndex + '" title="' + esc(label) + '"><span class="name">' + esc(label) + '</span><span class="meta">' + esc(step.when.slice(11, 16)) + '</span></button></div>';
    }).join("");
    const turnOn = turnIndex === index ? " on" : "";
    return '<div class="node"><div class="row"><button type="button" class="twist' + (open ? " open" : "") + '" data-act="turn" data-i="' + index + '"></button><button type="button" class="label' + turnOn + '" data-t="' + index + '" data-s="0" title="' + esc(title) + '"><span class="name">' + esc(title) + '</span><span class="meta">' + turn.steps.length + '</span></button></div><div class="kids"' + (open ? "" : " hidden") + '>' + steps + '</div></div>';
  }).join("");
  document.getElementById("fold-all").textContent = openTurns.size ? "Collapse all" : "Expand all";
}

const sourceEl = document.getElementById("source");
sourceEl.textContent = SOURCE.split("/").pop() + " · " + TURNS.length + " turns · __STEPS__ steps";
sourceEl.title = SOURCE;
document.getElementById("list").addEventListener("click", (event) => {
  const twist = event.target.closest(".twist");
  if (twist) {
    const index = Number(twist.dataset.i);
    if (openTurns.has(index)) openTurns.delete(index);
    else openTurns.add(index);
    renderTree();
    return;
  }
  const button = event.target.closest("button.label");
  if (!button) return;
  show(Number(button.dataset.t), Number(button.dataset.s));
  if (window.innerWidth <= 860) setNav(false);
});
document.getElementById("view").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-filter]");
  if (!button) return;
  filter = button.dataset.filter;
  show(turnIndex, stepIndex);
});
function setNav(open) {
  navOpen = open;
  document.getElementById("layout").classList.toggle("shut", !navOpen);
  document.getElementById("nav-toggle").setAttribute("aria-expanded", navOpen ? "true" : "false");
}
document.getElementById("nav-toggle").addEventListener("click", () => setNav(!navOpen));
document.getElementById("nav-open").addEventListener("click", () => setNav(true));
document.getElementById("fold-all").addEventListener("click", () => {
  if (openTurns.size) openTurns.clear();
  else TURNS.forEach((_, index) => openTurns.add(index));
  renderTree();
});
if (!navOpen) setNav(false);
if (TURNS.length) show(TURNS.length - 1, TURNS[TURNS.length - 1].steps.length - 1);
else renderTree();
</script>
</body>
</html>
"""
    return (
        html.replace("__TITLE__", title.replace("<", ""))
        .replace("__SOURCE__", json.dumps(str(source)))
        .replace("__PAYLOAD__", payload)
        .replace("__STEPS__", str(steps))
    )


def main():
    parser = argparse.ArgumentParser(description="Render llm_history.jsonl as HTML")
    parser.add_argument("path", nargs="?", help="llm_history.jsonl (newest under ./fs when omitted)")
    parser.add_argument("-o", "--output", help="HTML path (default: beside the jsonl)")
    args = parser.parse_args()
    source = Path(args.path).expanduser() if args.path else find_default()
    if not source.is_file():
        raise SystemExit("not a file: %s" % source)
    records = load_records(source)
    turns = group_turns(records)
    output = Path(args.output).expanduser() if args.output else source.with_suffix(".html")
    output.write_text(render(turns, source), encoding="utf-8")
    steps = sum(len(turn["steps"]) for turn in turns)
    print("%s (%d turns, %d steps) -> %s" % (source, len(turns), steps, output))


if __name__ == "__main__":
    try:
        main()
    except BrokenPipeError:
        sys.exit(0)
