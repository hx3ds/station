import json
import os
import secrets
import shutil
from pathlib import Path

from station import logger
from station.errors import ExternalError
from station.prototypes.boundary import ext_mapping_get
from station.prototypes.chat_history import (
    history_sender,
    load_messages,
    note_chat_opened,
    persisted_attachment_records,
    save_messages,
    set_messages_read,
    with_attachment_notes,
)
from station.prototypes.cron_control import remember_station_origin
from station.prototypes.dependencies import require_import
from station.prototypes.eva.mention import group_starts_turn, inbound_history_text
from station.prototypes.eva.tools import check_unread_page, format_fetched_messages, format_unread_notice
from station.api.send_route import station_send_url
from station.prototypes.hermes.config import hermes_home_path
from station.prototypes.hermes.credentials import toolsets_for
from station.prototypes.hermes.gateway_client import HermesGatewayProcess
from station.prototypes.hermes.prototype import HermesPrototype
from station.prototypes.hermes.worker import HermesChatBridgeState
from station.prototypes.launch_settings import merge_launch_settings
from station.prototypes.model_config import load_overlay
from station.prototypes.prototype import Prototype
from station.timeouts import BoundedLock

from .intake import UnreadTurn
from .memory import Memory, memory_options_from_mapping
from .prop import ensure_prop, prop_options, stop_prop
from .tools import AnyaToolsServer

PLUGIN_NAME = "anya"
STATION_PLUGIN = "station-chat"
TOOLSETS = ("file", "terminal", "web", "station", "anya")
DEVELOPER_CATEGORY = "developer"
PLUGIN_FILES = Path(__file__).resolve().parent / "plugin_files"
SHARED_ACCT = "anya"
SHARED_CHAT = "session"


def _working_memory_text(units):
    live = []
    for unit in sorted(units, key=lambda row: row["id"] or 0):
        content = (unit.get("content") or "").strip()
        if not content:
            continue
        if (unit.get("category") or "").strip() == DEVELOPER_CATEGORY:
            continue
        live.append(content)
    return "\n\n".join(live)


def _detached_hermes_session(error):
    text = str(error).lower()
    return "not in memory" in text or "session not found" in text


def _install_plugin(hermes_home):
    dest = Path(hermes_home) / "plugins" / PLUGIN_NAME
    dest.mkdir(parents=True, exist_ok=True)
    for name in ("plugin.yaml", "__init__.py"):
        shutil.copyfile(PLUGIN_FILES / name, dest / name)
    soul_src = PLUGIN_FILES / "SOUL.md"
    if soul_src.is_file():
        shutil.copyfile(soul_src, Path(hermes_home) / "SOUL.md")
    return dest


