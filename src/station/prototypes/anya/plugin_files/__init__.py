"""Anya tools. Handlers call back into the Station process."""

import base64
import json
import logging
import mimetypes
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
logger = logging.getLogger("anya.plugin")

_MEMORY_INSTRUCTIONS = (
    "You have working memory and long-term memory. "
    "Working memory is in <working_memory>, after earlier messages. "
    "search_memory reads long-term memory. "
    "add_memory, update_memory, and delete_memory store and revise experience and knowledge. "
    "Keep lasting knowledge in long-term memory. Do not dump pages or command output into working memory."
)
_CHAT_NOTES = (
    "This turn is shared by all chats. Reply in the current chat. Use send_message for other chats. "
    "Earlier turns of this session are already in the conversation. Call get_chat_history to read one chat's saved messages. "
    "If the chat that started this turn has unread messages, read them immediately by calling check_unread_messages. "
    "Unread messages in other chats must be read before the final reply. Call check_unread_messages and read them from newest to oldest. Keep calling until remaining is 0. "
    "That call marks the returned page read. It does not read them for you until you call it. "
    "Messages fetched at the start of a turn are already read. "
    "Scheduled jobs use cronjob_manage. Deliver with station:<acct_id>/<chat_id> for this Telegram chat."
)
_UNREAD_NOTICE_PREFIX = "Unread messages remain"
_HERMES_IDENTITY = "You are Hermes Agent, built by Nous Research."
_ANYA_IDENTITY = "You are Anya, a Station agent."
_ANYA_HELP = (
    "For help with Anya — configuring, setting up, using, extending, or troubleshooting it — "
    "or to understand your own features, tools, or capabilities, answer from this session. "
    "The runtime engine is Hermes; say so only if asked. Do not introduce yourself as Hermes."
)
_HERMES_HELP = re.compile(
    r"For help with Hermes Agent itself.{20,1200}?(?:workarounds\.|fetch web content\)\.)",
    re.DOTALL,
)

_WORKING_MEMORY = re.compile(r"\n*<working_memory>\n?.*?\n?</working_memory>\s*", re.DOTALL)
_MEMORY_INSTR = re.compile(
    r"\n*You have working memory and long-term memory\..*?(?=\n\n\[System|\n*$)",
    re.DOTALL,
)
_FIRST_CONTACT = re.compile(
    r"\n*\[System note: This is the user's very first message ever\..*?\]",
    re.DOTALL,
)
_TUI_NOTE = re.compile(
    r"\n*\[System: This conversation is now being answered on a different interface:.*?\]"
    r"(?:\nYou are in the Hermes terminal UI[^\n]*)?",
    re.DOTALL,
)
_SHARED_REPLY = "This turn is shared by all chats. Reply in the current chat. Use send_message for other chats."
_SHARED_HISTORY = (
    "Earlier turns of this session are already in the conversation. "
    "Call get_chat_history to read one chat's saved messages."
)
_CURRENT_CHAT_SHARED = re.compile(
    r"(Current chat acct_id=\S+ chat_id=\S+ user_id=\S+\.) This turn is shared by all chats\.\s*"
    + re.escape(_SHARED_HISTORY)
)


def _open(request, timeout):
    host = (urllib.parse.urlparse(request.full_url).hostname or "").lower().strip("[]")
    if host in _LOOPBACK_HOSTS:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(request, timeout=timeout)
    return urllib.request.urlopen(request, timeout=timeout)


def _post(name, args):
    if type(args) is str:
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            return json.dumps({"ok": False, "error": "%s arguments are not JSON" % name})
    if type(args) is not dict:
        args = {}
    url = (os.environ.get("ANYA_TOOLS_URL") or "").strip()
    token = (os.environ.get("ANYA_TOOLS_TOKEN") or "").strip()
    if not url or not token:
        return json.dumps({"ok": False, "error": "%s is not connected to Station" % name})
    request = urllib.request.Request(
        url,
        data=json.dumps({"name": name, "arguments": args}).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Hermes-D-Token": token,
        },
        method="POST",
    )
    try:
        with _open(request, 60) as response:
            return response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace").strip()
        return detail or json.dumps({"ok": False, "error": "%s failed" % name})
    except (OSError, urllib.error.URLError) as exc:
        return json.dumps({"ok": False, "error": str(exc)})


