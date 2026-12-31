import difflib
import json
import secrets
import threading
from pathlib import Path

from aiohttp import web

from station import logger
from station.errors import ExternalError
from station.prototypes.boundary import ext_dict, ext_str
from station.prototypes.fs_paths import write_atomic
from station.prototypes.eva.tools import format_unread_notice, tool_result
from station.prototypes.anya.prop import PROP_TOOL_NAMES, call_prop_tool, notes_for_turn

MEMORY_TOOL_NAMES = frozenset({
    "search_memory",
    "add_memory",
    "update_memory",
    "delete_memory",
})

CHAT_TOOL_NAMES = frozenset({
    "list_chats",
    "get_chat_history",
    "check_unread_messages",
    "view_attachment",
})

ADD_TYPES = {
    "working memory": "working",
    "working": "working",
    "long-term memory": "persistent",
    "persistent": "persistent",
}

MEMORY_INSTRUCTIONS = (
    "You have working memory and long-term memory. "
    "Working memory is in <working_memory>, after earlier messages. "
    "search_memory reads long-term memory. "
    "add_memory, update_memory, and delete_memory store and revise experience and knowledge. "
    "Keep lasting knowledge in long-term memory. Do not dump pages or command output into working memory."
)

CHAT_NOTES = (
    "This turn is shared by all chats. Reply in the current chat. Use send_message for other chats. "
    "Earlier turns of this session are already in the conversation. Call get_chat_history to read one chat's saved messages. "
    "If the chat that started this turn has unread messages, read them immediately by calling check_unread_messages. "
    "Unread messages in other chats must be read before the final reply. Call check_unread_messages and read them from newest to oldest. Keep calling until remaining is 0. "
    "That call marks the returned page read. It does not read them for you until you call it. "
    "Messages fetched at the start of a turn are already read. "
    "Scheduled jobs use cronjob_manage. Deliver with station:<acct_id>/<chat_id> for this Telegram chat."
)


def _require_str(args, key):
    if key not in args or args[key] is None:
        raise ValueError("%s is required" % key)
    text = ext_str(key, args[key])
    if not text:
        raise ValueError("%s is required" % key)
    return text


def _clip(text, limit=240):
    raw = text.strip()
    if len(raw) <= limit:
        return raw
    return raw[: limit - 3] + "..."


