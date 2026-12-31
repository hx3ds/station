import os

from station import logger
from station.errors import ExternalError
from station.prototypes.copyfmt import copy_span, copy_value
from station.prototypes.dependencies import require_ffmpeg_for_voice
from station.prototypes.effort import PrototypeEffort
from station.prototypes.gateway_lifecycle import PrototypeGateway
from station.prototypes.model_config import (
    SECRET_DELETE_HINT,
    PrototypeModelConfig,
    load_overlay,
    looks_like_secret,
    overlay_drop,
    save_overlay,
)
from station.prototypes.prototype import Prototype
from station.prototypes.speech import PrototypeSpeech
from station.prototypes.workspace import PrototypeWorkspace
from station.prototypes.xai_usage import fetch_xai_usage_text
from station.timeouts import long_io_timeout_s, wait

from .attachments import GrokAttachments
from .auth_flow import GrokCliAuthFlow
from .client import (
    AUTH_HINT,
    GrokGateway,
    require_unified_grok,
    list_grok_models,
    load_grok_oauth,
    run_grok_logout,
)
from .config import GrokLaunchSettings
from .worker import GrokWorker

GROK_EFFORTS = ("low", "medium", "high", "xhigh")
_MODEL_CALLBACK_MAX = 64
_MODEL_BUTTONS_PER_PAGE = 10
_MODEL_BUTTONS_PER_ROW = 2


def grok_model_pages(models, *, current):
    buttons = []
    too_long = []
    seen = set()
    for model_id in models:
        model_id = (model_id or "").strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        callback = "/model %s" % model_id
        if len(callback.encode("utf-8")) > _MODEL_CALLBACK_MAX:
            too_long.append(model_id)
            continue
        label = model_id
        if model_id == current:
            label = "%s · current" % label
        buttons.append({"text": label, "id": callback})
    pages = []
    for start in range(0, len(buttons), _MODEL_BUTTONS_PER_PAGE):
        chunk = buttons[start:start + _MODEL_BUTTONS_PER_PAGE]
        rows = []
        row = []
        for button in chunk:
            row.append(button)
            if len(row) == _MODEL_BUTTONS_PER_ROW:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        pages.append(rows)
    return pages, too_long


def grok_model_list_text(*, current, page, page_count, too_long, last_page):
    shown = current or "(CLI default)"
    lines = ["Current model: %s" % copy_value(shown)]
    if page_count == 0 and not too_long:
        lines.append("No Grok models were listed.")
        lines.append("Set one with %s <name>." % copy_span("/model"))
        return "\n".join(lines)
    if page_count == 0:
        lines.append("These models do not fit on a button.")
    elif page_count == 1:
        lines.append("Tap a model to set it.")
    else:
        lines.append("Tap a model to set it (%s/%s)." % (page, page_count))
    if last_page and too_long:
        lines.append("Too long for a button: %s" % ", ".join(copy_span(name) for name in too_long))
        lines.append("Set those with %s <name>." % copy_span("/model"))
    return "\n".join(lines)


