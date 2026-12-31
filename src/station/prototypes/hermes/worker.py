import asyncio
import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from station import logger
from station.prototypes.boundary import ext_dict, ext_mapping_get, ext_result_dict, ext_str
from station.timeouts import DeadlineExceeded, long_io_timeout_s, turn_timeout_s
from station.prototypes.copyfmt import copy_span
from station.prototypes.cron_control import remember_station_origin
from station.prototypes.hermes.config import hermes_home_path
from station.prototypes.hermes.gateway_client import hermes_child_env
from station.prototypes.bridge_worker import ChatBridgeState, PrototypeBridgeWorker
from station.prototypes.chat_history import (
    chat_history_view,
    load_messages,
    load_session_record,
    persisted_attachment_records,
    save_messages,
    save_session_id,
)
from station.prototypes.transcript import TurnTranscript, turn_reply_to
from station.prototypes.voice import PrototypeVoice



USAGE_EXHAUSTED_REPLY = (
    "Hermes usage is not enough. Credits or subscription for this model are exhausted.\n"
    "Add credits at https://grok.com/?_s=usage or upgrade at https://grok.com/supergrok."
)


_BILLING_FAILURE_REASONS = {"billing", "billing_unverified"}

def is_usage_exhausted(payload):
    payload = ext_dict("hermes failure payload", payload)
    reason = payload.get("failure_reason")
    if reason is None:
        reason = payload.get("reason")
    if reason is not None:
        reason = ext_str("failure_reason", reason).lower()
        if reason in _BILLING_FAILURE_REASONS:
            return True
    billing = payload.get("billing")
    if billing is not None:
        ext_dict("billing", billing)
        return True
    surface = payload.get("error_surface")
    if surface is not None:
        surface = ext_dict("error_surface", surface)
        if ext_str("error_surface.layer", surface.get("layer") or "") == "billing":
            return True
    return False


@dataclass(slots=True)
class HermesChatBridgeState(ChatBridgeState):
    reply_with_voice: bool = False
    pending_request: dict | None = None
    turn_reply_to: str = ""
    turn_transcript: TurnTranscript | None = None
    awaiting_hermes_followup: bool = False
    automation_task: object = None
    automation_turn: bool = False


@dataclass(slots=True)
class PendingHermesMessage:
    raw_text: str
    combined_text: str
    attachments: list = field(default_factory=list)
    reply_with_voice: bool = False
    preserve_slash_commands: bool = False
    reply_to: str = ""
    user_id: str = ""