async def call_memory_tool(memory, name, arguments):
    if arguments is None or arguments == "":
        arguments = {}
    try:
        if type(arguments) is str:
            arguments = json.loads(arguments)
        arguments = ext_dict("arguments", arguments)
        if name == "search_memory":
            return await _search(memory, arguments)
        if name == "add_memory":
            return await _add(memory, arguments)
        if name == "update_memory":
            return await _update(memory, arguments)
        if name == "delete_memory":
            return await _delete(memory, arguments)
    except (ValueError, TypeError, ExternalError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": str(exc)}
    except Exception:
        logger.exception("anya memory tool failed name=%s", name)
        return {"ok": False, "error": "tool failed"}
    return {"ok": False, "error": "unknown tool"}


async def _search(memory, args):
    query = _require_str(args, "query")
    hits = await memory.search(query)
    if not hits:
        return {"ok": True, "result": "no matching long-term memory"}
    lines = []
    for hit in hits:
        header = "- id=%s type=%s" % (hit["id"], hit["type"])
        index = (hit.get("index") or "").strip()
        if index:
            header += "\n  index: %s" % index
        lines.append("%s\n%s" % (header, (hit["content"] or "").strip()))
    return {"ok": True, "result": "\n\n".join(lines)}


async def _add(memory, args):
    content = _require_str(args, "content")
    mem_type = " ".join(_require_str(args, "type").lower().replace("–", "-").replace("—", "-").split())
    if mem_type not in ADD_TYPES:
        return {
            "ok": False,
            "error": "type must be working memory or long-term memory; nothing was stored",
        }
    if len(content) > memory.unit_size:
        return {"ok": False, "error": "content_too_long"}
    ids = await memory.add([content], ADD_TYPES[mem_type], mutable=True)
    return {"ok": True, "result": {"stored": True, "ids": ids, "type": mem_type}}


async def _update(memory, args):
    query = _require_str(args, "query")
    old_content = _require_str(args, "old_content")
    new_content = _require_str(args, "new_content")
    updated_ids = await memory.update(query, old_content, new_content, only_mutable=True)
    if not updated_ids:
        return {
            "ok": False,
            "error": (
                "no memory matched query %r with old_content %r; nothing was updated"
                % (_clip(query), _clip(old_content))
            ),
        }
    return {"ok": True, "result": {"updated": True, "ids": updated_ids}}


async def _delete(memory, args):
    query = _require_str(args, "query")
    deleted_ids = await memory.delete(query, only_mutable=True)
    if not deleted_ids:
        return {"ok": False, "error": "no memory matched query %r; nothing was deleted" % _clip(query)}
    return {"ok": True, "result": {"deleted": True, "ids": deleted_ids}}


def _arguments(arguments):
    if arguments is None or arguments == "":
        arguments = {}
    if type(arguments) is str:
        arguments = json.loads(arguments)
    return ext_dict("arguments", arguments)


async def call_chat_tool(prototype, name, arguments):
    try:
        arguments = _arguments(arguments)
        if name == "check_unread_messages":
            return await prototype._check_unread_messages()
        if name == "view_attachment":
            result = tool_result(prototype.storage_dir, name, arguments)
            view = result.get("view") or {}
            file_id = view.get("file_id") or ""
            path = prototype.resolve_file_id(file_id) if file_id else ""
            if not path:
                return {"ok": False, "error": "attachment file is missing"}
            kind = (view.get("type") or "").strip()
            mime = view.get("mime") or ""
            return {
                "ok": True,
                "file_id": file_id,
                "path": path,
                "mime": mime,
                "type": kind,
                "name": view.get("name") or "",
                "image": kind in {"photo", "image"} or str(mime).startswith("image/"),
                "video": kind == "video" or str(mime).startswith("video/"),
            }
        if name in {"list_chats", "get_chat_history"}:
            return tool_result(prototype.storage_dir, name, arguments)
    except (ValueError, TypeError, ExternalError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": str(exc)}
    except Exception:
        logger.exception("anya chat tool failed name=%s", name)
        return {"ok": False, "error": "tool failed"}
    return {"ok": False, "error": "unknown tool"}


_HISTORY_LOCK = threading.Lock()
_LAST_SYSTEM = {}
_HISTORY_META = {}


def system_delta(old, new):
    old_lines = old.splitlines(keepends=True)
    new_lines = new.splitlines(keepends=True)
    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    delta = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        delta.append({
            "tag": tag,
            "i1": i1,
            "i2": i2,
            "lines": new_lines[j1:j2],
        })
    return delta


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


def _history_path(storage_dir):
    return Path(storage_dir) / "anya" / "llm_history.jsonl"


def _last_system_prompt(storage_dir):
    key = str(storage_dir)
    if key in _LAST_SYSTEM:
        return _LAST_SYSTEM[key]
    current = None
    path = _history_path(storage_dir)
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            source = record.get("input") if type(record.get("input")) is dict else {}
            current = resolve_system_prompt(current, source)
    _LAST_SYSTEM[key] = current
    return current


def compact_system_prompt(storage_dir, record):
    source = record.get("input")
    if type(source) is not dict:
        return record
    prompt = source.get("system_prompt")
    if type(prompt) is not str:
        prompt = resolve_system_prompt(_last_system_prompt(storage_dir), source)
    previous = _last_system_prompt(storage_dir)
    source.pop("system_same", None)
    source.pop("system_diff", None)
    if previous is None:
        source["system_prompt"] = prompt
    elif prompt == previous:
        source.pop("system_prompt", None)
        source["system_same"] = True
    else:
        source.pop("system_prompt", None)
        source["system_diff"] = system_delta(previous, prompt)
    _LAST_SYSTEM[str(storage_dir)] = prompt
    return record


def _record_turn_key(record, index):
    turn_id = record.get("turn_id")
    if type(turn_id) is str and turn_id:
        return turn_id
    return "call-%s" % index


def _load_history_records(path):
    if not path.is_file():
        return []
    records = []
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ExternalError("llm_history.jsonl is not valid JSON") from exc
            if type(record) is not dict:
                raise ExternalError("llm_history.jsonl record must be an object")
            records.append(record)
    return records


def _history_turn_count(records):
    turns = 0
    previous = None
    for index, record in enumerate(records, start=1):
        key = _record_turn_key(record, index)
        if key != previous:
            turns += 1
            previous = key
    return turns


def _history_prompts(records):
    prompts = []
    previous = None
    for record in records:
        source = record.get("input") if type(record.get("input")) is dict else {}
        previous = resolve_system_prompt(previous, source)
        prompts.append(previous)
    return prompts


def _store_system_prompt(source, previous, prompt):
    source.pop("system_same", None)
    source.pop("system_diff", None)
    if previous is None:
        source["system_prompt"] = prompt
        return
    source.pop("system_prompt", None)
    if prompt == previous:
        source["system_same"] = True
        return
    source["system_diff"] = system_delta(previous, prompt)


def _recompact_history_records(records, prompts):
    previous = None
    for record, prompt in zip(records, prompts):
        source = record.get("input")
        if type(source) is not dict:
            continue
        _store_system_prompt(source, previous, prompt)
        previous = prompt
    return previous


def _encoded_history(records):
    return "".join(json.dumps(record, ensure_ascii=False, default=str) + "\n" for record in records)


def _drop_oldest_turn(records, prompts):
    if not records:
        return records, prompts
    key = _record_turn_key(records[0], 1)
    drop = 1
    while drop < len(records) and _record_turn_key(records[drop], drop + 1) == key:
        drop += 1
    return records[drop:], prompts[drop:]


def _trim_history_records(records, max_turns, max_bytes):
    prompts = _history_prompts(records)
    while records and _history_turn_count(records) > max_turns:
        records, prompts = _drop_oldest_turn(records, prompts)
    while len(records) > 1:
        _recompact_history_records(records, prompts)
        if len(_encoded_history(records).encode("utf-8")) <= max_bytes:
            break
        if _history_turn_count(records) > 1:
            records, prompts = _drop_oldest_turn(records, prompts)
        else:
            records = records[1:]
            prompts = prompts[1:]
    return records, prompts


def _write_history_records(path, records):
    write_atomic(str(path), _encoded_history(records))


def _scan_history_meta(path):
    records = _load_history_records(path)
    last_key = None
    if records:
        last_key = _record_turn_key(records[-1], len(records))
    size = path.stat().st_size if path.is_file() else 0
    return {
        "size": size,
        "turns": _history_turn_count(records),
        "records": len(records),
        "last_key": last_key,
    }


def _trim_llm_history_locked(storage_dir, max_turns, max_bytes):
    path = _history_path(storage_dir)
    records = _load_history_records(path)
    kept, prompts = _trim_history_records(records, max_turns, max_bytes)
    if len(kept) != len(records):
        previous = _recompact_history_records(kept, prompts)
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_history_records(path, kept)
        _LAST_SYSTEM[str(storage_dir)] = previous
    _HISTORY_META[str(storage_dir)] = _scan_history_meta(path)


def trim_llm_history(storage_dir, max_turns, max_bytes):
    with _HISTORY_LOCK:
        _trim_llm_history_locked(storage_dir, max_turns, max_bytes)


def append_llm_history(storage_dir, record, max_turns, max_bytes):
    path = _history_path(storage_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _HISTORY_LOCK:
        compact_system_prompt(storage_dir, record)
        line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line)
        key = str(storage_dir)
        size = path.stat().st_size
        encoded = len(line.encode("utf-8"))
        meta = _HISTORY_META.get(key)
        if meta is None or meta["size"] != size - encoded:
            meta = _scan_history_meta(path)
        else:
            index = meta["records"] + 1
            turn_key = _record_turn_key(record, index)
            turns = meta["turns"]
            if turn_key != meta["last_key"]:
                turns += 1
            meta = {
                "size": size,
                "turns": turns,
                "records": index,
                "last_key": turn_key,
            }
        _HISTORY_META[key] = meta
        if meta["turns"] > max_turns or meta["size"] > max_bytes:
            _trim_llm_history_locked(storage_dir, max_turns, max_bytes)


def _config_snapshot(prototype, body):
    settings = prototype._build_settings()
    intended = {
        "model": (settings.model or "").strip(),
        "provider": (settings.gateway_provider() or "").strip(),
        "reasoning_effort": (settings.reasoning_effort or "").strip(),
    }
    inp = body.get("input") if type(body.get("input")) is dict else {}
    wire = inp.get("used") if type(inp.get("used")) is dict else {}
    extra = wire.get("extra_body")
    extra_map = dict(extra) if type(extra) is dict else {}
    reasoning = wire.get("reasoning")
    nested = extra_map.get("reasoning") if extra_map else None
    reasoning_map = dict(reasoning) if type(reasoning) is dict else (dict(nested) if type(nested) is dict else {})
    used_effort = str(
        reasoning_map.get("effort")
        or wire.get("reasoning_effort")
        or extra_map.get("reasoning_effort")
        or ""
    ).strip()
    used = {
        "model": str(body.get("model") or wire.get("model") or "").strip(),
        "provider": str(body.get("provider") or "").strip(),
        "reasoning_effort": used_effort,
    }
    diffs = []
    for key in ("model", "provider", "reasoning_effort"):
        want = intended.get(key) or ""
        got = used.get(key) or ""
        if want != got:
            diffs.append({"key": key, "intended": want, "used": got or "(omitted)"})
    return intended, used, diffs


class AnyaToolsServer:
    def __init__(self, prototype):
        self.prototype = prototype
        self.token = secrets.token_hex(32)
        self.url = ""
        self.llm_url = ""
        self.prompt_url = ""
        self._runner = None

    async def start(self):
        if self._runner is not None:
            return
        app = web.Application(client_max_size=256 * 1024 * 1024)
        app.router.add_post("/tool", self._handle)
        app.router.add_post("/llm", self._llm)
        app.router.add_post("/prompt", self._prompt)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        sockets = getattr(site._server, "sockets", None) or []
        if not sockets:
            raise RuntimeError("anya tool server failed to bind")
        port = sockets[0].getsockname()[1]
        base = "http://127.0.0.1:%s" % port
        self.url = base + "/tool"
        self.llm_url = base + "/llm"
        self.prompt_url = base + "/prompt"
        self._runner = runner
        if self.prototype._history_enabled():
            max_turns, max_bytes = self.prototype._history_limits()
            trim_llm_history(self.prototype.storage_dir, max_turns, max_bytes)

    async def stop(self):
        runner = self._runner
        self._runner = None
        self.url = ""
        self.llm_url = ""
        self.prompt_url = ""
        if runner is not None:
            await runner.cleanup()

    async def _handle(self, request):
        if request.headers.get("X-Hermes-D-Token") != self.token:
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return web.json_response({"ok": False, "error": "body is not JSON"}, status=400)
        if type(body) is not dict:
            return web.json_response({"ok": False, "error": "body must be an object"}, status=400)
        name = body.get("name") or ""
        arguments = body.get("arguments")
        if name in MEMORY_TOOL_NAMES:
            await self.prototype._ensure_memory()
            result = await call_memory_tool(self.prototype.memory, name, arguments)
            if name != "search_memory":
                await self.prototype._refresh_working_memory_text()
            return web.json_response(result)
        if name in CHAT_TOOL_NAMES:
            result = await call_chat_tool(self.prototype, name, arguments)
            return web.json_response(result)
        if name in PROP_TOOL_NAMES:
            try:
                result = call_prop_tool(self.prototype._prop_options(), name, arguments)
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                result = {"ok": False, "error": str(exc)}
            except Exception as exc:
                logger.exception("anya prop tool failed name=%s", name)
                result = {"ok": False, "error": str(exc)}
            return web.json_response(result)
        return web.json_response({"ok": False, "error": "unknown tool"}, status=400)

    async def _llm(self, request):
        if request.headers.get("X-Hermes-D-Token") != self.token:
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        if not self.prototype._history_enabled():
            return web.json_response({"ok": True, "saved": False})
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return web.json_response({"ok": False, "error": "body is not JSON"}, status=400)
        if type(body) is not dict:
            return web.json_response({"ok": False, "error": "body must be an object"}, status=400)
        intended, used, diffs = _config_snapshot(self.prototype, body)
        if diffs:
            body["config_mismatch"] = diffs
            logger.warning(
                "Anya LLM config mismatch model_id=%s intended=%s used=%s diffs=%s",
                self.prototype.model_id,
                intended,
                used,
                diffs,
            )
        max_turns, max_bytes = self.prototype._history_limits()
        append_llm_history(self.prototype.storage_dir, body, max_turns, max_bytes)
        return web.json_response({"ok": True, "saved": True})

    async def _prompt(self, request):
        if request.headers.get("X-Hermes-D-Token") != self.token:
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        try:
            await self.prototype._ensure_memory()
            await self.prototype._refresh_working_memory_text()
        except Exception:
            logger.exception("anya prompt refresh failed")
            return web.json_response({"ok": False, "error": "prompt refresh failed"}, status=500)
        options = self.prototype._prop_options()
        unread_notice = ""
        try:
            key = getattr(self.prototype, "_turn_chat_key", None)
            acct_id, chat_id = ("", "")
            if type(key) is tuple and len(key) == 2:
                acct_id, chat_id = key[0] or "", key[1] or ""
            async with self.prototype.intake.queue_lock():
                unread_notice = format_unread_notice(
                    self.prototype.storage_dir,
                    acct_id=acct_id,
                    chat_id=chat_id,
                ) or ""
        except Exception:
            logger.exception("anya unread notice failed")
        return web.json_response({
            "ok": True,
            "working_memory": self.prototype._working_memory_text or "",
            "memory_instructions": MEMORY_INSTRUCTIONS,
            "notes": notes_for_turn(CHAT_NOTES, self.prototype._working_memory_text or "", options.get("enabled")),
            "unread_notice": unread_notice,
        })