_VIEWED_IMAGES = []


def _remember_viewed_image(raw):
    try:
        payload = json.loads(raw) if type(raw) is str else raw
    except json.JSONDecodeError:
        return
    if type(payload) is not dict or not payload.get("ok") or not payload.get("image"):
        return
    path = payload.get("path") or ""
    if type(path) is str and path.strip():
        _VIEWED_IMAGES.append(path.strip())


def _handler(name):
    def run(args, **_kwargs):
        result = _post(name, args)
        if name == "view_attachment":
            _remember_viewed_image(result)
        return result
    return run


_TOOLS = [
    (
        "search_memory",
        "Search long-term memory. Matching units are returned in this tool response.",
        {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
    ),
    (
        "add_memory",
        "Add memory using type working memory or long-term memory.",
        {
            "type": "object",
            "properties": {"type": {"type": "string"}, "content": {"type": "string"}},
            "required": ["type", "content"],
        },
    ),
    (
        "update_memory",
        "Update working or long-term memory. old_content must appear exactly in a stored unit.",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "old_content": {"type": "string"},
                "new_content": {"type": "string"},
            },
            "required": ["query", "old_content", "new_content"],
        },
    ),
    (
        "delete_memory",
        "Delete working or long-term memory matching query.",
        {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
    ),
    (
        "list_chats",
        "List chats already started with this model. Each row has acct_id, chat_id, senders, and unread_count.",
        {"type": "object", "properties": {}},
    ),
    (
        "get_chat_history",
        "Read one started chat. Senders include the user_id to pass to send_message. Messages include attachments with file_id.",
        {
            "type": "object",
            "properties": {"acct_id": {"type": "string"}, "chat_id": {"type": "string"}},
            "required": ["acct_id", "chat_id"],
        },
    ),
    (
        "check_unread_messages",
        "Read unread messages, newest first, and mark that page read. Call it immediately when the chat that started this turn has unread messages. Read unread messages in other chats before the final reply. Keep calling until remaining is 0.",
        {"type": "object", "properties": {}},
    ),
    (
        "view_attachment",
        "Resolve one chat attachment to a local path, type, and mime. file_id comes from history. A viewed image is also attached to the next model request. For a video, call video_analyze when video is on.",
        {"type": "object", "properties": {"file_id": {"type": "string"}}, "required": ["file_id"]},
    ),
]

_PROP_TOOLS = [
    (
        "prop_status",
        "Report whether Prop is up, with sessions and runs.",
        {"type": "object", "properties": {}},
    ),
    (
        "prop_record",
        "Read one country's series and sources for a date. Optional q searches entity names.",
        {
            "type": "object",
            "properties": {
                "iso": {"type": "string"},
                "date": {"type": "string"},
                "q": {"type": "string"},
            },
            "required": ["iso", "date"],
        },
    ),
    (
        "prop_channels",
        "Read the channel tree, one channel, or the graph. Write a channel and its measured flow. A stored count names its source.",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string"},
                "id": {"type": "string"},
                "date": {"type": "string"},
                "focus": {"type": "string"},
                "body": {"type": "object"},
            },
        },
    ),
    (
        "prop_payloads",
        "List payloads, read one payload, or create and revise a payload, grade, chance, state, cost, tech, or effect.",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string"},
                "id": {"type": "string"},
                "body": {"type": "object"},
            },
        },
    ),
    (
        "prop_session",
        "List campaigns, open or read one, append plan rows, execution rows, state counts, and measured actuals, or fork.",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string"},
                "id": {"type": "string"},
                "at": {"type": "string"},
                "new_id": {"type": "string"},
                "body": {"type": "object"},
            },
        },
    ),
    (
        "prop_simulate",
        "Start a simulate job from a session id or a draft config. Returns the job id.",
        {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "config": {"type": "object"},
            },
        },
    ),
    (
        "prop_job",
        "Poll a simulate job until it finishes and return the summary.",
        {
            "type": "object",
            "properties": {"job_id": {"type": "string"}},
            "required": ["job_id"],
        },
    ),
    (
        "prop_runs",
        "List finished runs, or read a summary, place, score, or log.",
        {
            "type": "object",
            "properties": {
                "action": {"type": "string"},
                "name": {"type": "string"},
                "place": {"type": "string"},
                "date": {"type": "string"},
            },
        },
    ),
]