class AnyaPrototype(HermesPrototype):
    def __init__(self, app, prototype_id, model_id, model_settings=None, *, config_file=None, secret_file=None):
        HermesPrototype.__init__(
            self,
            app,
            prototype_id,
            model_id,
            model_settings=model_settings,
            config_file=config_file,
            secret_file=secret_file,
        )
        self.intake = UnreadTurn(self)
        self.memory = None
        self._working_memory_text = ""
        self._memory_lock = BoundedLock(where="anya memory")
        self._tools = AnyaToolsServer(self)
        self._active_turn_read = None
        self._shared_hermes_state = None
        self._automation_dest = None

    def _gateway_label(self):
        return "Anya"

    def _clear_gateway_state(self):
        super()._clear_gateway_state()
        state = self._shared_hermes_state
        if state is None:
            return
        self._cancel_automation_watch(state)
        state.session_id = ""
        state.busy = False

    def _build_settings(self):
        settings = super()._build_settings()
        settings.enabled_toolsets = toolsets_for(
            base=TOOLSETS,
            storage_dir=self.storage_dir,
            keys=settings.keys or {},
            video=bool(settings.video_enabled),
            disabled=settings.disabled_toolsets,
        )
        if "anya" not in settings.enabled_toolsets:
            settings.enabled_toolsets.append("anya")
        if "station" not in settings.enabled_toolsets:
            settings.enabled_toolsets.append("station")
        if self._prop_options().get("enabled") and "prop" not in settings.enabled_toolsets:
            settings.enabled_toolsets.append("prop")
        return settings

    async def _handle_command_impl(self, data, model_id, model_settings, chat_id=None, acct_id=None, request_id=None):
        self.intake.note_arrived_chat(data, chat_id, acct_id)
        return await Prototype._handle_command_impl(
            self,
            data,
            model_id,
            model_settings,
            chat_id=chat_id,
            acct_id=acct_id,
            request_id=request_id,
        )

    async def _handle_message_impl(self, data, model_id, model_settings, chat_id=None, acct_id=None, request_id=None):
        self.intake.note_arrived_chat(data, chat_id, acct_id)
        return await Prototype._handle_message_impl(
            self,
            data,
            model_id,
            model_settings,
            chat_id=chat_id,
            acct_id=acct_id,
            request_id=request_id,
        )

    async def _handle_inbound_setup(self, ctx):
        if not group_starts_turn(ctx):
            return False
        return await Prototype._handle_inbound_setup(self, ctx)

    async def _check_dependencies(self):
        await super()._check_dependencies()
        require_import("tantivy", "Anya requires the tantivy package")
        require_import("transformers", "Anya requires the transformers package")
        raw = merge_launch_settings(
            self.model_settings or {},
            config_file=self.config_file,
            secret_file=self.secret_file,
            overlay=load_overlay(self.storage_dir),
        )
        options = memory_options_from_mapping(raw)
        if options["allow_download"]:
            return
        tokenizer_name = options["tokenizer_name"]
        safe_name = tokenizer_name.replace("/", "_").replace("\\", "_")
        local_path = os.path.join(options["tokenizer_dir"], safe_name)
        if not os.path.isdir(local_path):
            raise RuntimeError(
                "anya tokenizer %r not found at %s and allow_download=false"
                % (tokenizer_name, local_path)
            )

    def _hermes_config_payload(self, settings):
        config = super()._hermes_config_payload(settings)
        config["memory_enabled"] = False
        disabled = [item for item in (config.get("disabled_toolsets") or []) if item]
        if "memory" not in disabled:
            disabled.append("memory")
        disabled = [name for name in disabled if name != "vision"]
        if settings.video_enabled:
            disabled = [name for name in disabled if name not in {"video", "video_gen"}]
        else:
            for name in ("video", "video_gen"):
                if name not in disabled:
                    disabled.append(name)
        config["disabled_toolsets"] = disabled
        agent = dict(config.get("agent") or {})
        agent["disabled_toolsets"] = [name for name in disabled if name != "vision"]
        if "memory" not in agent["disabled_toolsets"]:
            agent["disabled_toolsets"].append("memory")
        if not agent.get("image_input_mode"):
            agent["image_input_mode"] = "native"
        config["agent"] = agent
        plugins = dict(config.get("plugins") or {})
        plugins["enabled"] = [STATION_PLUGIN, PLUGIN_NAME]
        config["plugins"] = plugins
        onboarding = dict(config.get("onboarding") or {})
        onboarding["profile_build"] = "off"
        config["onboarding"] = onboarding
        return config

    async def _prepare_hermes_home(self, *, hermes_home, settings):
        await super()._prepare_hermes_home(hermes_home=hermes_home, settings=settings)
        await self._ensure_memory()
        await self._tools.start()
        options = self._prop_options()
        if options.get("enabled") and options.get("autostart"):
            ensure_prop(options)
        _install_plugin(hermes_home)

    async def _start_gateway_locked(self):
        settings = self._build_settings()
        Path(settings.workspace_dir).expanduser().mkdir(parents=True, exist_ok=True)
        if not settings.hermes_root.exists():
            raise FileNotFoundError("Anya runtime root not found: %s" % settings.hermes_root)
        hermes_home = hermes_home_path(self.storage_dir)
        await self._prepare_hermes_home(hermes_home=hermes_home, settings=settings)
        self._write_hermes_config(hermes_home=hermes_home, settings=settings)
        gateway = HermesGatewayProcess(settings=settings, hermes_home=hermes_home)
        send_token = secrets.token_hex(32)
        self._send_token = send_token
        await gateway.start(extra_env={
            "STATION_SEND_URL": station_send_url(self.app),
            "STATION_SEND_TOKEN": send_token,
            "STATION_MODEL_ID": self.model_id,
            "ANYA_TOOLS_URL": self._tools.url,
            "ANYA_TOOLS_TOKEN": self._tools.token,
            "ANYA_LLM_URL": self._tools.llm_url,
            "ANYA_PROMPT_URL": self._tools.prompt_url,
            "ANYA_HISTORY": "1" if self._history_enabled() else "0",
            "HERMES_CRON_TICKER": "1",
        })
        self._settings = settings
        self._hermes_home = hermes_home
        logger.info(
            "Anya gateway started model_id=%s provider=%s model=%s workspace=%s",
            self.model_id,
            settings.gateway_provider(),
            settings.model,
            settings.workspace_dir,
        )
        return gateway

    async def _handle_inbound_context(self, ctx):
        if not await self._ensure_provider_auth(
            acct_id=ctx.acct_id,
            chat_id=ctx.chat_id,
            text=ctx.text,
            reply_to=ctx.reply_to,
            platform=ctx.platform,
            chat_type=ctx.chat_type,
        ):
            return
        remaining, transcript, had_audio = await self._prepare_voice_input(attachments=ctx.attachments)
        combined_text = self._combine_user_text(text=ctx.text, transcript_text=transcript)
        reply_with_voice = self._should_send_voice_reply(incoming_had_audio=had_audio)
        if not combined_text and not remaining:
            if had_audio:
                await self.send_outbound(
                    text="Anya could not transcribe the audio message. Check the STT provider or send a clearer recording.",
                    chat_id=ctx.chat_id,
                    acct_id=ctx.acct_id,
                    platform=ctx.platform,
                    chat_type=ctx.chat_type,
                )
            return
        note_chat_opened(
            self.storage_dir,
            ctx.acct_id,
            ctx.chat_id,
            platform=ctx.platform,
            chat_type=ctx.chat_type,
            user_id=ctx.user_id,
            sender=ctx.sender,
        )
        attachment_records = persisted_attachment_records(remaining or [])
        history_text = inbound_history_text(
            combined_text,
            attachments=attachment_records,
            photo=any((item.get("type") or "") in {"photo", "image"} for item in attachment_records),
            audio=had_audio,
        )
        starts_turn = group_starts_turn(ctx)
        if history_text:
            async with self.intake.queue_lock():
                self.intake.append_user_turn(
                    acct_id=ctx.acct_id,
                    chat_id=ctx.chat_id,
                    user_text=history_text,
                    attachments=attachment_records,
                    sender=history_sender(ctx.user_id, ctx.sender),
                    platform=ctx.platform,
                    chat_type=ctx.chat_type,
                    unread=True,
                    starts_turn=starts_turn,
                )
        if not starts_turn:
            return
        remember_station_origin(
            hermes_home=hermes_home_path(self.storage_dir),
            acct_id=ctx.acct_id,
            chat_id=ctx.chat_id,
            user_id=ctx.user_id,
            platform=ctx.platform,
            chat_type=ctx.chat_type,
        )
        await self._run_hermes_chat_turn(
            chat_id=ctx.chat_id,
            acct_id=ctx.acct_id,
            text=combined_text,
            reply_to=ctx.reply_to,
            platform=ctx.platform,
            chat_type=ctx.chat_type,
            user_id=ctx.user_id,
            sender=ctx.sender,
            user_recorded=bool(history_text),
            hermes_attachments=remaining or [],
            reply_with_voice=reply_with_voice,
            from_queue=True,
            transcript=transcript,
        )

    async def _run_chat_turn(self, **kwargs):
        return await self._run_hermes_chat_turn(**kwargs)

    def _turn_text(
        self,
        *,
        acct_id,
        chat_id,
        user_id,
        fetched,
        source_text,
        transcript,
        voice_attachment,
        photo_data_url,
        attachment_records,
        from_queue,
    ):
        prompt_parts = []
        if source_text:
            prompt_parts.append(source_text)
        if transcript:
            if prompt_parts:
                prompt_parts.append("")
            prompt_parts.append(
                "The following transcript is authoritative evidence of what was spoken in the audio attachment."
            )
            prompt_parts.append(transcript)
        elif voice_attachment:
            prompt_parts.append("[NO SPEECH]")
        if photo_data_url and not prompt_parts and not fetched:
            prompt_parts.append("Please analyze the attached image and respond to the user.")
        prompt_text = "\n".join(prompt_parts).strip()
        parts = []
        if prompt_text:
            parts.append(with_attachment_notes(prompt_text, None if from_queue else attachment_records))
        fetched_text = format_fetched_messages(fetched)
        if fetched_text:
            parts.append("Messages fetched this turn, newest first:\n%s" % fetched_text)
        model_body = "\n\n".join(parts).strip()
        if not model_body:
            return ""
        if acct_id or chat_id or user_id:
            return "Current chat acct_id=%s chat_id=%s user_id=%s.\n%s" % (
                acct_id,
                chat_id,
                user_id,
                model_body,
            )
        return model_body

    async def _run_hermes_chat_turn(
        self,
        *,
        chat_id,
        acct_id,
        text="",
        reply_to=None,
        platform="",
        chat_type="",
        user_id="",
        sender=None,
        user_recorded=False,
        quiet_if_busy=False,
        from_queue=False,
        hermes_attachments=None,
        reply_with_voice=False,
        transcript="",
        **_ignored,
    ):
        await self._ensure_memory()
        fetch_n, _unread_limit = self._chat_limits()
        claimed = await self.intake.claim(fetch_n=fetch_n)
        if claimed is None:
            if quiet_if_busy:
                return False
            return
        state, fetched = claimed
        self._turn_clock_held = True
        self._turn_chat_key = (acct_id, chat_id)
        self._active_turn_read = state
        ok = False
        try:
            source_text = "" if from_queue or user_recorded else (text or "")
            fetched_attachments = await self._attachments_from_fetched(fetched)
            fetched_transcripts = await self._transcribe_fetched_audio(fetched_attachments)
            fetched_remaining, fetched_transcript, fetched_had_audio = await self._prepare_voice_input(
                attachments=fetched_attachments,
                transcripts=fetched_transcripts,
            )
            if fetched_had_audio:
                self._store_fetched_audio_transcripts(fetched, fetched_transcripts)
            if fetched_transcript:
                transcript = "\n\n".join(part for part in (transcript, fetched_transcript) if part)
            if fetched_had_audio and not reply_with_voice:
                reply_with_voice = self._should_send_voice_reply(incoming_had_audio=True)
            attachments = list(hermes_attachments or [])
            attachments.extend(fetched_remaining)
            model_text = self._turn_text(
                acct_id=acct_id,
                chat_id=chat_id,
                user_id=user_id or "",
                fetched=fetched,
                source_text=source_text,
                transcript=transcript,
                voice_attachment=None,
                photo_data_url="",
                attachment_records=None,
                from_queue=from_queue or user_recorded,
            )
            if not model_text:
                notice = format_unread_notice(self.storage_dir, acct_id=acct_id, chat_id=chat_id)
                if not notice:
                    ok = True
                    return
                if notice.startswith("Unread messages remain in the chat that started this turn"):
                    model_text = "Unread messages remain in the chat that started this turn. Read them."
                else:
                    model_text = "Unread messages remain in chat history."
            gateway = await self._ensure_gateway()
            session_state = self._shared_state()
            session_state.reply_with_voice = bool(reply_with_voice)
            session_state.turn_reply_to = reply_to or ""
            session_state.platform = platform or ""
            session_state.chat_type = chat_type or ""
            await self._ensure_shared_session(gateway, session_state)
            session_state.busy = True
            await self._drain_ready_session_events(
                gateway=gateway,
                state=session_state,
                chat_id=chat_id,
                acct_id=acct_id,
            )
            session_state.busy = True
            await self._submit_shared_prompt(
                gateway,
                session_state,
                model_text,
                attachments,
            )
            await self._drain_session_events(
                gateway=gateway,
                state=session_state,
                chat_id=chat_id,
                acct_id=acct_id,
            )
            ok = True
        except Exception:
            logger.exception("anya turn failed model_id=%s chat_id=%s", self.model_id, chat_id)
            shared = self._shared_hermes_state
            if shared is not None:
                shared.busy = False
            await self.send_outbound(
                text="Anya turn failed.",
                chat_id=chat_id,
                acct_id=acct_id,
                platform=platform or "",
                chat_type=chat_type or "",
                reply_to=reply_to or "",
            )
        finally:
            self._turn_chat_key = None
            self._active_turn_read = None
            if not ok:
                self.intake.revert_reads(state)
            self.intake.release()
            if ok:
                await self.intake.kick()
        return ok

    async def _run_queued_unread_turn(self, item):
        started = False
        self._note_turn_started()
        try:
            started = await self._run_chat_turn(
                chat_id=item["chat_id"],
                acct_id=item["acct_id"],
                text="",
                platform=item.get("platform") or "",
                chat_type=item.get("chat_type") or "",
                user_id=item.get("user_id") or "",
                sender=item.get("sender"),
                user_recorded=True,
                from_queue=True,
                quiet_if_busy=True,
            )
        except Exception:
            logger.exception(
                "anya queued turn failed chat_id=%s",
                item.get("chat_id") or "",
            )
            started = False
        finally:
            self._end_turn_clock(started)
        if started is False:
            async with self.intake.queue_lock():
                self.intake.scheduled = False
            await self.intake.kick()

    async def _check_unread_messages(self):
        state = self._active_turn_read
        if state is None:
            return {"ok": False, "error": "no active turn"}
        _fetch_n, unread_limit = self._chat_limits()
        async with self.intake.queue_lock():
            page = check_unread_page(self.storage_dir, limit=unread_limit)
            for ref in page["refs"]:
                key = (ref["acct_id"], ref["chat_id"], ref["id"])
                state.checked.append({
                    "ref": ref,
                    "was_read_before": key in state.read_before,
                })
            set_messages_read(self.storage_dir, page["refs"], read=True)
        return {
            "ok": True,
            "messages": page["messages"],
            "remaining": page["remaining"],
        }

    def _shared_state(self):
        state = self._shared_hermes_state
        if state is None:
            state = HermesChatBridgeState()
            self._shared_hermes_state = state
        return state

    async def _get_chat_state(self, *, acct_id, chat_id):
        return self._shared_state()

    def _extra_restart_chats(self, *, all_chats):
        return [(SHARED_ACCT, SHARED_CHAT)]

    async def _transcribe_fetched_audio(self, attachments):
        by_id = {}
        for attachment in attachments or []:
            file_id = (attachment.get("file_id") or "").strip()
            local_path = (attachment.get("local_path") or "").strip()
            if not file_id or not local_path:
                continue
            if not self._is_audio_attachment(attachment, local_path=local_path):
                continue
            result = await self._run_speech(
                "transcribe",
                {"file_path": local_path, "providers": self._speech_providers("stt")},
            )
            text = ""
            if type(result) is dict:
                text = (result.get("transcript") or "").strip() if result.get("success") else ""
            if text:
                by_id[file_id] = text
        return by_id

    def _store_fetched_audio_transcripts(self, fetched, by_id):
        if not by_id:
            return
        grouped = {}
        for item in fetched or []:
            acct_id = item.get("acct_id") or ""
            chat_id = item.get("chat_id") or ""
            message_id = item.get("id") or ""
            pieces = []
            for record in item.get("attachments") or []:
                spoken = by_id.get((record.get("file_id") or "").strip())
                if spoken:
                    pieces.append(spoken)
            if not pieces:
                continue
            spoken = "\n\n".join(pieces)
            content = (item.get("content") or "").strip()
            if spoken not in content:
                item["content"] = ("%s\n\n%s" % (content, spoken)).strip() if content else spoken
            if acct_id and chat_id and message_id:
                grouped.setdefault((acct_id, chat_id), {})[message_id] = item["content"]
        for (acct_id, chat_id), updates in grouped.items():
            messages = load_messages(self.storage_dir, acct_id, chat_id)
            changed = False
            for message in messages:
                updated = updates.get(message.get("id") or "")
                if not updated or message.get("content") == updated:
                    continue
                message["content"] = updated
                changed = True
            if changed:
                save_messages(self.storage_dir, acct_id, chat_id, messages)

    async def _attachments_from_fetched(self, fetched):
        attachments = []
        seen = set()
        for item in fetched or []:
            for record in item.get("attachments") or []:
                file_id = (record.get("file_id") or "").strip()
                if not file_id or file_id in seen:
                    continue
                seen.add(file_id)
                path = ""
                try:
                    path = self.resolve_file_id(file_id)
                except Exception:
                    path = ""
                attachments.append({
                    "file_id": file_id,
                    "type": record.get("type") or "",
                    "content_type": record.get("mime") or "",
                    "file_name": record.get("name") or "",
                    "local_path": path,
                })
        return attachments

    async def _submit_shared_prompt(self, gateway, state, text, attachments):
        await self._ensure_shared_session(gateway, state)
        await self._attach_attachments_to_hermes(
            gateway=gateway,
            session_id=state.session_id,
            attachments=attachments,
        )
        try:
            await gateway.submit_prompt(session_id=state.session_id, text=text)
        except RuntimeError as exc:
            if not _detached_hermes_session(exc):
                raise
            logger.info(
                "Anya session detached model_id=%s session_id=%s; resuming stored session",
                self.model_id,
                state.session_id,
            )
            state.session_id = ""
            await self._ensure_shared_session(gateway, state)
            await self._attach_attachments_to_hermes(
                gateway=gateway,
                session_id=state.session_id,
                attachments=attachments,
            )
            await gateway.submit_prompt(session_id=state.session_id, text=text)

    async def _ensure_shared_session(self, gateway, state):
        if not state.session_id:
            runtime, stored = self._hermes_session_ids(SHARED_ACCT, SHARED_CHAT)
            if stored or runtime:
                resumed, stored_id = await gateway.session_resume(stored or runtime)
                if resumed:
                    state.session_id = resumed
                    self._remember_hermes_session(SHARED_ACCT, SHARED_CHAT, resumed, stored_id or stored)
            if not state.session_id:
                session_id, stored_id = await gateway.session_create(title="anya", platform=state.platform)
                state.session_id = session_id
                self._remember_hermes_session(SHARED_ACCT, SHARED_CHAT, session_id, stored_id)
        settings = self._build_settings()
        await self._config_set_live(
            gateway,
            state.session_id,
            model=(settings.model or "").strip(),
            effort=(settings.reasoning_effort or "").strip(),
        )
        return state.session_id

    def _automation_dest_path(self):
        return Path(self.storage_dir) / "anya" / "automation.json"

    def _save_automation_dest(self, *, acct_id, chat_id, platform="", chat_type=""):
        dest = {
            "acct_id": acct_id or "",
            "chat_id": chat_id or "",
            "platform": platform or "",
            "chat_type": chat_type or "",
        }
        self._automation_dest = dest
        path = self._automation_dest_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dest), encoding="utf-8")

    def _load_automation_dest(self):
        dest = self._automation_dest
        if dest and dest.get("chat_id") and dest.get("acct_id"):
            return dest
        path = self._automation_dest_path()
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                loaded = None
            if type(loaded) is dict and loaded.get("chat_id") and loaded.get("acct_id"):
                self._automation_dest = loaded
                return loaded
        chats = self._known_chats()
        if chats:
            chat = chats[0]
            dest = {
                "acct_id": chat.get("acct_id") or "",
                "chat_id": chat.get("chat_id") or "",
                "platform": chat.get("platform") or "",
                "chat_type": chat.get("chat_type") or "",
            }
            self._automation_dest = dest
            return dest
        return {"acct_id": "", "chat_id": "", "platform": "", "chat_type": ""}

    def _automation_session_busy(self, state):
        return self.intake.is_active() or bool(state.busy)

    def _automation_reply_ids(self, *, state, chat_id, acct_id):
        dest = self._load_automation_dest()
        reply_chat_id = dest.get("chat_id") or chat_id
        reply_acct_id = dest.get("acct_id") or acct_id
        if dest.get("platform"):
            state.platform = dest.get("platform") or ""
        if dest.get("chat_type"):
            state.chat_type = dest.get("chat_type") or ""
        return reply_chat_id, reply_acct_id

    async def _automation_command_state(self, *, acct_id, chat_id):
        return self._shared_state()

    async def _ensure_automation_session(self, *, gateway, state, acct_id, chat_id):
        await self._ensure_memory()
        return await self._ensure_shared_session(gateway, state)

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
        self._save_automation_dest(
            acct_id=acct_id,
            chat_id=chat_id,
            platform=platform,
            chat_type=chat_type,
        )
        state = self._shared_state()
        self._touch_chat_meta(state, platform=platform, chat_type=chat_type)
        await super()._handle_automation_command(
            cmd=cmd,
            args=args,
            chat_id=chat_id,
            acct_id=acct_id,
            reply_to=reply_to,
            platform=platform,
            chat_type=chat_type,
        )

    async def _apply_slash_result(self, *, gateway, state, chat_id, acct_id, result):
        result_type = ext_mapping_get(result, "type", (str,), "").strip().lower()
        if result_type not in {"send", "skill"}:
            await super()._apply_slash_result(
                gateway=gateway,
                state=state,
                chat_id=chat_id,
                acct_id=acct_id,
                result=result,
            )
            return
        if self.intake.is_active() or state.busy:
            await super()._apply_slash_result(
                gateway=gateway,
                state=state,
                chat_id=chat_id,
                acct_id=acct_id,
                result=result,
            )
            return
        self.intake.hold()
        try:
            await super()._apply_slash_result(
                gateway=gateway,
                state=state,
                chat_id=chat_id,
                acct_id=acct_id,
                result=result,
            )
        finally:
            self.intake.release()
            await self.intake.kick()

    async def _run_autonomous_session_turn(self, *, gateway, state, chat_id, acct_id, first_event):
        owned = self.intake.is_active()
        if not owned:
            self.intake.hold()
        try:
            await super()._run_autonomous_session_turn(
                gateway=gateway,
                state=state,
                chat_id=chat_id,
                acct_id=acct_id,
                first_event=first_event,
            )
        finally:
            if not owned:
                self.intake.release()
                await self.intake.kick()

    async def _after_autonomous_session_turn(self, *, gateway, state, chat_id, acct_id):
        return

    def _cancel_automation_watches_nowait(self):
        super()._cancel_automation_watches_nowait()
        state = self._shared_hermes_state
        if state is not None:
            self._cancel_automation_watch(state)

    async def _resume_sessions(self):
        await super()._resume_sessions()
        gateway = self._gateway
        if gateway is None:
            return
        state = self._shared_state()
        await self._ensure_shared_session(gateway, state)
        dest = self._load_automation_dest()
        self._touch_chat_meta(
            state,
            platform=dest.get("platform") or "",
            chat_type=dest.get("chat_type") or "",
        )
        await self._restore_chat_automation(
            gateway=gateway,
            state=state,
            chat_id=dest.get("chat_id") or SHARED_CHAT,
            acct_id=dest.get("acct_id") or SHARED_ACCT,
        )

    def _launch_raw(self):
        return merge_launch_settings(
            self.model_settings or {},
            config_file=self.config_file,
            secret_file=self.secret_file,
            overlay=load_overlay(self.storage_dir),
        )

    def _prop_options(self):
        return prop_options(self._launch_raw())

    def _history_enabled(self):
        history = ext_mapping_get(self._launch_raw(), "history", (dict,), {})
        return ext_mapping_get(history, "enabled", (bool,), False)

    def _history_limits(self):
        history = ext_mapping_get(self._launch_raw(), "history", (dict,), {})
        max_turns = ext_mapping_get(history, "max_turns", (int,), 100)
        max_mb = ext_mapping_get(history, "max_mb", (int,), 200)
        if max_turns <= 0:
            raise ExternalError("history.max_turns must be a positive int")
        if max_mb <= 0:
            raise ExternalError("history.max_mb must be a positive int")
        return max_turns, max_mb * 1024 * 1024

    def _chat_limits(self):
        raw = self._launch_raw()
        history = ext_mapping_get(raw, "history", (dict,), {})
        limits = ext_mapping_get(raw, "limits", (dict,), {})
        fetch_n = ext_mapping_get(history, "fetch_n", (int,), 20)
        unread_limit = ext_mapping_get(limits, "unread_limit", (int,), 50)
        if fetch_n <= 0:
            fetch_n = 20
        if unread_limit <= 0:
            unread_limit = 50
        return fetch_n, unread_limit

    async def stop(self):
        tools = self._tools
        memory = self.memory
        self.memory = None
        if tools is not None:
            await tools.stop()
        if memory is not None:
            await memory.stop()
        stop_prop()
        return await super().stop()

    async def _ensure_memory(self):
        if self.memory is not None:
            return
        async with self._memory_lock:
            if self.memory is not None:
                return
            storage = Path(self.storage_dir).resolve()
            mem_db_path = str(storage / "anya" / "memory.db")
            mem_index_path = str(storage / "anya" / "tantivy_db")
            os.makedirs(os.path.dirname(mem_db_path), exist_ok=True)
            os.makedirs(mem_index_path, exist_ok=True)
            raw = merge_launch_settings(
                self.model_settings or {},
                config_file=self.config_file,
                secret_file=self.secret_file,
                overlay=load_overlay(self.storage_dir),
            )
            memory = Memory(
                db_path=mem_db_path,
                index_path=mem_index_path,
                **memory_options_from_mapping(raw),
            )
            await memory.start()
            self.memory = memory
            await self._refresh_working_memory_text()

    async def _refresh_working_memory_text(self):
        memory = self.memory
        if memory is None:
            self._working_memory_text = ""
            return
        units = await memory.working_units()
        self._working_memory_text = _working_memory_text(units)