class GrokPrototype(PrototypeEffort, PrototypeModelConfig, GrokCliAuthFlow, PrototypeWorkspace, GrokWorker, GrokAttachments, PrototypeSpeech, PrototypeGateway, Prototype):
    WORKSPACE_OVERRIDE_NAME = "grok_workspace"
    effort_levels = GROK_EFFORTS

    def __init__(self, app, prototype_id, model_id, model_settings=None, *, config_file=None, secret_file=None):
        super().__init__(
            app,
            prototype_id,
            model_id,
            model_settings=model_settings,
            config_file=config_file,
            secret_file=secret_file,
        )
        self._init_gateway_lifecycle()
        self._init_bridge_worker(worker_name="grok-worker")
        self._init_device_auth()

    def _gateway_label(self):
        return "Grok"

    def _build_settings(self, *, workspace_override=None):
        if workspace_override is None:
            workspace_override = self._loaded_workspace_override()
        overlay = load_overlay(self.storage_dir)

        def build(current_overlay):
            return GrokLaunchSettings.from_model_settings(
                self.model_settings,
                default_workspace=self.storage_dir,
                default_grok_home=os.path.join(self.storage_dir, "grok_home"),
                config_file=self.config_file,
                secret_file=self.secret_file,
                workspace_override=workspace_override,
                overlay=current_overlay,
            )

        settings = build(overlay)
        if settings.api_key and not looks_like_secret(settings.api_key):
            overlay_drop(overlay, self._config_api_key_path())
            save_overlay(self.storage_dir, overlay)
            self._settings = None
            settings = build(overlay)
        return settings

    def _config_api_key_path(self):
        return "keys.xai_api_key"

    def _config_requires_key(self, settings):
        return not settings.api_key and not settings.has_cached_login()

    def _config_accepts_key_message(self, settings):
        return True

    def _secret_prompt(self):
        return "\n".join([
            "This model needs an API key or a Grok login.",
            "Send %s for a device code, or %s <api_key>." % (copy_span("/login"), copy_span("/key")),
            "An xai- key also works as a message.",
            AUTH_HINT,
            SECRET_DELETE_HINT,
        ])

    async def _check_dependencies(self):
        settings = self._build_settings()
        await require_unified_grok(settings)
        require_ffmpeg_for_voice(settings.voice_reply_mode)

    async def _start_gateway_locked(self):
        settings = self._build_settings()
        os.makedirs(settings.workspace_dir, exist_ok=True)
        gateway = await GrokGateway(settings).start()
        self._settings = self._build_settings()
        logger.info(
            "Grok bridge started model_id=%s workspace=%s model=%s authenticated=%s",
            self.model_id,
            settings.workspace_dir,
            settings.model or "(default)",
            gateway.authenticated,
        )
        return gateway

    async def _after_overlay_change(self, previous=None):
        self._settings = None
        if self._gateway is not None:
            await self._restart_gateway()

    def _effort_default_label(self):
        return "(CLI default)"

    def _settings_extra_lines(self):
        lines = list(super()._settings_extra_lines())
        settings = self._build_settings()
        lines.append("Thinking effort: %s" % copy_value(settings.reasoning_effort))
        return lines

    def _kind_help_commands(self):
        return [
            ("/models", "List models"),
            ("/login", "Device-code sign-in"),
            ("/logout", "Sign out"),
            ("/usage", "Show Grok subscription"),
            ("/workspace", "Show or set workspace"),
            ("/cwd", "Show or set workspace"),
        ]

    async def _handle_model_config_command(
        self,
        *,
        cmd,
        args,
        chat_id,
        acct_id,
        reply_to,
        model_settings,
        platform="",
        chat_type="",
    ):
        if cmd == "/models" or (cmd == "/model" and not (args or "").strip()):
            await self._send_model_list(
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            return True
        return await super()._handle_model_config_command(
            cmd=cmd,
            args=args,
            chat_id=chat_id,
            acct_id=acct_id,
            reply_to=reply_to,
            model_settings=model_settings,
            platform=platform,
            chat_type=chat_type,
        )

    async def _send_model_list(self, *, chat_id, acct_id, reply_to, platform, chat_type):
        settings = self._build_settings()
        try:
            models, default_model = await wait(list_grok_models(settings), long_io_timeout_s(), "grok list models")
        except (OSError, RuntimeError, TimeoutError) as exc:
            logger.error("Grok list models failed model_id=%s error=%s", self.model_id, exc)
            await self.send_outbound(
                text="Grok models could not be listed: %s" % exc,
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            return
        current = settings.model or default_model
        pages, too_long = grok_model_pages(models, current=current)
        page_count = len(pages)
        if page_count == 0:
            await self.send_outbound(
                text=grok_model_list_text(
                    current=current,
                    page=0,
                    page_count=0,
                    too_long=too_long,
                    last_page=True,
                ),
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            return
        for index, rows in enumerate(pages, start=1):
            await self.send_outbound(
                text=grok_model_list_text(
                    current=current,
                    page=index,
                    page_count=page_count,
                    too_long=too_long,
                    last_page=index == page_count,
                ),
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
                keyboard=rows,
            )

    async def _handle_kind_command(self, *, cmd, args, chat_id, acct_id, reply_to, model_settings, platform="", chat_type=""):
        if cmd == "/start":
            return True
        if cmd == "/login":
            reply = await self._start_login(
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            await self.send_outbound(
                text=reply,
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            return True
        if cmd == "/usage":
            await self._handle_usage_command(
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            return True
        if cmd == "/logout":
            await self._logout(
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            return True
        if cmd not in {"/workspace", "/cwd"}:
            return False
        await self._handle_workspace_command(
            args=args,
            chat_id=chat_id,
            acct_id=acct_id,
            platform=platform,
            chat_type=chat_type,
        )
        return True

    async def _before_teardown_gateway(self):
        await self._cancel_device_auth()

    async def _logout(self, *, chat_id, acct_id, reply_to, platform, chat_type):
        await self._cancel_device_auth(acct_id=acct_id)
        self._drop_api_key()
        settings = self._build_settings()
        try:
            await run_grok_logout(settings)
        except Exception as exc:
            logger.error("Grok logout failed model_id=%s error=%s", self.model_id, exc, exc_info=exc)
            await self.send_outbound(
                text="Grok logout failed: %s" % exc,
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            return
        await self._restart_gateway()
        await self.send_outbound(
            text="Signed out of Grok.",
            chat_id=chat_id,
            acct_id=acct_id,
            reply_to=reply_to,
            platform=platform,
            chat_type=chat_type,
        )

    async def _handle_usage_command(self, *, chat_id, acct_id, reply_to, platform, chat_type):
        settings = self._build_settings()
        if settings.api_key:
            text = "\n".join([
                "This model is using a Grok key, so there is no subscription usage to show.",
                "The key is billed on the account that created it.",
                "Send %s to switch to sign-in. That removes the API key." % copy_span("/login"),
            ])
        else:
            try:
                token, user_id = await load_grok_oauth(settings)
                if not token:
                    text = "Sign in with %s to see the Grok subscription." % copy_span("/login")
                else:
                    text = await fetch_xai_usage_text(access_token=token, user_id=user_id)
            except (ExternalError, OSError, RuntimeError, TimeoutError, ValueError) as exc:
                logger.error("Grok usage failed model_id=%s error=%s", self.model_id, exc)
                text = "Grok usage failed: %s" % exc
        await self.send_outbound(
            text=text,
            chat_id=chat_id,
            acct_id=acct_id,
            reply_to=reply_to,
            platform=platform,
            chat_type=chat_type,
        )

    async def _consume_or_request_secret(self, ctx):
        text = (ctx.text or "").strip()
        if not text or text.startswith("/"):
            return False
        settings = self._config_settings()
        requires = self._config_requires_key(settings)
        key = (ctx.acct_id, ctx.chat_id)
        pending = self._awaiting_secret_keys()
        if looks_like_secret(text):
            await self._put_overlay_value(self._config_api_key_path(), text)
            pending.discard(key)
            await self.send_outbound(
                text=self._config_saved_reply("API key", secret=True),
                chat_id=ctx.chat_id,
                acct_id=ctx.acct_id,
                reply_to=ctx.reply_to,
                platform=ctx.platform,
                chat_type=ctx.chat_type,
            )
            return True
        if key in pending:
            pending.discard(key)
        if not requires:
            return False
        pending.add(key)
        await self.send_outbound(
            text=self._secret_prompt(),
            chat_id=ctx.chat_id,
            acct_id=ctx.acct_id,
            reply_to=ctx.reply_to,
            platform=ctx.platform,
            chat_type=ctx.chat_type,
        )
        return True

    def _drop_api_key(self):
        overlay = self._config_overlay()
        overlay_drop(overlay, self._config_api_key_path())
        save_overlay(self.storage_dir, overlay)
        self._settings = None

    async def _handle_inbound_context(self, ctx):
        remaining, transcript, had_audio = await self._prepare_hosted_voice_input(ctx.attachments)
        combined = self._combine_user_text(text=ctx.text, transcript_text=transcript)
        message, image_paths = await self._build_prompt_payload(
            text=combined,
            attachments=remaining,
            acct_id=ctx.acct_id,
            chat_id=ctx.chat_id,
        )
        if not message and not image_paths:
            return
        await self._enqueue_turn(
            message=message,
            image_paths=image_paths,
            chat_id=ctx.chat_id,
            acct_id=ctx.acct_id,
            platform=ctx.platform,
            chat_type=ctx.chat_type,
            reply_with_voice=self._should_send_voice_reply(
                incoming_had_audio=had_audio,
                reply_mode=self._voice_reply_mode(),
            ),
            reply_to=ctx.reply_to,
        )