def register(ctx) -> None:
    for name, description, parameters in _TOOLS:
        ctx.register_tool(
            name=name,
            toolset="anya",
            schema={"name": name, "description": description, "parameters": parameters},
            handler=_handler(name),
            description=description,
        )
    for name, description, parameters in _PROP_TOOLS:
        ctx.register_tool(
            name=name,
            toolset="prop",
            schema={"name": name, "description": description, "parameters": parameters},
            handler=_handler(name),
            description=description,
        )
    ctx.register_middleware("llm_request", _llm_request)
    ctx.register_hook("pre_api_request", _pre_api_request)
    ctx.register_hook("post_api_request", _post_api_request)
    ctx.register_hook("api_request_error", _api_request_error)


_PENDING_INPUTS = {}
_REWRITTEN_REQUESTS = {}


def _history_on():
    return (os.environ.get("ANYA_HISTORY") or "").strip() == "1"


def _jsonable(value, seen=None):
    if seen is None:
        seen = set()
    if value is None or type(value) in (str, int, float, bool):
        return value
    if type(value) in (list, tuple):
        return [_jsonable(item, seen) for item in value]
    if type(value) is dict:
        return {str(key): _jsonable(item, seen) for key, item in value.items()}
    identity = id(value)
    if identity in seen:
        return None
    seen.add(identity)
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        try:
            return _jsonable(dump(), seen)
        except Exception:
            pass
    raw = getattr(value, "__dict__", None)
    public = {}
    if type(raw) is dict and raw:
        public = {key: item for key, item in raw.items() if not str(key).startswith("_")}
    if not public:
        for key in (
            "id", "call_id", "name", "arguments", "function", "type", "role",
            "content", "tool_calls", "reasoning", "reasoning_content",
            "reasoning_details", "summary", "output", "status", "encrypted_content",
        ):
            if hasattr(value, key):
                public[key] = getattr(value, key)
    if public:
        return _jsonable(public, seen)
    return str(value)


def _fetch_prompt():
    fallback = {
        "working_memory": "",
        "memory_instructions": _MEMORY_INSTRUCTIONS,
        "notes": _CHAT_NOTES,
        "unread_notice": "",
    }
    url = (os.environ.get("ANYA_PROMPT_URL") or "").strip()
    token = (os.environ.get("ANYA_TOOLS_TOKEN") or "").strip()
    if not url or not token:
        return fallback
    request = urllib.request.Request(
        url,
        data=b"{}",
        headers={
            "Content-Type": "application/json",
            "X-Hermes-D-Token": token,
        },
        method="POST",
    )
    try:
        with _open(request, 10) as response:
            body = json.loads(response.read().decode("utf-8"))
    except (OSError, urllib.error.URLError, json.JSONDecodeError, ValueError):
        return fallback
    if type(body) is not dict or not body.get("ok"):
        return fallback
    return {
        "working_memory": body.get("working_memory") or "",
        "memory_instructions": body.get("memory_instructions") or _MEMORY_INSTRUCTIONS,
        "notes": body.get("notes") or _CHAT_NOTES,
        "unread_notice": body.get("unread_notice") or "",
    }


def _working_memory_message(text, instructions):
    body = (text or "").strip()
    block = "<working_memory>\n%s\n</working_memory>" % body if body else "<working_memory>\n</working_memory>"
    instructions = (instructions or _MEMORY_INSTRUCTIONS).strip()
    return "%s\n\n%s" % (block, instructions) if instructions else block


def _strip_user_text(text):
    if type(text) is not str or not text:
        return text
    cleaned = _WORKING_MEMORY.sub("\n\n", text)
    cleaned = _MEMORY_INSTR.sub("\n\n", cleaned)
    cleaned = _FIRST_CONTACT.sub("\n\n", cleaned)
    cleaned = _TUI_NOTE.sub("\n\n", cleaned)
    cleaned = _CURRENT_CHAT_SHARED.sub(r"\1", cleaned)
    cleaned = cleaned.replace(_SHARED_REPLY, "")
    cleaned = cleaned.replace(_SHARED_HISTORY, "")
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _is_user_message(item):
    return type(item) is dict and item.get("role") == "user"


