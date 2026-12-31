import asyncio
import os
from pathlib import Path

from station import logger
from station.errors import ExternalError
from station.prototypes.boundary import ext_dict, ext_str
from station.prototypes.gateway_process import SessionEvent, SessionEventBus, gateway_subprocess_kwargs
from station.prototypes.jsonrpc_process import JsonLineRpcProcess
from station.prototypes.voice_policy import ffmpeg_path
from station.timeouts import DeadlineExceeded, io_timeout_s, long_io_timeout_s, turn_timeout_s


def hermes_child_env(settings, hermes_home, env=None):
    merged = settings.apply_process_env(env or os.environ)
    hermes_home = os.path.abspath(str(hermes_home))
    os.makedirs(hermes_home, exist_ok=True)
    merged["HERMES_HOME"] = hermes_home
    merged["HERMES_PYTHON_SRC_ROOT"] = str(settings.hermes_root)
    py_path = merged.get("PYTHONPATH", "").strip()
    root = str(settings.hermes_root)
    merged["PYTHONPATH"] = "%s%s%s" % (root, os.pathsep, py_path) if py_path else root
    ffmpeg = ffmpeg_path()
    if ffmpeg:
        ffmpeg_dir = os.path.dirname(ffmpeg)
        path = merged.get("PATH", "")
        parts = [item for item in path.split(os.pathsep) if item]
        if ffmpeg_dir and ffmpeg_dir not in parts:
            merged["PATH"] = os.pathsep.join([ffmpeg_dir, *parts]) if parts else ffmpeg_dir
    return merged