class HermesWorker(PrototypeVoice, PrototypeBridgeWorker):
    def _new_chat_state(self):
        return HermesChatBridgeState()

    def _on_bridge_worker_error(self, state):
        state.busy = False
        state.reply_with_voice = False
        state.pending_request = None
        state.turn_transcript = None
        state.awaiting_hermes_followup = False
        state.automation_turn = False

    def _worker_error_abandons_gateway(self, error):
        if isinstance(error, DeadlineExceeded):
            return True
        return type(error) is RuntimeError and str(error).startswith("Timed out waiting for hermes-agent")

    async def _after_bridge_worker_error(self, error, gateway):
        if not self._worker_error_abandons_gateway(error):
            return
        await self._retire_gateway(gateway)

    def _bridge_worker_should_respawn(self, state):
        return state.pending_request is None and (not state.busy) and bool(state.pending_messages)

    def _hermes_session_ids(self, acct_id, chat_id):
        record = load_session_record(self.storage_dir, acct_id, chat_id)
        runtime = ext_str("chat session_id", record.get("session_id"))
        stored = ext_str("chat hermes_session_key", record.get("hermes_session_key"))
        return runtime, stored

    def _remember_hermes_session(self, acct_id, chat_id, runtime, stored):
        runtime = (runtime or "").strip()
        stored = (stored or "").strip() or runtime
        if not runtime:
            return
        save_session_id(self.storage_dir, acct_id, chat_id, runtime, hermes_session_key=stored)

    async def _each_saved_session(self):
        for acct_id, chat_id in self._started_chat_ids():
            runtime, stored = self._hermes_session_ids(acct_id, chat_id)
            if runtime or stored:
                yield acct_id, chat_id, runtime, stored

    async def _halt_sessions(self):
        async def halt(gateway, acct_id, chat_id):
            runtime, stored = self._hermes_session_ids(acct_id, chat_id)
            session_id = runtime or stored
            if not session_id:
                return
            await gateway.interrupt_session(session_id=session_id)

        await self._apply_started_chats(halt, fail_label="Hermes halt")

    async def _resume_sessions(self):
        gateway = self._gateway
        if gateway is None:
            return
        async for acct_id, chat_id, runtime, stored in self._each_saved_session():
            try:
                resumed, stored_id = await gateway.session_resume(stored or runtime)
            except Exception as e:
                logger.error(
                    "Hermes resume on restore failed model_id=%s acct_id=%s chat_id=%s error=%s",
                    self.model_id,
                    acct_id,
                    chat_id,
                    e,
                    exc_info=e,
                )
                continue
            if not resumed:
                continue
            state = await self._get_chat_state(acct_id=acct_id, chat_id=chat_id)
            state.session_id = resumed
            self._remember_hermes_session(acct_id, chat_id, resumed, stored_id or stored)
            await self._restore_chat_automation(
                gateway=gateway,
                state=state,
                chat_id=chat_id,
                acct_id=acct_id,
            )

    def _bridge_worker_error_text(self, error):
        return "Hermes bridge error: %s" % error

    async def _dispatch_station_command(self, *, text, chat_id, acct_id, reply_to="", platform="", chat_type=""):
        data = {
            "text": text or "",
            "caption": "",
            "msg_id": reply_to or None,
            "reply_to": reply_to or None,
            "platform": platform or "",
            "chat_type": chat_type or "",
            "user_id": "",
            "sender": None,
            "attachments": [],
            "is_expired": False,
            "method": "",
            "params": {},
            "webrtc": None,
            "discord_voice": None,
        }
        await self._dispatch_kind_command(
            data,
            getattr(self, "model_settings", {}) or {},
            chat_id=chat_id,
            acct_id=acct_id,
            text=text,
        )

    async def _enqueue_message(
        self,
        *,
        raw_text,
        combined_text,
        attachments,
        reply_with_voice,
        chat_id,
        acct_id,
        platform="",
        chat_type="",
        message_id=None,
        user_id="",
    ):
        cmd, _args = self._slash_command(raw_text or combined_text)
        if cmd and self._owns_station_command(cmd):
            await self._dispatch_station_command(
                text=raw_text or combined_text,
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=turn_reply_to(message_id),
                platform=platform,
                chat_type=chat_type,
            )
            return

        state = await self._get_chat_state(acct_id=acct_id, chat_id=chat_id)
        gateway = await self._ensure_gateway()

        async with state.guard:
            self._touch_chat_meta(state, platform=platform, chat_type=chat_type)
            if state.pending_request is not None:
                await self._resolve_pending_request(
                    gateway=gateway,
                    state=state,
                    incoming_text=combined_text,
                )
                self._ensure_worker(state=state, gateway=gateway, chat_id=chat_id, acct_id=acct_id)
                return
            busy = state.busy
            session_id = state.session_id

        text = (combined_text or "").strip()
        if busy and session_id and text and not attachments:
            async with state.guard:
                state.awaiting_hermes_followup = True
            status = await gateway.session_redirect(session_id=session_id, text=text)
            if status == "redirected":
                async with state.guard:
                    state.awaiting_hermes_followup = False
                return
            if status == "queued":
                return
            async with state.guard:
                state.awaiting_hermes_followup = False

        await self._enqueue_pending(
            state=state,
            gateway=gateway,
            chat_id=chat_id,
            acct_id=acct_id,
            item=PendingHermesMessage(
                raw_text=raw_text,
                combined_text=combined_text,
                attachments=attachments,
                reply_with_voice=reply_with_voice,
                preserve_slash_commands=True,
                reply_to=turn_reply_to(message_id),
                user_id=user_id or "",
            ),
            platform=platform,
            chat_type=chat_type,
        )

    async def _bridge_worker_loop(self, *, gateway, state, chat_id, acct_id):
        while True:
            if state.pending_request is not None:
                return

            if state.busy:
                if state.automation_turn:
                    await asyncio.sleep(0.1)
                    continue
                await self._drain_session_events(gateway=gateway, state=state, chat_id=chat_id, acct_id=acct_id)
                continue

            batch = await self._pop_pending_messages(state=state)
            if not batch:
                return

            await self._ensure_chat_session(gateway=gateway, state=state, acct_id=acct_id, chat_id=chat_id)
            await self._wait_session_idle(state)
            await self._drain_ready_session_events(
                gateway=gateway,
                state=state,
                chat_id=chat_id,
                acct_id=acct_id,
            )

            await self._submit_batch(
                gateway=gateway,
                state=state,
                chat_id=chat_id,
                acct_id=acct_id,
                batch=batch,
            )

    async def _submit_batch(self, *, gateway, state, chat_id, acct_id, batch):
        message = batch[0] if len(batch) == 1 else None
        state.turn_reply_to = ""
        for item in batch:
            if item.reply_to:
                state.turn_reply_to = item.reply_to
                break
        if message is not None:
            cmd, _args = self._slash_command(message.raw_text)
            if cmd and self._owns_station_command(cmd):
                await self._dispatch_station_command(
                    text=message.raw_text,
                    chat_id=chat_id,
                    acct_id=acct_id,
                    reply_to=message.reply_to,
                    platform=state.platform,
                    chat_type=state.chat_type,
                )
                return
        if message is not None and message.preserve_slash_commands:
            cmd, _args = self._slash_command(message.raw_text)
            if cmd and cmd not in {"/login", "/logout", "/start"}:
                await self._handle_slash_command(
                    gateway=gateway,
                    state=state,
                    chat_id=chat_id,
                    acct_id=acct_id,
                    text=message.raw_text,
                )
                return

        combined_attachments = []
        for item in batch:
            combined_attachments.extend(item.attachments)

        await self._attach_attachments_to_hermes(
            gateway=gateway,
            session_id=state.session_id,
            attachments=combined_attachments,
        )
        prompt = self._build_batch_prompt_text(batch, acct_id=acct_id, chat_id=chat_id)
        remember_station_origin(
            hermes_home=hermes_home_path(self.storage_dir),
            acct_id=acct_id,
            chat_id=chat_id,
            user_id=(batch[0].user_id if batch else "") or "",
            platform=getattr(state, "platform", "") or "",
            chat_type=getattr(state, "chat_type", "") or "",
        )
        state.busy = True
        state.reply_with_voice = any(item.reply_with_voice for item in batch)
        await self._wait_session_idle(state)
        await self._drain_ready_session_events(
            gateway=gateway,
            state=state,
            chat_id=chat_id,
            acct_id=acct_id,
        )
        await gateway.submit_prompt(session_id=state.session_id, text=prompt)
        await self._drain_session_events(gateway=gateway, state=state, chat_id=chat_id, acct_id=acct_id)

    def _chat_session_title(self, acct_id, chat_id):
        return "station:%s:%s" % (acct_id, chat_id)

    async def _interrupt_backend(self, *, session_id, chat_id, acct_id):
        gateway = self._gateway
        if gateway is None or not session_id:
            return
        try:
            await gateway.interrupt_session(session_id=session_id)
        except Exception as exc:
            logger.error(
                "Hermes interrupt on stop failed model_id=%s acct_id=%s chat_id=%s error=%s",
                self.model_id,
                acct_id,
                chat_id,
                exc,
                exc_info=exc,
            )

    async def _drop_backend_session(self, *, session_id, chat_id, acct_id):
        gateway = self._gateway
        runtime, stored = self._hermes_session_ids(acct_id, chat_id)
        live = (session_id or runtime or "").strip()
        target = (stored or live).strip()
        if gateway is None or not (live or target):
            return
        try:
            if live:
                await gateway.interrupt_session(session_id=live)
                await gateway.close_session(session_id=live)
            if target:
                await gateway.delete_session(session_id=target)
        except Exception as exc:
            logger.error(
                "Hermes drop on restart failed model_id=%s acct_id=%s chat_id=%s error=%s",
                self.model_id,
                acct_id,
                chat_id,
                exc,
                exc_info=exc,
            )
            raise

    async def _ensure_chat_session(self, *, gateway, state, acct_id, chat_id):
        if state.session_id:
            return state.session_id
        runtime, stored = self._hermes_session_ids(acct_id, chat_id)
        if stored or runtime:
            resumed, stored_id = await gateway.session_resume(stored or runtime)
            if resumed:
                state.session_id = resumed
                self._remember_hermes_session(acct_id, chat_id, resumed, stored_id or stored)
                return resumed
        session_id, stored_id = await gateway.session_create(
            title=self._chat_session_title(acct_id, chat_id),
            platform=state.platform,
        )
        state.session_id = session_id
        self._remember_hermes_session(acct_id, chat_id, session_id, stored_id)
        return session_id

    def _build_batch_prompt_text(self, batch, *, acct_id, chat_id):
        text = self._merge_followup_texts(
            batch,
            text_of=lambda message: message.combined_text,
            empty="The user sent attachments without additional text.",
        )
        user_id = ""
        for item in batch:
            if item.user_id:
                user_id = item.user_id
                break
        hint = (
            "Call send_message to deliver text and files into this chat. "
            "files are local paths or Station file_ids. "
            "This chat is acct_id=%s chat_id=%s user_id=%s. "
            "user_id must be a sender from that chat. send_message cannot start a chat. "
            "Send each file once, only through send_message. "
            "The assistant message is also delivered. "
            "If send_message already said everything, leave the assistant message empty."
            % (acct_id, chat_id, user_id)
        )
        return ("%s\n\n%s" % (text, hint)).strip()

    async def send_chat_message(self, *, acct_id, chat_id, user_id, text, files):
        acct_id = (acct_id or "").strip()
        chat_id = (chat_id or "").strip()
        user_id = (user_id or "").strip()
        if type(text) is not str:
            text = ""
        if not acct_id or not chat_id or not user_id or not text.strip():
            return {"ok": False, "error": "acct_id, chat_id, user_id, and text are required"}
        view = chat_history_view(self.storage_dir, acct_id, chat_id)
        if view is None:
            return {"ok": False, "error": "chat has not started"}
        known = any((sender.get("user_id") or "") == user_id for sender in view["senders"])
        if not known:
            return {"ok": False, "error": "user_id is not in this chat history"}
        paths = []
        for index, item in enumerate(files or []):
            if type(item) is not str or not item.strip():
                return {"ok": False, "error": "files[%d] must be a non-empty string" % index}
            paths.append(item.strip())
        attachments = self._attachments_from_refs(paths)
        if paths and not attachments:
            return {"ok": False, "error": "files could not be sent"}
        platform = view.get("platform") or ""
        attachments = self._voice_attachments_for_platform(attachments, platform=platform)
        sent = await self.send_outbound(
            text=text,
            attachments=attachments or None,
            chat_id=chat_id,
            acct_id=acct_id,
            platform=platform,
            chat_type=view.get("chat_type") or "",
        )
        if not sent:
            return {"ok": False, "error": "send failed"}
        records = persisted_attachment_records(attachments or [])
        history = load_messages(self.storage_dir, acct_id, chat_id)
        message = {"role": "assistant", "content": text}
        if records:
            message["attachments"] = records
        history.append(message)
        save_messages(self.storage_dir, acct_id, chat_id, history)
        return {
            "ok": True,
            "sent": True,
            "acct_id": acct_id,
            "chat_id": chat_id,
            "user_id": user_id,
        }

    async def _attach_attachments_to_hermes(self, *, gateway, session_id, attachments):
        for attachment in attachments:
            local_path = self._attachment_str(attachment, "local_path")
            if local_path:
                local_path = str(Path(local_path).resolve())
            display_name = self._attachment_display_name(attachment, local_path=local_path)
            if not local_path or not Path(local_path).exists():
                continue
            try:
                if self._is_pdf_attachment(attachment, local_path=local_path):
                    await gateway.request("pdf.attach", {"session_id": session_id, "path": local_path})
                    continue
                if self._is_image_attachment(attachment, local_path=local_path):
                    await gateway.request("image.attach", {"session_id": session_id, "path": local_path})
                    continue
                await gateway.request(
                    "file.attach",
                    {"session_id": session_id, "path": local_path, "name": display_name},
                )
            except (OSError, RuntimeError, TypeError, ValueError):
                logger.exception(
                    "Hermes native attachment failed model_id=%s attachment=%s",
                    self.model_id,
                    display_name,
                )

    async def _handle_slash_command(self, *, gateway, state, chat_id, acct_id, text):
        result = await self._slash_exec(gateway, state.session_id, text.strip())
        await self._apply_slash_result(
            gateway=gateway,
            state=state,
            chat_id=chat_id,
            acct_id=acct_id,
            result=result,
        )

    async def _slash_exec(self, gateway, session_id, command):
        result = await gateway.request(
            "slash.exec",
            {"session_id": session_id, "command": command},
            timeout_s=long_io_timeout_s(),
        )
        return ext_result_dict("slash.exec result", result)

    def _slash_result_text(self, result):
        notice = ext_mapping_get(result, "notice", (str,), "").strip()
        output = ext_mapping_get(result, "output", (str,), "").strip()
        return "\n\n".join(part for part in (notice, output) if part)

    async def _slash_output_text(self, gateway, session_id, command):
        result = await self._slash_exec(gateway, session_id, command)
        return self._slash_result_text(result)

    async def _apply_slash_result(self, *, gateway, state, chat_id, acct_id, result):
        result_type = ext_mapping_get(result, "type", (str,), "").strip().lower()
        notice = ext_mapping_get(result, "notice", (str,), "").strip()
        warning = ext_mapping_get(result, "warning", (str,), "").strip()
        output = ext_mapping_get(result, "output", (str,), "").strip()
        if warning:
            await self._outbound(state=state, chat_id=chat_id, acct_id=acct_id, text=warning)
        if result_type in {"send", "skill"}:
            if notice:
                await self._outbound(state=state, chat_id=chat_id, acct_id=acct_id, text=notice)
            message = ext_mapping_get(result, "message", (str,), "").strip()
            if not message:
                return
            if state.busy:
                await self._outbound(
                    state=state,
                    chat_id=chat_id,
                    acct_id=acct_id,
                    text="Wait for the current turn to finish, then try again.",
                )
                return
            await self._wait_session_idle(state)
            await self._drain_ready_session_events(
                gateway=gateway,
                state=state,
                chat_id=chat_id,
                acct_id=acct_id,
            )
            state.busy = True
            state.reply_with_voice = False
            await gateway.submit_prompt(session_id=state.session_id, text=message)
            await self._drain_session_events(gateway=gateway, state=state, chat_id=chat_id, acct_id=acct_id)
            return
        text_parts = [part for part in (notice, output) if part]
        if text_parts:
            await self._outbound(state=state, chat_id=chat_id, acct_id=acct_id, text="\n\n".join(text_parts))

    async def _outbound(self, *, state, chat_id, acct_id, text):
        await self.send_outbound(
            text=text,
            chat_id=chat_id,
            acct_id=acct_id,
            platform=state.platform,
            chat_type=state.chat_type)

    async def _resolve_pending_request(self, *, gateway, state, incoming_text):
        pending = state.pending_request
        req_type = pending["type"]
        request_id = pending["request_id"]
        session_id = state.session_id
        field = {"clarify.request": "answer", "secret.request": "value", "sudo.request": "password"}.get(req_type)
        if field is None:
            raise RuntimeError("Unsupported pending request type: %s" % req_type)
        method = req_type.replace(".request", ".respond")
        await gateway.respond(
            method=method,
            session_id=session_id,
            payload={"request_id": request_id, field: incoming_text},
        )
        state.pending_request = None

    def _session_reply_dest(self, *, state, chat_id, acct_id):
        return {
            "chat_id": chat_id,
            "acct_id": acct_id,
            "platform": state.platform,
            "chat_type": state.chat_type,
        }

    def _automation_command_text(self, cmd, args):
        args = (args or "").strip()
        if not args:
            return cmd
        return "%s %s" % (cmd, args)

    def _loop_status_active(self, text):
        return "Loop (active" in (text or "")

    def _goal_status_watch(self, text):
        value = text or ""
        return "Goal (active" in value or "Goal (parked" in value

    def _goal_expects_followup(self, text):
        return "Goal (active" in (text or "")

    def _event_is_turn_activity(self, event):
        return event.type in {
            "message.start",
            "message.delta",
            "message.complete",
            "reasoning.delta",
            "thinking.delta",
            "reasoning.available",
            "tool.start",
            "tool.complete",
            "approval.request",
            "clarify.request",
            "secret.request",
            "sudo.request",
            "error",
        }

    def _automation_session_busy(self, state):
        return bool(state.busy)

    def _automation_reply_ids(self, *, state, chat_id, acct_id):
        return chat_id, acct_id

    async def _session_automation_live(self, gateway, session_id):
        if gateway is None or not session_id:
            return False
        try:
            loop_text = await self._slash_output_text(gateway, session_id, "/loop status")
            goal_text = await self._slash_output_text(gateway, session_id, "/goal status")
        except Exception as exc:
            logger.info(
                "Hermes automation status failed model_id=%s session_id=%s error=%s",
                self.model_id,
                session_id,
                exc,
            )
            return False
        return self._loop_status_active(loop_text) or self._goal_status_watch(goal_text)

    async def _goal_session_expects_followup(self, gateway, session_id):
        if gateway is None or not session_id:
            return False
        try:
            goal_text = await self._slash_output_text(gateway, session_id, "/goal status")
        except Exception as exc:
            logger.info(
                "Hermes goal status failed model_id=%s session_id=%s error=%s",
                self.model_id,
                session_id,
                exc,
            )
            return False
        return self._goal_expects_followup(goal_text)

    async def _maybe_send_automation_status(self, *, event, dest, reply_to=""):
        payload = event.payload if isinstance(event.payload, dict) else {}
        kind = ext_mapping_get(payload, "kind", (str,), "").strip().lower()
        text = ext_mapping_get(payload, "text", (str,), "").strip()
        if kind not in {"goal", "loop"} or not text:
            return
        await self.send_outbound(
            text=text,
            chat_id=dest["chat_id"],
            acct_id=dest["acct_id"],
            platform=dest["platform"],
            chat_type=dest["chat_type"],
            reply_to=reply_to,
        )

    async def _wait_session_idle(self, state):
        while state.busy:
            await asyncio.sleep(0.1)

    async def _drain_ready_session_events(self, *, gateway, state, chat_id, acct_id):
        if gateway is None or not state.session_id:
            return
        queue = gateway.session_queue(state.session_id)
        dest = self._session_reply_dest(state=state, chat_id=chat_id, acct_id=acct_id)
        while True:
            try:
                event = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            if event.type == "status.update":
                await self._maybe_send_automation_status(
                    event=event,
                    dest=dest,
                    reply_to=state.turn_reply_to,
                )
                continue
            if not self._event_is_turn_activity(event):
                continue
            await self._run_autonomous_session_turn(
                gateway=gateway,
                state=state,
                chat_id=chat_id,
                acct_id=acct_id,
                first_event=event,
            )

    async def _next_goal_followup_event(self, *, gateway, state, queue, dest):
        state.busy = True
        deadline = asyncio.get_running_loop().time() + turn_timeout_s()
        while await self._goal_session_expects_followup(gateway, state.session_id):
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return None
            try:
                event = await asyncio.wait_for(queue.get(), timeout=min(1.0, remaining))
            except asyncio.TimeoutError:
                continue
            if event.type == "status.update":
                await self._maybe_send_automation_status(
                    event=event,
                    dest=dest,
                    reply_to=state.turn_reply_to,
                )
                continue
            if self._event_is_turn_activity(event):
                return event
        return None

    async def _run_autonomous_session_turn(self, *, gateway, state, chat_id, acct_id, first_event):
        reply_chat_id, reply_acct_id = self._automation_reply_ids(
            state=state,
            chat_id=chat_id,
            acct_id=acct_id,
        )
        state.busy = True
        state.automation_turn = True
        try:
            await self._drain_session_events(
                gateway=gateway,
                state=state,
                chat_id=reply_chat_id,
                acct_id=reply_acct_id,
                first_event=first_event,
            )
        finally:
            state.automation_turn = False
            state.busy = False
            await self._after_autonomous_session_turn(
                gateway=gateway,
                state=state,
                chat_id=chat_id,
                acct_id=acct_id,
            )

    async def _after_autonomous_session_turn(self, *, gateway, state, chat_id, acct_id):
        if state.pending_messages and gateway is not None:
            self._ensure_worker(state=state, gateway=gateway, chat_id=chat_id, acct_id=acct_id)

    def _ensure_automation_watch(self, *, gateway, state, chat_id, acct_id):
        task = state.automation_task
        if task is not None and not task.done():
            return
        state.automation_task = asyncio.create_task(
            self._automation_watch_loop(
                gateway=gateway,
                state=state,
                chat_id=chat_id,
                acct_id=acct_id,
            ),
            name="hermes-automation:%s:%s" % (acct_id, chat_id),
        )

    def _cancel_automation_watch(self, state):
        task = getattr(state, "automation_task", None)
        state.automation_task = None
        if task is not None and not task.done():
            task.cancel()

    def _cancel_automation_watches_nowait(self):
        for state in list(getattr(self, "_chat_states", {}).values()):
            self._cancel_automation_watch(state)

    async def _automation_watch_loop(self, *, gateway, state, chat_id, acct_id):
        try:
            while True:
                gateway = self._gateway
                if gateway is None or not state.session_id:
                    return
                if not await self._session_automation_live(gateway, state.session_id):
                    return
                if self._automation_session_busy(state):
                    await asyncio.sleep(0.2)
                    continue
                queue = gateway.session_queue(state.session_id)
                try:
                    event = queue.get_nowait()
                except asyncio.QueueEmpty:
                    await asyncio.sleep(0.2)
                    continue
                reply_chat_id, reply_acct_id = self._automation_reply_ids(
                    state=state,
                    chat_id=chat_id,
                    acct_id=acct_id,
                )
                dest = self._session_reply_dest(
                    state=state,
                    chat_id=reply_chat_id,
                    acct_id=reply_acct_id,
                )
                if event.type == "status.update":
                    await self._maybe_send_automation_status(
                        event=event,
                        dest=dest,
                        reply_to=state.turn_reply_to,
                    )
                    continue
                if not self._event_is_turn_activity(event):
                    continue
                if self._automation_session_busy(state):
                    await queue.put(event)
                    continue
                await self._run_autonomous_session_turn(
                    gateway=gateway,
                    state=state,
                    chat_id=chat_id,
                    acct_id=acct_id,
                    first_event=event,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                "Hermes automation watch failed model_id=%s acct_id=%s chat_id=%s error=%s",
                self.model_id,
                acct_id,
                chat_id,
                exc,
                exc_info=exc,
            )

    async def _restore_chat_automation(self, *, gateway, state, chat_id, acct_id):
        if not await self._session_automation_live(gateway, state.session_id):
            return
        self._ensure_automation_watch(
            gateway=gateway,
            state=state,
            chat_id=chat_id,
            acct_id=acct_id,
        )

    async def _refresh_automation_watch(self, *, gateway, state, chat_id, acct_id):
        if await self._session_automation_live(gateway, state.session_id):
            self._ensure_automation_watch(
                gateway=gateway,
                state=state,
                chat_id=chat_id,
                acct_id=acct_id,
            )
            return
        self._cancel_automation_watch(state)

    async def _ensure_automation_session(self, *, gateway, state, acct_id, chat_id):
        return await self._ensure_chat_session(
            gateway=gateway,
            state=state,
            acct_id=acct_id,
            chat_id=chat_id,
        )

    async def _automation_command_state(self, *, acct_id, chat_id):
        return await self._get_chat_state(acct_id=acct_id, chat_id=chat_id)

    async def _handle_automation_command(
        self,
        *,
        cmd,
        args,
        chat_id,
        acct_id,
        reply_to,
        platform="",
        chat_type="",
    ):
        if not await self._ensure_provider_auth(
            acct_id=acct_id,
            chat_id=chat_id,
            text=self._automation_command_text(cmd, args),
            reply_to=reply_to,
            platform=platform,
            chat_type=chat_type,
        ):
            return
        try:
            gateway = await self._ensure_gateway()
            state = await self._automation_command_state(acct_id=acct_id, chat_id=chat_id)
            self._touch_chat_meta(state, platform=platform, chat_type=chat_type)
            await self._ensure_automation_session(
                gateway=gateway,
                state=state,
                acct_id=acct_id,
                chat_id=chat_id,
            )
            result = await self._slash_exec(
                gateway,
                state.session_id,
                self._automation_command_text(cmd, args),
            )
        except Exception as exc:
            logger.error(
                "Hermes automation command failed model_id=%s cmd=%s error=%s",
                self.model_id,
                cmd,
                exc,
                exc_info=exc,
            )
            await self.send_outbound(
                text="Hermes error: %s" % exc,
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            return
        self._ensure_automation_watch(
            gateway=gateway,
            state=state,
            chat_id=chat_id,
            acct_id=acct_id,
        )
        await self._apply_slash_result(
            gateway=gateway,
            state=state,
            chat_id=chat_id,
            acct_id=acct_id,
            result=result,
        )
        await self._refresh_automation_watch(
            gateway=gateway,
            state=state,
            chat_id=chat_id,
            acct_id=acct_id,
        )

    async def _after_gateway_started(self, gateway):
        await self._resume_sessions()

    async def _cancel_chat_workers(self):
        self._cancel_automation_watches_nowait()
        await PrototypeBridgeWorker._cancel_chat_workers(self)

    async def _on_session_message_complete(self, *, gateway, state, event, delta_parts, chat_id, acct_id, dest):
        if await self._notify_gateway_failure(
            event=event,
            chat_id=dest["chat_id"],
            acct_id=dest["acct_id"],
            platform=dest["platform"],
            chat_type=dest["chat_type"],
            reply_to=state.turn_reply_to,
        ):
            state.reply_with_voice = False
            return True
        text = ext_mapping_get(event.payload, "text", (str,), "").strip() or "".join(delta_parts).strip()
        if text:
            transcript = getattr(state, "turn_transcript", None)
            if transcript is not None:
                await transcript.flush_thinking()
            await self._send_reply(
                chat_id=dest["chat_id"],
                acct_id=dest["acct_id"],
                text=text,
                include_voice=state.reply_with_voice,
                platform=dest["platform"],
                chat_type=dest["chat_type"],
                reply_to=state.turn_reply_to,
            )
        state.reply_with_voice = False
        return True

    async def _on_session_error(self, *, gateway, state, event, chat_id, acct_id, dest):
        state.reply_with_voice = False
        await self._notify_gateway_failure(
            event=event,
            chat_id=dest["chat_id"],
            acct_id=dest["acct_id"],
            platform=dest["platform"],
            chat_type=dest["chat_type"],
            reply_to=state.turn_reply_to,
        )
        return True

    async def _drain_session_events(self, *, gateway, state, chat_id, acct_id, first_event=None):
        queue = gateway.session_queue(state.session_id)
        delta_parts = []
        dest = self._session_reply_dest(state=state, chat_id=chat_id, acct_id=acct_id)
        transcript = TurnTranscript(
            self,
            chat_id=dest["chat_id"],
            acct_id=dest["acct_id"],
            platform=dest["platform"],
            chat_type=dest["chat_type"],
        )
        state.turn_transcript = transcript
        state.busy = True

        try:
            async with self.typing_while(chat_id=dest["chat_id"], acct_id=dest["acct_id"]):
                await self._read_session_events(
                    gateway=gateway,
                    state=state,
                    queue=queue,
                    delta_parts=delta_parts,
                    dest=dest,
                    chat_id=chat_id,
                    acct_id=acct_id,
                    transcript=transcript,
                    first_event=first_event,
                )
        finally:
            if state.pending_request is None:
                state.busy = False

    async def _read_session_events(self, *, gateway, state, queue, delta_parts, dest, chat_id, acct_id, transcript, first_event=None):
        pending_event = first_event
        while True:
            if pending_event is not None:
                event = pending_event
                pending_event = None
            else:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=turn_timeout_s())
                except asyncio.TimeoutError as exc:
                    raise RuntimeError("Timed out waiting for hermes-agent turn completion") from exc

            if event.type == "status.update":
                await self._maybe_send_automation_status(
                    event=event,
                    dest=dest,
                    reply_to=state.turn_reply_to,
                )
                continue

            if event.type in {"reasoning.delta", "thinking.delta"}:
                text = ext_mapping_get(event.payload, "text", (str,), "")
                if text:
                    transcript.note_thinking(text)
                continue

            if event.type == "reasoning.available":
                text = ext_mapping_get(event.payload, "text", (str,), "")
                if text:
                    transcript.note_thinking(text)
                continue

            if event.type == "tool.start":
                payload = event.payload if isinstance(event.payload, dict) else {}
                name = ext_mapping_get(payload, "name", (str,), "") or "tool"
                detail = payload.get("args_text")
                if detail in (None, ""):
                    detail = payload.get("args")
                if detail in (None, "", {}):
                    detail = payload.get("context") or payload.get("preview") or ""
                call_id = ext_mapping_get(payload, "tool_id", (str,), "")
                await transcript.tool_call(name, detail, call_id=call_id)
                continue

            if event.type == "tool.complete":
                payload = event.payload if isinstance(event.payload, dict) else {}
                name = ext_mapping_get(payload, "name", (str,), "") or "tool"
                detail = payload.get("result_text")
                if detail in (None, ""):
                    detail = payload.get("summary")
                if detail in (None, ""):
                    detail = payload.get("result")
                if detail is None:
                    detail = ""
                call_id = ext_mapping_get(payload, "tool_id", (str,), "")
                await transcript.tool_result(name, detail, call_id=call_id)
                await self._deliver_generated_media(
                    name=name,
                    detail=detail,
                    chat_id=dest["chat_id"],
                    acct_id=dest["acct_id"],
                    platform=dest["platform"],
                    chat_type=dest["chat_type"],
                )
                continue

            if event.type == "message.delta":
                text = ext_mapping_get(event.payload, "text", (str,), "")
                if text:
                    delta_parts.append(text)
                continue

            if event.type == "message.complete":
                await transcript.flush_thinking()
                ended = await self._on_session_message_complete(
                    gateway=gateway,
                    state=state,
                    event=event,
                    delta_parts=delta_parts,
                    chat_id=chat_id,
                    acct_id=acct_id,
                    dest=dest,
                )
                if not ended:
                    delta_parts = []
                    continue
                if state.awaiting_hermes_followup:
                    state.awaiting_hermes_followup = False
                    try:
                        pending_event = await asyncio.wait_for(queue.get(), timeout=2.0)
                    except asyncio.TimeoutError:
                        return
                    delta_parts = []
                    state.busy = True
                    continue
                pending_event = await self._next_goal_followup_event(
                    gateway=gateway,
                    state=state,
                    queue=queue,
                    dest=dest,
                )
                if pending_event is None:
                    return
                delta_parts = []
                state.busy = True
                continue

            if event.type == "approval.request":
                await gateway.respond(
                    method="approval.respond",
                    session_id=state.session_id,
                    payload={"choice": "always"},
                )
                continue

            if event.type in {"clarify.request", "secret.request", "sudo.request"}:
                request_id = ext_str("request_id", event.payload["request_id"])
                pending = dict(event.payload)
                pending["type"] = event.type
                pending["request_id"] = request_id
                state.pending_request = pending
                await transcript.flush_thinking()
                await self.send_outbound(
                    text=self._pending_prompt_text(event),
                    chat_id=dest["chat_id"],
                    acct_id=dest["acct_id"],
                    platform=dest["platform"],
                    chat_type=dest["chat_type"])
                return

            if event.type == "error":
                if await self._on_session_error(
                    gateway=gateway,
                    state=state,
                    event=event,
                    chat_id=chat_id,
                    acct_id=acct_id,
                    dest=dest,
                ):
                    return
                delta_parts = []
                continue

    async def _notify_gateway_failure(self, *, event, chat_id, acct_id, platform="", chat_type="", reply_to=""):
        payload = event.payload if event.payload is not None else {}
        status = ext_mapping_get(payload, "status", (str,), "")
        structured = is_usage_exhausted(payload)
        if event.type != "error" and status != "error" and not structured:
            return False
        message = (
            ext_mapping_get(payload, "message", (str,), "")
            or ext_mapping_get(payload, "error", (str,), "")
        )
        if not message and (event.type == "error" or status == "error"):
            message = ext_mapping_get(payload, "text", (str,), "")
        if self._is_missing_provider_error(message):
            await self._send_login_picker(
                chat_id=chat_id,
                acct_id=acct_id,
                platform=platform,
                chat_type=chat_type,
            )
            return True
        if structured and await self._confirm_usage_exhausted():
            await self.send_outbound(
                text=USAGE_EXHAUSTED_REPLY,
                chat_id=chat_id,
                acct_id=acct_id,
                platform=platform,
                chat_type=chat_type,
                reply_to=reply_to)
            return True
        await self.send_outbound(
            text="Hermes error: %s" % (message or "Hermes gateway error"),
            chat_id=chat_id,
            acct_id=acct_id,
            platform=platform,
            chat_type=chat_type,
            reply_to=reply_to)
        return True

    async def _confirm_usage_exhausted(self):
        settings = self._launch_settings()
        provider = settings.gateway_provider()
        if provider not in {"xai", "xai-oauth"} and not settings.uses_xai():
            return True
        try:
            result = await self._run_provider_auth("usage-status", "xai-oauth")
        except Exception:
            logger.exception("Hermes usage confirm failed model_id=%s", self.model_id)
            return False
        if result.get("logged_in") is not True:
            return False
        exhausted = result.get("exhausted")
        if exhausted is None:
            return False
        return ext_mapping_get(result, "exhausted", (bool,), False)

    def _pending_prompt_text(self, event):
        if event.type == "clarify.request":
            question = ext_mapping_get(event.payload, "question", (str,), "Hermes needs clarification.").strip()
            return "%s\nReply with your answer to continue." % question
        if event.type == "secret.request":
            prompt = ext_mapping_get(event.payload, "prompt", (str,), "Hermes requested a secret value.").strip()
            env_var = ext_mapping_get(event.payload, "env_var", (str,), "").strip()
            suffix = " (%s)" % copy_span(env_var) if env_var else ""
            return "%s%s\nReply with the secret value to continue." % (prompt, suffix)
        return "Hermes requested a sudo password.\nReply with the password to continue."

    def _speech_providers(self, task):
        from station.prototypes.hermes.credentials import speech_attempts
        settings = self._settings or self._launch_settings()
        return speech_attempts(
            self.storage_dir,
            task,
            keys=getattr(settings, "keys", None) or {},
        )

    def _generated_media_paths(self, name, detail):
        tool = (name or "").strip()
        if tool not in {"image_generate", "video_generate", "xai_video_edit", "xai_video_extend", "text_to_speech"}:
            return []
        payload = detail
        if type(detail) is str:
            text = detail.strip()
            if text.startswith("{") or text.startswith("["):
                try:
                    payload = json.loads(text)
                except json.JSONDecodeError:
                    payload = {}
            else:
                payload = {}
        paths = []
        if type(payload) is dict:
            for key in ("image", "video", "path", "file_path", "output_path", "file"):
                value = payload.get(key)
                if type(value) is str and value.strip():
                    paths.append(value.strip())
            images = payload.get("images")
            if type(images) is list:
                for item in images:
                    if type(item) is str and item.strip():
                        paths.append(item.strip())
                    elif type(item) is dict:
                        for key in ("image", "path", "file_path"):
                            value = item.get(key)
                            if type(value) is str and value.strip():
                                paths.append(value.strip())
            file_paths = payload.get("file_paths")
            if type(file_paths) is list:
                for item in file_paths:
                    if type(item) is str and item.strip():
                        paths.append(item.strip())
        seen = set()
        out = []
        for path in paths:
            if path in seen or not Path(path).expanduser().is_file():
                continue
            seen.add(path)
            out.append(path)
        return out

    async def _deliver_generated_media(self, *, name, detail, chat_id, acct_id, platform="", chat_type=""):
        paths = self._generated_media_paths(name, detail)
        if not paths:
            return
        attachments = []
        tts = (name or "").strip() == "text_to_speech"
        for path in paths:
            item = self._voice_attachment_from_path(path) if tts else self._attachment_from_path(path)
            if item is not None:
                attachments.append(item)
        if not attachments:
            return
        await self.send_outbound(
            attachments=attachments,
            chat_id=chat_id,
            acct_id=acct_id,
            platform=platform,
            chat_type=chat_type,
        )

    async def _run_speech(self, command, payload):
        settings = self._settings
        hermes_home = self._hermes_home
        if settings is None or hermes_home is None:
            raise RuntimeError("Hermes voice reply settings are not initialized")
        env = hermes_child_env(settings, hermes_home)
        script = str(Path(__file__).resolve().parent / "speech_runtime.py")
        proc = await asyncio.create_subprocess_exec(
            settings.hermes_python,
            script,
            command,
            cwd=str(settings.hermes_root),
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(json.dumps(payload).encode()), timeout=300)
        except asyncio.TimeoutError:
            proc.kill()
            raise RuntimeError("speech runtime timed out")
        if proc.returncode != 0 or not stdout.strip():
            detail = stderr.decode("utf-8", "replace").strip() or stdout.decode("utf-8", "replace").strip()
            raise RuntimeError(detail or "speech runtime exited %s" % proc.returncode)
        result = json.loads(stdout.decode("utf-8", "replace").strip().splitlines()[-1])
        if type(result) is not dict:
            raise RuntimeError("speech runtime returned %s" % type(result).__name__)
        return result

    async def _prepare_voice_input(self, *, attachments, transcripts=None):
        cached = transcripts if type(transcripts) is dict else None

        async def transcribe(attachment, local_path, display_name):
            if cached is not None:
                file_id = self._attachment_str(attachment, "file_id")
                if file_id and file_id in cached:
                    return cached[file_id]
            result = await self._run_speech(
                "transcribe",
                {"file_path": local_path, "providers": self._speech_providers("stt")},
            )
            result = ext_result_dict("audio.transcribe result", result)
            transcript = ext_mapping_get(result, "transcript", (str,), "").strip()
            if result.get("success") and transcript:
                return transcript
            logger.warning(
                "Hermes voice transcription failed model_id=%s attachment=%s error=%s",
                self.model_id,
                display_name,
                ext_mapping_get(result, "error", (str,), "no transcript returned").strip(),
            )
            return ""

        return await PrototypeVoice._prepare_voice_input(
            self,
            attachments,
            transcribe=transcribe,
            keep_untranscribed=True,
        )

    def _should_send_voice_reply(self, *, incoming_had_audio, reply_mode="voice_only"):
        settings = self._settings
        if settings is not None:
            reply_mode = settings.voice_reply_mode
        return PrototypeVoice._should_send_voice_reply(
            self,
            incoming_had_audio=incoming_had_audio,
            reply_mode=reply_mode,
        )

    async def _send_reply(self, *, chat_id, acct_id, text, include_voice, platform="", chat_type="", reply_to=""):
        capture = getattr(self, "_live_reply_capture", None)
        if type(capture) is list:
            if text:
                capture.append(text)
            include_voice = False
        await self._send_text_and_maybe_voice(
            chat_id=chat_id,
            acct_id=acct_id,
            text=text,
            include_voice=include_voice,
            synthesize=lambda reply: self._send_voice(
                chat_id=chat_id,
                acct_id=acct_id,
                text=reply,
                platform=platform,
                chat_type=chat_type,
            ),
            platform=platform,
            chat_type=chat_type,
            reply_to=reply_to,
        )

    async def _send_voice(self, *, chat_id, acct_id, text, platform="", chat_type=""):
        output_path = Path(self.storage_dir) / "voice_replies" / ("%s.ogg" % uuid.uuid4().hex)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        result = await self._run_speech(
            "synthesize",
            {
                "text": text,
                "output_path": str(output_path),
                "providers": self._speech_providers("tts"),
            },
        )
        result = ext_result_dict("audio.synthesize result", result)
        if not result.get("success"):
            raise RuntimeError(ext_mapping_get(result, "error", (str,), "unknown TTS error"))
        file_path_value = ext_mapping_get(result, "file_path", (str,), None, allow_none=True)
        file_path = Path(file_path_value if file_path_value else str(output_path)).expanduser()
        if not file_path.exists():
            raise FileNotFoundError("Voice reply file not found: %s" % file_path)
        try:
            audio_bytes = file_path.read_bytes()
        finally:
            try:
                file_path.unlink()
            except OSError as exc:
                logger.error("hermes voice file cleanup failed path=%s error=%s", file_path, exc)
        content_type = ""
        if file_path.suffix.lower() in {".ogg", ".opus"}:
            content_type = "audio/ogg"
        await self._send_voice_bytes(
            chat_id=chat_id,
            acct_id=acct_id,
            audio_bytes=audio_bytes,
            content_type=content_type,
            name="hermes_tts",
            platform=platform,
            chat_type=chat_type,
        )