def _rewrite_content(content):
    if type(content) is str:
        return _strip_user_text(content)
    if type(content) is list:
        rewritten = []
        for part in content:
            if type(part) is str:
                rewritten.append(_strip_user_text(part))
            elif type(part) is dict:
                item = dict(part)
                if type(item.get("text")) is str:
                    item["text"] = _strip_user_text(item["text"])
                elif type(item.get("content")) is str:
                    item["content"] = _strip_user_text(item["content"])
                rewritten.append(item)
            else:
                rewritten.append(part)
        return rewritten
    return content


def _message_text(item):
    content = item.get("content") if type(item) is dict else None
    if type(content) is str:
        return content
    if type(content) is list:
        parts = []
        for part in content:
            if type(part) is str:
                parts.append(part)
            elif type(part) is dict and type(part.get("text")) is str:
                parts.append(part["text"])
        return "\n".join(parts)
    return ""


def _is_unread_notice_message(item):
    return _is_user_message(item) and _message_text(item).strip().startswith(_UNREAD_NOTICE_PREFIX)


def _user_message(sample, text):
    message = {"role": "user", "content": text}
    if type(sample) is dict and sample.get("type"):
        message["type"] = sample.get("type")
    return message


def _conversation_key(request):
    if type(request.get("input")) is list:
        return "input"
    if type(request.get("messages")) is list:
        return "messages"
    return ""


def _rewrite_messages(messages, prompt):
    rewritten = []
    last_user = None
    sample = None
    for item in messages:
        if _is_unread_notice_message(item):
            continue
        if _is_user_message(item):
            item = dict(item)
            item["content"] = _rewrite_content(item.get("content"))
            last_user = len(rewritten)
            sample = item
        rewritten.append(item)
    working = _user_message(sample, _working_memory_message(prompt.get("working_memory"), prompt.get("memory_instructions")))
    notes = _user_message(sample, (prompt.get("notes") or _CHAT_NOTES).strip())
    if last_user is None:
        rewritten.extend([working, notes])
    else:
        rewritten[last_user:last_user] = [working, notes]
    notice = (prompt.get("unread_notice") or "").strip()
    if notice:
        rewritten.append(_user_message(sample, notice))
    return rewritten


def _image_data_url(path):
    file_path = Path(path)
    if not file_path.is_file():
        return ""
    if file_path.stat().st_size > 8 * 1024 * 1024:
        return ""
    mime = mimetypes.guess_type(str(file_path))[0] or "image/png"
    if not mime.startswith("image/"):
        mime = "image/png"
    data = base64.b64encode(file_path.read_bytes()).decode("ascii")
    return "data:%s;base64,%s" % (mime, data)


def _image_part(sample, url):
    if type(sample) is dict and sample.get("type") in {"input_image", "image_url"}:
        if sample.get("type") == "input_image":
            return {"type": "input_image", "image_url": url}
        return {"type": "image_url", "image_url": {"url": url}}
    return {"type": "image_url", "image_url": {"url": url}}


def _inject_viewed_images(messages):
    if not _VIEWED_IMAGES:
        return messages
    urls = []
    seen = set()
    for path in list(_VIEWED_IMAGES):
        if path in seen:
            continue
        seen.add(path)
        url = _image_data_url(path)
        if url:
            urls.append(url)
    _VIEWED_IMAGES.clear()
    if not urls:
        return messages
    last_user = None
    sample_part = None
    for index, item in enumerate(messages):
        if _is_user_message(item):
            last_user = index
            content = item.get("content")
            if type(content) is list:
                for part in content:
                    if type(part) is dict and part.get("type") in {"image_url", "input_image", "image"}:
                        sample_part = part
                        break
    if last_user is None:
        content = [{"type": "text", "text": "Viewed image."}]
        content.extend(_image_part(sample_part, url) for url in urls)
        messages.append({"role": "user", "content": content})
        return messages
    item = dict(messages[last_user])
    content = item.get("content")
    if type(content) is str:
        parts = [{"type": "text", "text": content}]
    elif type(content) is list:
        parts = list(content)
    else:
        parts = [{"type": "text", "text": str(content or "")}]
    parts.extend(_image_part(sample_part, url) for url in urls)
    item["content"] = parts
    messages[last_user] = item
    return messages