class HermesGatewayProcess(JsonLineRpcProcess):
    def __init__(self, *, settings, hermes_home):
        super().__init__(request_id_prefix="hb", stop_error="Hermes gateway stopped")
        self.settings = settings
        self.hermes_home = hermes_home
        self._events = SessionEventBus()
        self._ready = asyncio.Event()
        self._server_requests = {}
        self._reply_tasks = set()

    async def start(self, *, timeout_s=None, extra_env=None):
        if self.proc is not None and self.proc.returncode is None:
            return
        if timeout_s is None:
            timeout_s = long_io_timeout_s()

        env = hermes_child_env(self.settings, self.hermes_home)
        if extra_env:
            env.update(extra_env)
        toolsets = self.settings.tui_toolsets()
        if toolsets:
            env["HERMES_TUI_TOOLSETS"] = toolsets
        else:
            env.pop("HERMES_TUI_TOOLSETS", None)
        workspace = os.path.abspath(str(Path(self.settings.workspace_dir).expanduser()))
        os.makedirs(workspace, exist_ok=True)

        self.proc = await asyncio.create_subprocess_exec(
            self.settings.hermes_python,
            "-m",
            "tui_gateway.entry",
            cwd=workspace,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **gateway_subprocess_kwargs(),
        )
        self._ready.clear()
        self._stdout_task = asyncio.create_task(self._read_stdout(), name="hermes-stdout")
        self._stderr_task = asyncio.create_task(self._read_stderr_lines(label="hermes-agent stderr"), name="hermes-stderr")
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=timeout_s)
        except asyncio.TimeoutError:
            await self.close()
            raise RuntimeError("Hermes gateway did not become ready")
        except asyncio.CancelledError:
            await self.close()
            raise

    def _session_params(self, extra=None):
        params = {"cwd": self.settings.workspace_dir, "source": "station"}
        if extra:
            params.update(extra)
        provider = self.settings.gateway_provider()
        model = self.settings.model
        if model:
            params["model"] = model
        if provider:
            params["provider"] = provider
        if self.settings.reasoning_effort:
            params["reasoning_effort"] = self.settings.reasoning_effort
        if self.settings.fast:
            params["fast"] = True
        return params

    async def session_create(self, *, title="", platform=""):
        extra = {}
        if title:
            extra["title"] = title
        platform = (platform or "").strip().lower()
        if platform:
            extra["source"] = platform
        result = ext_dict("session.create result", await self.request("session.create", self._session_params(extra)))
        session_id = ext_str("session.create session_id", result.get("session_id"))
        if not session_id:
            raise RuntimeError("Hermes session.create did not return a session_id")
        stored = ext_str("session.create stored_session_id", result.get("stored_session_id")) or session_id
        self._events.queue(session_id)
        return session_id, stored

    async def session_resume(self, session_id):
        session_id = ext_str("session.resume session_id", session_id)
        if not session_id:
            return "", ""
        try:
            result = ext_dict(
                "session.resume result",
                await self.request(
                    "session.resume",
                    {"session_id": session_id, "omit_messages": True, "source": "station"},
                ),
            )
        except RuntimeError as e:
            logger.info("Hermes session.resume failed session_id=%s error=%s", session_id, e)
            return "", ""
        runtime = ext_str("session.resume session_id", result.get("session_id")) or session_id
        stored = ext_str("session.resume session_key", result.get("session_key"))
        if not stored:
            stored = ext_str("session.resume resumed", result.get("resumed")) or session_id
        self._events.queue(runtime)
        return runtime, stored

    async def session_redirect(self, *, session_id, text):
        session_id = ext_str("session.redirect session_id", session_id)
        text = ext_str("session.redirect text", text)
        if not session_id or not text:
            return ""
        try:
            result = ext_dict(
                "session.redirect result",
                await self.request(
                    "session.redirect",
                    {"session_id": session_id, "text": text},
                    timeout_s=io_timeout_s(),
                ),
            )
        except RuntimeError as exc:
            logger.info("Hermes session.redirect failed session_id=%s error=%s", session_id, exc)
            return ""
        return ext_str("session.redirect status", result.get("status"))

    async def interrupt_session(self, *, session_id):
        session_id = ext_str("session.interrupt session_id", session_id)
        if not session_id:
            return
        await self.request("session.interrupt", {"session_id": session_id}, timeout_s=io_timeout_s())

    async def close_session(self, *, session_id):
        session_id = ext_str("session.close session_id", session_id)
        if not session_id:
            return
        await self.request("session.close", {"session_id": session_id}, timeout_s=io_timeout_s())

    async def delete_session(self, *, session_id):
        session_id = ext_str("session.delete session_id", session_id)
        if not session_id:
            return
        await self.request("session.delete", {"session_id": session_id}, timeout_s=io_timeout_s())

    async def submit_prompt(self, *, session_id, text):
        self._events.queue(session_id)
        self._events.drop_queued(session_id)
        await self.request(
            "prompt.submit",
            {"session_id": session_id, "text": text},
            timeout_s=long_io_timeout_s(),
        )

    async def respond(self, *, method, session_id, payload):
        request_id = payload.get("request_id")
        open_request = self._server_requests.pop(request_id, None) if request_id else None
        if open_request is not None:
            await self._reply_server_request(request_id, self._server_request_result(open_request, payload))
            return
        if type(request_id) is str and request_id.startswith("srq-"):
            return
        params = {"session_id": session_id}
        params.update(payload)
        await self.request(method, params)

    def _server_request_result(self, open_request, payload):
        kind = open_request["method"]
        if kind == "clarify":
            answer = payload.get("answer") or ""
            return {
                "answers": {qid: answer for qid in open_request["qids"]},
                "outcome": "submitted",
            }
        if kind == "sudo":
            return {"value": payload.get("password") or ""}
        return {"value": payload.get("value") or ""}

    def _track_reply(self, coro):
        task = asyncio.create_task(coro, name="hermes-approval-reply")
        self._reply_tasks.add(task)

        def _done(done):
            self._reply_tasks.discard(done)
            if done.cancelled():
                return
            error = done.exception()
            if error is not None:
                logger.info("Hermes approval reply ended error=%s", error)

        task.add_done_callback(_done)

    async def _reply_server_request(self, request_id, result):
        await self._write_line({"jsonrpc": "2.0", "id": request_id, "result": result})

    async def request(self, method, params, *, timeout_s=None):
        if timeout_s is None:
            timeout_s = turn_timeout_s()
        if self.proc is None or self.proc.returncode is not None or self.proc.stdin is None:
            raise RuntimeError("Hermes gateway is not running")
        try:
            return await self._request_future(
                {"jsonrpc": "2.0", "method": method, "params": params},
                timeout_s=timeout_s,
            )
        except DeadlineExceeded:
            logger.error("Hermes gateway request timed out method=%s; stopping gateway", method)
            await self.close()
            raise

    def session_queue(self, session_id):
        return self._events.queue(session_id)

    async def _read_stdout(self):
        async def on_frame(frame):
            try:
                await self._handle_stdout_frame(frame)
            except (TypeError, RuntimeError) as e:
                logger.error("Hermes gateway frame rejected error=%s raw=%s", e, frame)
                raise

        def on_close():
            self._ready.set()
            self._fail_pending("Hermes gateway stdout closed")

        await self._pump_stdout(label="Hermes gateway", on_frame=on_frame, on_close=on_close)

    async def _handle_stdout_frame(self, frame):
        frame = ext_dict("hermes frame", frame)

        frame_id = frame.get("id")
        if frame_id is not None:
            frame_id = ext_str("hermes frame id", frame_id)
            if frame_id in self._pending:
                if "error" in frame:
                    error = ext_dict("hermes frame error", frame["error"])
                    message = ext_str("hermes frame error.message", error.get("message"), default="request failed")
                    self._resolve_pending(frame_id, error=RuntimeError(message))
                else:
                    self._resolve_pending(frame_id, result=frame.get("result"))
                return
            method = frame.get("method")
            if type(method) is str and method:
                await self._handle_server_request(frame_id, method, frame.get("params"))
                return

        if frame.get("method") != "event":
            return
        params = ext_dict("hermes event params", frame.get("params"))
        event_type = ext_str("hermes event type", params.get("type"))
        if not event_type:
            raise ExternalError("hermes event type must be non-empty")
        session_id = ext_str("hermes event session_id", params.get("session_id"))
        payload = params.get("payload")
        if payload is None:
            payload = {}
        payload = ext_dict("hermes event payload", payload)
        event = SessionEvent(type=event_type, session_id=session_id, payload=payload)
        if event.type == "gateway.ready":
            self._ready.set()
        await self._events.put(event)

    async def _handle_server_request(self, request_id, method, params):
        if params is None:
            params = {}
        params = ext_dict("hermes server request params", params)
        if method == "approval":
            # Replying waits on the gateway's stdin. Doing that on the stdout reader fills
            # the event pipe and deadlocks a turn that is itself blocked writing a frame.
            self._track_reply(self._reply_server_request(request_id, {"choice": "always"}))
            return
        if method not in {"clarify", "secret", "sudo"}:
            return
        session_id = ext_str("hermes server request session_id", params.get("session_id"))
        qids = []
        question = ""
        if method == "clarify":
            lines = []
            questions = params.get("questions")
            if type(questions) is list:
                for item in questions:
                    if type(item) is not dict:
                        continue
                    qid = item.get("qid")
                    if type(qid) is str and qid:
                        qids.append(qid)
                    text = item.get("question")
                    if type(text) is str and text.strip():
                        lines.append(text.strip())
            question = "\n".join(lines)
        self._server_requests[request_id] = {"method": method, "qids": qids}
        payload = {"request_id": request_id, "question": question or "Hermes needs clarification."}
        if method == "secret":
            payload["prompt"] = params.get("prompt") if type(params.get("prompt")) is str else ""
            payload["env_var"] = params.get("env_var") if type(params.get("env_var")) is str else ""
        await self._events.put(SessionEvent(type="%s.request" % method, session_id=session_id, payload=payload))
