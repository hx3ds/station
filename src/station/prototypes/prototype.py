from station.client.conductor import send_proxy, send_outbound
from station.errors import ExternalError, InternalError, public_chat_error
from station.prototypes.chat_history import clear_chat_history, list_started_chats
from station.prototypes.attachments import (
    PrototypeAttachments,
    normalize_attachments,
)
from station.prototypes.outbound_files import PrototypeOutboundFiles
from station.prototypes.boundary import (
    ext_str,
    validate_inbound_data,
    validate_inbound_message_fields,
)
from .availability import load_availability_mode
from .cli_tools import PrototypeCli
from .commands import PrototypeCommands
from .typing_indicator import TypingWhile
from .pfs import PrototypeFS
from .inbound import InboundMessageContext, PrototypeInbound
from station import logger

UNAVAILABLE_TEXT = "This prototype is currently unavailable."
RESTORED_TEXT = "This prototype is restored."


class Prototype(PrototypeCli, PrototypeCommands, PrototypeAttachments, PrototypeOutboundFiles, PrototypeFS, PrototypeInbound):
    def __init__(
        self,
        app,
        prototype_id,
        model_id,
        model_settings=None,
        *,
        config_file=None,
        secret_file=None,
        client_context=None,
    ):
        if prototype_id is None:
            raise InternalError("prototype_id is required")
        if model_id is None:
            raise InternalError("model_id is required")
        self.app = app
        self.prototype_id = prototype_id
        self.model_id = model_id
        self._model_settings = model_settings if model_settings is not None else {}
        self.config_file = config_file
        self.secret_file = secret_file
        if client_context is not None:
            self.client_context = client_context
        else:
            registry = app["tenants"]
            tenant = registry.get(prototype_id)
            if tenant is None or tenant.client_context is None:
                raise InternalError("client_context required")
            self.client_context = tenant.client_context
        self._fs = None
        self._settings = None
        self._cli_tools = None
        self._awaiting_secret = set()
        self._inbound_bind()

    def _workspace_root(self):
        return self.storage_dir

    def _hosted_by_station(self):
        app = self.app
        if app is None:
            return True
        registry = app.get("tenants")
        if registry is None:
            return True
        return bool(registry.hosts(self.prototype_id))

    async def _check_dependencies(self):
        return

    async def _ensure_dependencies(self):
        if not self._hosted_by_station():
            return
        await self._check_dependencies()

    async def _restart_gateway(self):
        return

    async def _restart_runtime(self):
        return

    async def _recover_runtime(self):
        from station.api.instances import clear_prototype_precheck

        app = self.app
        if app is not None:
            clear_prototype_precheck(app, self.prototype_id)
        await self._ensure_dependencies()
        if getattr(self, "_started", False):
            await self._restart_runtime()
        else:
            await self.start()
            if self._model_process_down():
                await self._restart_runtime()
        await self._ensure_inbound_alive()
        await self._restore_availability()
        if not getattr(self, "_started", False):
            raise RuntimeError("inbound did not start")
        if self._availability_is_down():
            raise RuntimeError("prototype is still unavailable")
        if self._model_process_down():
            raise RuntimeError("model process is still down")

    async def _supervise_runtime(self):
        if not getattr(self, "_started", False):
            return
        await self._ensure_inbound_alive()
        if self._availability_is_down():
            await self._restore_availability()
        if self._model_process_down():
            logger.error("model supervisor recovering model_id=%s", self.model_id)
            await self._restart_runtime()
            await self._ensure_inbound_alive()
            await self._restore_availability()
            if self._model_process_down():
                raise RuntimeError("model process is still down")

    def _launch_settings(self):
        if self._settings is not None:
            return self._settings
        return self._build_settings()

    @property
    def model_settings(self):
        return self._model_settings

    @property
    def prototype_config(self):
        registry = self.app.get("tenants")
        if registry is not None:
            tenant = registry.get(self.prototype_id)
            if tenant is not None:
                from station.config.config import PrototypeConfig

                return PrototypeConfig(
                    id=tenant.id,
                    token=tenant.token,
                    kind=tenant.kind,
                    config_file=tenant.config_file,
                    secret_file=tenant.secret_file,
                    reply_to=tenant.reply_to,
                    config=tenant.config,
                )
        from station.config.config import PrototypeConfig

        token = ""
        if self.client_context is not None and self.client_context.token:
            token = self.client_context.token
        return PrototypeConfig(
            id=self.prototype_id,
            token=token,
            config_file=self.config_file,
            secret_file=self.secret_file,
        )

    @property
    def is_local(self):
        registry = self.app.get("tenants") if self.app is not None else None
        if registry is None:
            return False
        tenant = registry.get(self.prototype_id)
        if tenant is None:
            return False
        return bool(tenant.is_local)

    @property
    def token(self):
        ctx = self.client_context
        if ctx is not None and ctx.token:
            return ctx.token
        return self.prototype_config.token

    def typing_while(self, *, chat_id, acct_id):
        return TypingWhile(self, chat_id=chat_id, acct_id=acct_id)

    async def send_proxy(self, method="send_message", params=None, files=None, chat_id=None, acct_id=None, **kwargs):
        return await send_proxy(
            self.client_context,
            model_id=self.model_id,
            token=self.token,
            method=method,
            params=params,
            files=files,
            chat_id=chat_id,
            acct_id=acct_id,
            **kwargs,
        )

    async def notify_chat_external(self, *, chat_id, acct_id, text):
        text = public_chat_error(text)
        text = "%s You can reach this prototype's support for support. It is shown in the prototype details." % text
        if not chat_id or not acct_id:
            return
        await self.send_outbound(text=text, chat_id=chat_id, acct_id=acct_id)

    async def send_outbound(
        self,
        *,
        text="",
        attachments=None,
        reply_to=None,
        chat_id=None,
        acct_id=None,
        platform="",
        chat_type="",
        keyboard=None,
    ):
        return await send_outbound(
            self,
            text=text,
            attachments=attachments,
            reply_to=reply_to,
            chat_id=chat_id,
            acct_id=acct_id,
            platform=platform,
            chat_type=chat_type,
            keyboard=keyboard,
        )

    def _known_chats(self):
        return list_started_chats(self.storage_dir)

    async def _halt_sessions(self):
        return

    async def _resume_sessions(self):
        return

    def _availability_mode(self):
        return load_availability_mode(self.storage_dir)

    def _availability_is_passive(self):
        return self._availability_mode() != "active"

    def _availability_is_down(self):
        return bool(getattr(self, "_availability_down", False))

    def _chat_notice(self, *, acct_id, chat_id, platform="", chat_type=""):
        return {
            "acct_id": acct_id or "",
            "chat_id": chat_id or "",
            "platform": platform or "",
            "chat_type": chat_type or "",
        }

    def _expecting_reply_chats(self):
        found = {}

        def add(acct_id, chat_id, platform="", chat_type=""):
            acct = acct_id or ""
            chat = chat_id or ""
            if not acct or not chat:
                return
            found[(acct, chat)] = self._chat_notice(
                acct_id=acct,
                chat_id=chat,
                platform=platform,
                chat_type=chat_type,
            )

        for key in list(getattr(self, "_chat_queues", {}) or {}):
            if type(key) is tuple and len(key) == 2:
                add(key[0], key[1])
        states = getattr(self, "_chat_states", None) or {}
        for key, state in list(states.items()):
            busy = bool(getattr(state, "busy", False))
            pending = bool(getattr(state, "pending_messages", None))
            if not busy and not pending:
                continue
            acct_id, chat_id = "", ""
            if type(key) is str and ":" in key:
                acct_id, chat_id = key.split(":", 1)
            add(acct_id, chat_id, getattr(state, "platform", ""), getattr(state, "chat_type", ""))
        turn_key = getattr(self, "_turn_chat_key", None)
        intake = getattr(self, "intake", None)
        turn_active = intake.is_active() if intake is not None else getattr(self, "_turn_active", False)
        if turn_active and type(turn_key) is tuple and len(turn_key) == 2:
            add(turn_key[0], turn_key[1])
        live = getattr(self, "_live_by_chat", None) or {}
        for key, state in list(live.items()):
            chat_id = getattr(state, "chat_id", "") or ""
            acct_id = getattr(state, "acct_id", "") or ""
            if type(key) is str and (not chat_id or not acct_id) and ":" in key:
                acct_id, chat_id = key.split(":", 1)
            add(acct_id, chat_id, getattr(state, "platform", ""), getattr(state, "chat_type", ""))
        try:
            from station.prototypes.chat_history import list_unread_messages

            for row in list_unread_messages(self.storage_dir):
                add(row.get("acct_id"), row.get("chat_id"), row.get("platform"), row.get("chat_type"))
        except Exception as e:
            logger.error(
                "unread chat scan failed model_id=%s error=%s",
                self.model_id,
                e,
                exc_info=e,
            )
        return list(found.values())

    async def _notify_chats(self, chats, text):
        for chat in chats:
            acct_id = chat.get("acct_id") or ""
            chat_id = chat.get("chat_id") or ""
            if not acct_id or not chat_id:
                continue
            try:
                await self.send_outbound(
                    text=text,
                    chat_id=chat_id,
                    acct_id=acct_id,
                    platform=chat.get("platform") or "",
                    chat_type=chat.get("chat_type") or "",
                )
            except Exception as e:
                logger.error(
                    "availability notice failed model_id=%s acct_id=%s chat_id=%s error=%s",
                    self.model_id,
                    acct_id,
                    chat_id,
                    e,
                    exc_info=e,
                )

    async def _notify_known_chats(self, text):
        await self._notify_chats(self._known_chats(), text)

    async def _reply_unavailable(self, *, chat_id, acct_id, platform="", chat_type="", reply_to=""):
        if not chat_id or not acct_id:
            return
        await self.send_outbound(
            text=UNAVAILABLE_TEXT,
            chat_id=chat_id,
            acct_id=acct_id,
            reply_to=reply_to,
            platform=platform,
            chat_type=chat_type,
        )

    async def _reject_if_unavailable(self, data, *, chat_id, acct_id, allow_commands=False):
        if not self._availability_is_down() or not self._availability_is_passive():
            return False
        fields = validate_inbound_message_fields(data)
        if allow_commands:
            cmd, _args = self._slash_command(fields["text"])
            if cmd:
                return False
        await self._reply_unavailable(
            chat_id=chat_id,
            acct_id=acct_id,
            platform=fields["platform"],
            chat_type=fields["chat_type"],
            reply_to="" if fields["msg_id"] is None else str(fields["msg_id"]),
        )
        return True

    async def _quiesce(self):
        if getattr(self, "_availability_down", False):
            return
        expecting = self._expecting_reply_chats()
        self._availability_down = True
        self._availability_restored = False
        try:
            await self._halt_sessions()
        except Exception as e:
            logger.error(
                "halt sessions failed model_id=%s error=%s",
                self.model_id,
                e,
                exc_info=e,
            )
        if self._availability_is_passive():
            await self._notify_chats(expecting, UNAVAILABLE_TEXT)
            return
        await self._notify_known_chats(UNAVAILABLE_TEXT)

    async def _restore_availability(self):
        was_down = bool(getattr(self, "_availability_down", False))
        already = bool(getattr(self, "_availability_restored", False))
        self._availability_restored = True
        self._availability_down = False
        if already and not was_down:
            return
        if not self._availability_is_passive():
            await self._notify_known_chats(RESTORED_TEXT)
        try:
            await self._resume_sessions()
        except Exception as e:
            logger.error(
                "resume sessions failed model_id=%s error=%s",
                self.model_id,
                e,
                exc_info=e,
            )

    def _message_attachments(self, data):
        return normalize_attachments(data.get("attachments"))

    async def _ensure_attachment_ready(self, attachment):
        file_id = attachment.get("file_id")
        if not file_id:
            return None
        meta = await self.download_chat_file(file_id=file_id)
        if not meta:
            return None
        return self.resolve_file_id(file_id)

    def _slash_command(self, text):
        t = ext_str("text", text if text is not None else "")
        if not t.startswith("/"):
            return "", ""
        parts = t.split(None, 1)
        cmd = parts[0].split("@", 1)[0].lower()
        args = parts[1] if len(parts) > 1 else ""
        return cmd, args

    async def _open_inbound_context(
        self,
        data,
        model_id,
        model_settings,
        *,
        chat_id=None,
        acct_id=None,
        request_id=None,
    ):
        if await self._prepare_inbound(
            data,
            model_id,
            model_settings,
            chat_id=chat_id,
            acct_id=acct_id,
            request_id=request_id,
        ):
            return None
        fields = validate_inbound_message_fields(data)
        attachments = await self._materialize_attachments(
            normalize_attachments(fields["attachments"])
        )
        return InboundMessageContext(
            data=data,
            fields=fields,
            attachments=attachments,
            model_id=model_id,
            model_settings=model_settings if model_settings is not None else {},
            chat_id="" if chat_id is None else ext_str("chat_id", chat_id),
            acct_id="" if acct_id is None else ext_str("acct_id", acct_id),
            request_id=request_id,
        )

    def _passes_inbound_guards(self, ctx):
        acct_id = ext_str("acct_id", ctx.acct_id)
        if not acct_id:
            raise ExternalError("acct_id is required")
        ctx.acct_id = acct_id
        if not ctx.text and not ctx.attachments and ctx.data.get("raw") is None:
            return False
        return True

    async def _prepare_inbound(self, data, model_id, model_settings, *, chat_id=None, acct_id=None, request_id=None):
        if data.get("is_expired"):
            await self.on_subscription_expired(
                model_id,
                data,
                model_settings,
                chat_id=chat_id,
                acct_id=acct_id,
                request_id=request_id,
            )
            return True
        webrtc = getattr(self, "handle_webrtc_message", None)
        if webrtc is not None and await webrtc(
            data,
            model_id=model_id,
            chat_id=chat_id,
            acct_id=acct_id,
            request_id=request_id,
        ):
            return True
        discord = getattr(self, "handle_discord_voice_message", None)
        if discord is not None and await discord(
            data,
            model_id=model_id,
            chat_id=chat_id,
            acct_id=acct_id,
            request_id=request_id,
        ):
            return True
        return False

    async def _handle_kind_command(self, *, cmd, args, chat_id, acct_id, reply_to, model_settings, platform="", chat_type=""):
        return False

    async def _restart_chat(self, *, chat_id, acct_id):
        if not acct_id or not chat_id:
            return
        clear_chat_history(self.storage_dir, acct_id, chat_id)

    async def _handle_model_config_command(self, *, cmd, args, chat_id, acct_id, reply_to, model_settings, platform="", chat_type=""):
        return False

    async def _consume_or_request_secret(self, ctx):
        return False

    async def _handle_inbound_setup(self, ctx):
        if await self._dispatch_kind_command(
            ctx.data,
            ctx.model_settings,
            chat_id=ctx.chat_id,
            acct_id=ctx.acct_id,
            text=ctx.text,
        ):
            return True
        return await self._consume_or_request_secret(ctx)

    async def _dispatch_kind_command(self, data, model_settings, *, chat_id=None, acct_id=None, text=None):
        fields = validate_inbound_message_fields(data)
        source = fields["text"] if text is None else text
        cmd, args = self._slash_command(source)
        if not cmd:
            return False
        msg_id = fields["msg_id"]
        reply_to = "" if msg_id is None else str(msg_id)
        if reply_to.startswith("callback:") and fields["reply_to"]:
            reply_to = fields["reply_to"]
        elif reply_to.startswith("callback:"):
            reply_to = ""
        if await self._handle_model_config_command(
            cmd=cmd,
            args=args,
            chat_id=chat_id,
            acct_id=acct_id,
            reply_to=reply_to,
            model_settings=model_settings,
            platform=fields["platform"],
            chat_type=fields["chat_type"],
        ):
            return True
        if await self._handle_kind_command(
            cmd=cmd,
            args=args,
            chat_id=chat_id,
            acct_id=acct_id,
            reply_to=reply_to,
            model_settings=model_settings,
            platform=fields["platform"],
            chat_type=fields["chat_type"],
        ):
            return True
        if await self._handle_basic_command(
            cmd=cmd,
            args=args,
            chat_id=chat_id,
            acct_id=acct_id,
            reply_to=reply_to,
            model_settings=model_settings,
            platform=fields["platform"],
            chat_type=fields["chat_type"],
        ):
            return True
        # Unknown slash commands are treated as /help. Station owns every /cmd.
        await self._send_help(
            chat_id=chat_id,
            acct_id=acct_id,
            reply_to=reply_to,
            platform=fields["platform"],
            chat_type=fields["chat_type"])
        return True

    async def _handle_command_impl(self, data, model_id, model_settings, chat_id=None, acct_id=None, request_id=None):
        if await self._reject_if_unavailable(data, chat_id=chat_id, acct_id=acct_id, allow_commands=True):
            return None
        await self._dispatch_kind_command(data, model_settings, chat_id=chat_id, acct_id=acct_id)
        return None

    async def _handle_message_impl(self, data, model_id, model_settings, chat_id=None, acct_id=None, request_id=None):
        if await self._reject_if_unavailable(data, chat_id=chat_id, acct_id=acct_id):
            return
        ctx = await self._open_inbound_context(
            data,
            model_id,
            model_settings,
            chat_id=chat_id,
            acct_id=acct_id,
            request_id=request_id,
        )
        if ctx is None:
            return
        if not self._passes_inbound_guards(ctx):
            return
        if await self._handle_inbound_setup(ctx):
            return
        await self._handle_inbound_context(ctx)

    async def _handle_inbound_context(self, ctx):
        echo = getattr(self, "echo_inbound", None)
        if echo is None:
            return
        await echo(
            ctx.data,
            echo_file=True,
            chat_id=ctx.chat_id,
            acct_id=ctx.acct_id,
            request_id=ctx.request_id,
        )

    async def on_subscription_expired(self, model_id, data, model_settings, chat_id=None, acct_id=None, request_id=None):
        fields = validate_inbound_message_fields(data)
        echo = getattr(self, "echo_inbound", None)
        if chat_id and echo is not None:
            await echo(
                data,
                chat_id=chat_id,
                acct_id=acct_id,
                request_id=request_id,
            )
        if self.client_context:
            await self.send_outbound(
                text="subscription expired",
                chat_id=chat_id,
                acct_id=acct_id,
                platform=fields["platform"],
                chat_type=fields["chat_type"])

    async def handle_event(self, data, model_id, model_settings, chat_id=None, acct_id=None, request_id=None):
        data = validate_inbound_data(data, label="event data")
        logger.debug("event received model_id=%s", model_id)
        chat_opened = data.get("chat_opened")
        if chat_opened is not None:
            from station.prototypes.boundary import ext_dict

            chat_opened = ext_dict("chat_opened", chat_opened)
            opened = getattr(self, "handle_discord_voice_chat_opened", None)
            if opened is None:
                return
            await opened(
                chat_opened,
                model_id=model_id,
                chat_id=chat_id,
                acct_id=acct_id,
                request_id=request_id,
            )

    async def handle_pause(self, request):
        raise ExternalError("Model does not support pause")

    async def handle_resume(self, request):
        raise ExternalError("Model does not support resume")

    async def handle_rewind(self, request):
        raise ExternalError("Model does not support rewind")

    async def reload(self, model_settings=None):
        self._model_settings = model_settings
        self._settings = None
        await self._ensure_dependencies()
        return None