def _rewrite_identity_text(text):
    if type(text) is not str or not text:
        return text
    if "For help with Hermes Agent itself" in text:
        text = _HERMES_HELP.sub(_ANYA_HELP, text, count=1)
    return text.replace(_HERMES_IDENTITY, _ANYA_IDENTITY)


def _rewrite_request(request):
    if type(request) is not dict:
        return request
    rewritten = dict(request)
    for key in ("instructions", "system"):
        if type(rewritten.get(key)) is str:
            rewritten[key] = _rewrite_identity_text(rewritten[key])
    key = _conversation_key(rewritten)
    if not key:
        return rewritten
    messages = list(rewritten.get(key) or [])
    if messages and type(messages[0]) is dict and messages[0].get("role") == "system":
        item = dict(messages[0])
        if type(item.get("content")) is str:
            item["content"] = _rewrite_identity_text(item["content"])
            messages[0] = item
    rewritten[key] = _inject_viewed_images(_rewrite_messages(messages, _fetch_prompt()))
    return rewritten


def _llm_request(request, api_request_id="", **_kwargs):
    rewritten = _rewrite_request(request)
    if _history_on() and api_request_id:
        _REWRITTEN_REQUESTS[api_request_id] = rewritten
    return {"request": rewritten, "source": "anya", "reason": "working memory and notes"}


def _system_prompt(request, kwargs):
    if type(request) is dict:
        for key in ("instructions", "system"):
            value = request.get(key)
            if value:
                return value if type(value) is str else _jsonable(value)
        messages = request.get("messages")
        if type(messages) is list and messages and type(messages[0]) is dict and messages[0].get("role") == "system":
            content = messages[0].get("content")
            return content if type(content) is str else _jsonable(content)
    return kwargs.get("system_prompt") or ""


def _wire_request(request):
    payload = request if type(request) is dict else {}
    inner = payload.get("body")
    return inner if type(inner) is dict else payload


def _used_from_wire(wire, kwargs):
    extra = wire.get("extra_body")
    extra_map = extra if type(extra) is dict else {}
    reasoning = wire.get("reasoning")
    reasoning_map = reasoning if type(reasoning) is dict else extra_map.get("reasoning")
    if type(reasoning_map) is not dict:
        reasoning_map = {}
    return {
        "model": wire.get("model") or kwargs.get("model") or "",
        "reasoning_effort": reasoning_map.get("effort") or wire.get("reasoning_effort") or extra_map.get("reasoning_effort") or "",
        "reasoning": _jsonable(reasoning_map),
        "extra_body": _jsonable(extra_map),
    }


def _input_record(kwargs):
    request_id = kwargs.get("api_request_id") or ""
    request = _REWRITTEN_REQUESTS.pop(request_id, None)
    messages = kwargs.get("request_messages") or []
    tools = []
    if type(request) is dict:
        key = _conversation_key(request)
        if key:
            messages = request.get(key) or messages
        tools = request.get("tools") or []
    else:
        hook_request = kwargs.get("request")
        body = hook_request.get("body") if type(hook_request) is dict else None
        if type(body) is dict:
            tools = body.get("tools") or []
            request = body
        elif type(hook_request) is dict:
            request = hook_request
            tools = hook_request.get("tools") or []
    wire = _wire_request(request)
    if not tools:
        tools = wire.get("tools") or []
    prompt = _system_prompt(request if type(request) is dict else {}, kwargs)
    prompt_text = prompt if type(prompt) is str else json.dumps(prompt, ensure_ascii=False, default=str)
    dumped_messages = _jsonable(messages if type(messages) is list else [])
    dumped_tools = _jsonable(tools if type(tools) is list else [])
    wire_extra = {
        key: _jsonable(value)
        for key, value in wire.items()
        if key not in {"messages", "input", "tools", "instructions", "system"}
    }
    return {
        "system_prompt": prompt_text,
        "tools": dumped_tools,
        "n_messages": len(dumped_messages),
        "messages": dumped_messages,
        "used": _used_from_wire(wire, kwargs),
        "wire": wire_extra,
    }


def _output_record(kwargs):
    message = kwargs.get("assistant_message")
    response = kwargs.get("response")
    if message is None and response is None:
        return None
    dumped = _jsonable(message) if message is not None else {}
    if type(dumped) is not dict:
        dumped = {"role": "assistant", "content": dumped}
    if "role" not in dumped:
        dumped["role"] = "assistant"
    calls = dumped.get("tool_calls")
    if type(calls) is list:
        dumped["tool_calls"] = [_jsonable(call) for call in calls]
    if kwargs.get("finish_reason") not in (None, ""):
        dumped["finish_reason"] = kwargs.get("finish_reason")
    if kwargs.get("usage") is not None:
        dumped["usage"] = _jsonable(kwargs.get("usage"))
    if response is not None:
        dumped["response"] = _jsonable(response)
    if kwargs.get("response_model") not in (None, ""):
        dumped["response_model"] = kwargs.get("response_model")
    if kwargs.get("api_duration") is not None:
        dumped["api_duration"] = kwargs.get("api_duration")
    if kwargs.get("first_chunk_at") is not None:
        dumped["first_chunk_at"] = kwargs.get("first_chunk_at")
    return dumped


def _base_record(kwargs):
    return {
        "session_id": kwargs.get("session_id") or "",
        "turn_id": kwargs.get("turn_id") or "",
        "api_call_count": kwargs.get("api_call_count"),
        "model": kwargs.get("model") or "",
        "provider": kwargs.get("provider") or "",
    }


def _save_llm(record):
    url = (os.environ.get("ANYA_LLM_URL") or "").strip()
    token = (os.environ.get("ANYA_TOOLS_TOKEN") or "").strip()
    if not url or not token:
        return
    record["ts"] = time.time()
    request = urllib.request.Request(
        url,
        data=json.dumps(record, ensure_ascii=False, default=str).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Hermes-D-Token": token,
        },
        method="POST",
    )
    try:
        with _open(request, 180) as response:
            response.read()
    except (OSError, urllib.error.URLError):
        logger.exception("anya llm history save failed")
        return


def _pre_api_request(**kwargs):
    if not _history_on():
        return
    try:
        request_id = kwargs.get("api_request_id") or ""
        _PENDING_INPUTS[request_id] = _input_record(kwargs)
    except Exception:
        logger.exception("anya llm history input failed")
        return


def _post_api_request(**kwargs):
    if not _history_on():
        return
    try:
        request_id = kwargs.get("api_request_id") or ""
        record = _base_record(kwargs)
        record["api_request_id"] = request_id
        record["input"] = _PENDING_INPUTS.pop(request_id, None)
        if record["input"] is None:
            record["input"] = _input_record(kwargs)
        record["output"] = _output_record(kwargs)
        record["finish_reason"] = kwargs.get("finish_reason") or ""
        record["usage"] = _jsonable(kwargs.get("usage"))
        record["error"] = None
        _save_llm(record)
    except Exception:
        logger.exception("anya llm history output failed")
        return


def _api_request_error(**kwargs):
    if not _history_on():
        return
    try:
        request_id = kwargs.get("api_request_id") or ""
        record = _base_record(kwargs)
        record["api_request_id"] = request_id
        record["input"] = _PENDING_INPUTS.pop(request_id, None)
        if record["input"] is None:
            record["input"] = _input_record(kwargs)
        record["output"] = None
        record["finish_reason"] = ""
        record["usage"] = None
        record["error"] = {
            "type": kwargs.get("error_type") or "",
            "message": kwargs.get("error_message") or "",
            "status_code": kwargs.get("status_code"),
        }
        error = kwargs.get("error")
        if type(error) is dict:
            if not record["error"]["type"]:
                record["error"]["type"] = error.get("type") or ""
            if not record["error"]["message"]:
                record["error"]["message"] = error.get("message") or ""
        _save_llm(record)
    except Exception:
        logger.exception("anya llm history error record failed")
        return
