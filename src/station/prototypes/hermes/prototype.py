import asyncio
import json
import os
import secrets
import shutil
from pathlib import Path

from station import logger
from station.errors import ExternalError
from station.prototypes.chat_history import (
    history_sender,
    load_messages,
    new_message_id,
    note_chat_opened,
    persisted_attachment_records,
    save_messages,
    with_attachment_notes,
)
from station.prototypes.copyfmt import copy_span, copy_value
from station.prototypes.cron_control import (
    cronjob_call,
    format_cron_jobs,
    load_cron_enabled,
    save_cron_enabled,
)
from station.prototypes.dependencies import require_ffmpeg_for_voice, require_hermes_runtime
from station.prototypes.effort import PrototypeEffort, effort_status_text
from station.prototypes.commands import PrototypeCommands
from station.prototypes.gateway_lifecycle import PrototypeGateway
from station.prototypes.webrtc import PrototypeWebRTC
from station.prototypes.discord_voice import PrototypeDiscordVoice
from station.prototypes.model_config import (
    PrototypeModelConfig,
    SECRET_DELETE_HINT,
    load_overlay,
    overlay_drop,
    overlay_put,
    save_overlay,
)
from station.prototypes.prototype import Prototype

from station.api.send_route import station_send_url

from .auth_flow import HermesAuthFlow
from .config import HermesLaunchSettings, hermes_home_path
from .catalog import find_model, keep_provider_family, load_provider_catalog
from .credentials import (
    KEY_PROVIDER_OPTIONS,
    MODEL_TASKS,
    SLOT_CHAT_PROVIDERS,
    TASK_COMMANDS,
    TASK_MODEL_PROVIDERS,
    image_attempts,
    key_cred_id,
    load_task_models,
    parse_key_command,
    parse_model_command,
    parse_task_model_command,
    pin_provider_for_cred,
    record_save,
)
from .boot import boot_hermes_process
from .config_write import hermes_config_payload, hermes_thinking_flag, write_hermes_config
from .live_voice import HermesLiveVoice
from .worker import HermesWorker


class HermesPrototype(PrototypeEffort, PrototypeModelConfig, HermesAuthFlow, HermesWorker, HermesLiveVoice, PrototypeWebRTC, PrototypeDiscordVoice, PrototypeGateway, Prototype):
    def __init__(self, app, prototype_id, model_id, model_settings=None, *, config_file=None, secret_file=None):
        Prototype.__init__(
            self,
            app,
            prototype_id,
            model_id,
            model_settings=model_settings,
            config_file=config_file,
            secret_file=secret_file,
        )
        self._init_gateway_lifecycle()
        self._init_bridge_worker(worker_name="hermes-worker")
        self._init_auth_flow()
        self._init_live_voice()
        self._hermes_home = None

    def _gateway_label(self):
        return "Hermes"

    def _clear_gateway_state(self):
        self._cancel_automation_watches_nowait()
        self._hermes_home = None

    def _build_settings(self):
        return HermesLaunchSettings.from_model_settings(
            self.model_settings,
            default_workspace=self.storage_dir,
            config_file=self.config_file,
            secret_file=self.secret_file,
            overlay=load_overlay(self.storage_dir),
        )

    def _config_api_key_path(self):
        settings = self._launch_settings()
        if settings.uses_local_llm():
            return "local_llm.api_key"
        provider = (settings.provider or "").strip().lower()
        mapping = {
            "openrouter": "keys.openrouter_api_key",
            "openai": "keys.openai_api_key",
            "openai-codex": "keys.openai_api_key",
            "anthropic": "keys.anthropic_api_key",
            "groq": "keys.groq_api_key",
            "xai": "keys.xai_api_key",
            "xai-oauth": "keys.xai_api_key",
            "minimax": "keys.minimax_api_key",
            "minimax-oauth": "keys.minimax_api_key",
            "mistral": "keys.mistral_api_key",
            "google": "keys.google_api_key",
            "gemini": "keys.gemini_api_key",
        }
        return mapping.get(provider, "keys.openai_api_key")

    def _key_provider_options_text(self):
        return " · ".join(copy_span("/key %s <api_key>" % name) for name in KEY_PROVIDER_OPTIONS)

    def _key_usage_text(self):
        return "\n".join(
            [
                "Usage: %s <api_key> or %s <provider> <api_key>" % (copy_span("/key"), copy_span("/key")),
                "Providers: %s" % self._key_provider_options_text(),
                SECRET_DELETE_HINT,
            ]
        )

    def _key_need_provider_text(self):
        return "\n".join(
            [
                "This key does not show its provider.",
                "Send %s <provider> <api_key>." % copy_span("/key"),
                "Providers: %s" % self._key_provider_options_text(),
                SECRET_DELETE_HINT,
            ]
        )

    async def _save_hermes_api_key(self, value, slot):
        overlay = self._config_overlay()
        overlay_put(overlay, "keys.%s" % slot, value.strip())
        overlay_put(overlay, "model.provider", SLOT_CHAT_PROVIDERS.get(slot, "openai"))
        overlay_drop(overlay, "model.model")
        save_overlay(self.storage_dir, overlay)
        record_save(self.storage_dir, key_cred_id(slot))
        await self._after_overlay_change()

    def _task_provider_options_text(self):
        return " · ".join(copy_span(name) for name in TASK_MODEL_PROVIDERS)

    def _task_model_usage_text(self, task=""):
        task_name = (task or "").strip().lower()
        if task_name:
            return "\n".join(
                [
                    "Usage: %s <provider> <model> or %s <provider> <model>"
                    % (copy_span("/model %s" % task_name), copy_span("/%s" % task_name)),
                    "Providers: %s" % self._task_provider_options_text(),
                    "Reset: %s <provider> reset" % copy_span("/%s" % task_name),
                ]
            )
        return "\n".join(
            [
                "Usage: %s <name>" % copy_span("/model"),
                "or %s <task> <provider> <model>" % copy_span("/model"),
                "or %s <provider> <model>" % copy_span("/<task>"),
                "Tasks: %s" % " · ".join(copy_span(name) for name in MODEL_TASKS),
                "Providers: %s" % self._task_provider_options_text(),
            ]
        )

    def _task_model_status_text(self, task=""):
        settings = self._config_settings()
        pins = load_task_models(self.storage_dir)
        lines = []
        task_name = (task or "").strip().lower()
        if not task_name:
            lines.append("Model: %s" % copy_value(settings.model))
            lines.append("Provider: %s" % copy_value(settings.gateway_provider() or settings.provider))
        tasks = [task_name] if task_name else list(MODEL_TASKS)
        shown = False
        for name in tasks:
            rows = pins.get(name) or {}
            if not rows:
                if task_name:
                    lines.append("%s: (provider default)" % name)
                continue
            shown = True
            lines.append("%s:" % name)
            for provider in TASK_MODEL_PROVIDERS:
                model = rows.get(provider)
                if model:
                    lines.append("  %s %s" % (provider, copy_value(model)))
        if not task_name and not shown:
            lines.append("Task models: (provider default)")
        if task_name:
            lines.append(self._task_model_usage_text(task_name))
        else:
            lines.append(self._task_model_usage_text())
        return "\n".join(lines)

    def _current_chat_pin_provider(self):
        settings = self._launch_settings()
        return pin_provider_for_cred(
            {
                "kind": "oauth" if (settings.gateway_provider() or "") in {"nous", "openai-codex", "minimax-oauth", "xai-oauth"} else "key",
                "provider": settings.gateway_provider() or settings.provider,
                "chat_provider": settings.gateway_provider() or settings.provider,
            }
        )

    async def _save_task_model(self, task, provider, model):
        overlay = self._config_overlay()
        pins = dict(overlay.get("task_models") or {})
        task_pins = dict(pins.get(task) or {})
        task_pins[provider] = model
        pins[task] = task_pins
        overlay["task_models"] = pins
        if task == "chat" and provider == self._current_chat_pin_provider():
            overlay_put(overlay, "model.model", model)
        save_overlay(self.storage_dir, overlay)
        await self._after_overlay_change()

    async def _reset_task_model(self, task, provider):
        overlay = self._config_overlay()
        pins = dict(overlay.get("task_models") or {})
        task_pins = dict(pins.get(task) or {})
        task_pins.pop(provider, None)
        if task_pins:
            pins[task] = task_pins
        else:
            pins.pop(task, None)
        if pins:
            overlay["task_models"] = pins
        else:
            overlay.pop("task_models", None)
        if task == "chat" and provider == self._current_chat_pin_provider():
            overlay_drop(overlay, "model.model")
        save_overlay(self.storage_dir, overlay)
        await self._after_overlay_change()

    async def _save_chat_model_name(self, value, provider=""):
        overlay = self._config_overlay()
        settings = self._build_settings()
        resolved = keep_provider_family(provider, settings.gateway_provider() or settings.provider)
        if resolved:
            overlay_put(overlay, "model.provider", resolved)
        overlay_put(overlay, "model.model", value)
        pin = pin_provider_for_cred(
            {
                "kind": "oauth" if resolved in {"nous", "openai-codex", "minimax-oauth", "xai-oauth"} else "key",
                "provider": resolved,
                "chat_provider": resolved,
            }
        ) or self._current_chat_pin_provider()
        if pin:
            pins = dict(overlay.get("task_models") or {})
            task_pins = dict(pins.get("chat") or {})
            task_pins[pin] = value
            pins["chat"] = task_pins
            overlay["task_models"] = pins
        save_overlay(self.storage_dir, overlay)
        await self._after_overlay_change()

    async def _provider_catalog(self, provider=""):
        settings = self._build_settings()
        current = settings.gateway_provider() or settings.provider or ""
        resolved = keep_provider_family(provider, current) or current
        keys = settings.keys or {}
        api_key = ""
        if resolved == "xai":
            api_key = keys.get("xai_api_key") or ""
        elif resolved == "openai":
            api_key = keys.get("openai_api_key") or ""
        rows = await asyncio.to_thread(load_provider_catalog, self.storage_dir, resolved, api_key)
        return resolved, rows

    def _catalog_text(self, provider, current, rows):
        lines = [
            "Provider: %s" % copy_value(provider),
            "Model: %s" % copy_value(current or "(unset)"),
            "Official GET /v1/models:",
        ]
        shown = rows[:40]
        for row in shown:
            mark = " · current" if row["id"] == current else ""
            if row["efforts"]:
                efforts = ", ".join(row["efforts"])
                if row["default_effort"]:
                    efforts = "%s (default %s)" % (efforts, row["default_effort"])
            else:
                efforts = "no reasoning_effort in API"
            lines.append("%s%s · %s" % (copy_span(row["id"]), mark, efforts))
        if len(rows) > len(shown):
            lines.append("… %s more" % (len(rows) - len(shown)))
        lines.append("Set: %s or %s" % (copy_span("/model <name>"), copy_span("/model <provider> <name>")))
        return "\n".join(lines)

    async def _list_provider_models(self, provider=""):
        resolved, rows = await self._provider_catalog(provider)
        settings = self._build_settings()
        current = settings.model if resolved == (settings.gateway_provider() or settings.provider) else ""
        return self._catalog_text(resolved, current, rows)

    async def _require_catalog_model(self, name, provider=""):
        resolved, rows = await self._provider_catalog(provider)
        row = find_model(rows, name)
        if row is None:
            raise ExternalError(
                "Model %s is not in the official list for %s.\n%s"
                % (copy_span(name), copy_value(resolved), self._catalog_text(resolved, "", rows[:12]))
            )
        return resolved, row

    def _task_model_reply(self, parsed):
        action = parsed.get("action") or ""
        task = parsed.get("task") or ""
        if action == "no_model":
            return "%s has a backend and no model." % task
        if action == "unknown_task":
            return "Unknown task.\n%s" % self._task_model_usage_text()
        if action == "unknown_provider":
            return "Unknown provider %s.\nProviders: %s" % (
                copy_span(parsed.get("provider") or ""),
                self._task_provider_options_text(),
            )
        if action in {"missing", "usage"}:
            return self._task_model_usage_text(task)
        if action == "show":
            return self._task_model_status_text(task)
        if action == "show_all":
            return self._task_model_status_text()
        return ""

    async def _handle_task_model_command(self, parsed, *, chat_id, acct_id, reply_to, platform="", chat_type=""):
        action = parsed.get("action") or ""
        if action == "set":
            await self._save_task_model(parsed["task"], parsed["provider"], parsed["model"])
            text = "%s %s model %s saved." % (parsed["task"], parsed["provider"], copy_span(parsed["model"]))
        elif action == "reset":
            await self._reset_task_model(parsed["task"], parsed["provider"])
            text = "%s %s model reset." % (parsed["task"], parsed["provider"])
        elif action in {"list_current", "list_provider"}:
            try:
                text = await self._list_provider_models(parsed.get("provider") or "")
            except (OSError, RuntimeError) as exc:
                text = "Models could not be listed: %s" % exc
        elif action in {"chat_name", "set_provider_model"}:
            model_name = parsed.get("chat_model") or parsed.get("model") or ""
            try:
                resolved, row = await self._require_catalog_model(model_name, parsed.get("provider") or "")
            except ExternalError as exc:
                text = str(exc)
            except (OSError, RuntimeError) as exc:
                text = "Models could not be listed: %s" % exc
            else:
                await self._save_chat_model_name(row["id"], resolved if action == "set_provider_model" else "")
                text = self._config_saved_reply("Model %s" % copy_span(row["id"]))
        else:
            text = self._task_model_reply(parsed)
        await self.send_outbound(
            text=text,
            chat_id=chat_id,
            acct_id=acct_id,
            reply_to=reply_to,
            platform=platform,
            chat_type=chat_type,
        )
        return True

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
        if cmd == "/key":
            parsed = parse_key_command(args)
            if parsed["error"] == "missing":
                text = self._key_usage_text()
            elif parsed["error"] == "oauth":
                text = "Nous uses %s. Send %s." % (copy_span("/login nous"), copy_span("/login nous"))
            elif parsed["error"] == "need_provider":
                text = self._key_need_provider_text()
            else:
                await self._save_hermes_api_key(parsed["key"], parsed["slot"])
                self._awaiting_secret_keys().discard((acct_id, chat_id))
                text = self._config_saved_reply("API key", secret=True)
            await self.send_outbound(
                text=text,
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            return True
        if cmd == "/model":
            return await self._handle_task_model_command(
                parse_model_command(args),
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
        return await PrototypeModelConfig._handle_model_config_command(
            self,
            cmd=cmd,
            args=args,
            chat_id=chat_id,
            acct_id=acct_id,
            reply_to=reply_to,
            model_settings=model_settings,
            platform=platform,
            chat_type=chat_type,
        )

    async def _consume_or_request_secret(self, ctx):
        text = ctx.text
        if text and not text.startswith("/"):
            settings = self._config_settings()
            requires = self._config_requires_key(settings)
            accepts = requires or self._config_accepts_key_message(settings)
            key = (ctx.acct_id, ctx.chat_id)
            pending = self._awaiting_secret_keys()
            from station.prototypes.model_config import looks_like_secret
            if (accepts or requires) and (key in pending or looks_like_secret(text)):
                parsed = parse_key_command(text.strip())
                if parsed["error"]:
                    pending.add(key)
                    await self.send_outbound(
                        text=self._key_need_provider_text(),
                        chat_id=ctx.chat_id,
                        acct_id=ctx.acct_id,
                        reply_to=ctx.reply_to,
                        platform=ctx.platform,
                        chat_type=ctx.chat_type,
                    )
                    return True
                await self._save_hermes_api_key(parsed["key"], parsed["slot"])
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
        return await PrototypeModelConfig._consume_or_request_secret(self, ctx)

    def _config_accepts_key_message(self, settings):
        if settings.uses_local_llm():
            return False
        return not self._has_cloud_api_key(settings)

    def _workspace_root(self):
        return os.path.expanduser(self._launch_settings().workspace_dir)

    async def _check_dependencies(self):
        settings = self._build_settings()
        require_hermes_runtime(settings)
        require_ffmpeg_for_voice(settings.voice_reply_mode)

    async def _start_gateway_locked(self):
        settings = self._build_settings()
        token = secrets.token_hex(32)
        self._send_token = token
        gateway, hermes_home = await boot_hermes_process(
            settings=settings,
            storage_dir=self.storage_dir,
            extra_env={
                "STATION_SEND_URL": station_send_url(self.app),
                "STATION_SEND_TOKEN": token,
                "STATION_MODEL_ID": self.model_id,
                "HERMES_CRON_TICKER": "1",
            },
            prepare_home=self._prepare_hermes_home,
        )
        self._settings = settings
        self._hermes_home = hermes_home
        if settings.uses_local_llm():
            logger.info(
                "Hermes local llm config written path=%s base_url=%s model=%s provider=%s",
                hermes_home / "config.yaml",
                settings.local_llm_base_url,
                settings.model,
                settings.gateway_provider(),
            )
        return gateway

    async def _prepare_hermes_home(self, *, hermes_home, settings):
        source = Path(__file__).resolve().parent / "station_plugin"
        dest = Path(hermes_home) / "plugins" / "station-chat"
        dest.mkdir(parents=True, exist_ok=True)
        for name in ("plugin.yaml", "__init__.py"):
            shutil.copyfile(source / name, dest / name)

    def _hermes_config_payload(self, settings):
        return hermes_config_payload(settings, storage_dir=self.storage_dir)

    def _write_hermes_config(self, *, hermes_home, settings):
        write_hermes_config(
            hermes_home=hermes_home,
            settings=settings,
            storage_dir=self.storage_dir,
            payload=self._hermes_config_payload(settings),
        )

    def _station_slash_commands(self):
        names = set(PrototypeCommands._station_slash_commands(self))
        names.update(TASK_COMMANDS)
        return names

    def _settings_extra_lines(self):
        lines = list(PrototypeCommands._settings_extra_lines(self))
        lines.append("Thinking effort: %s" % copy_value(self._hermes_effort_current() or "(provider default)"))
        return lines

    def _hermes_effort_current(self):
        settings = self._build_settings()
        if settings.reasoning_effort:
            return settings.reasoning_effort
        return ""

    def _effort_current(self):
        return self._hermes_effort_current()

    async def _effort_options(self):
        _provider, row = await self._require_catalog_model(self._build_settings().model or "")
        return row["efforts"]

    async def _effort_status(self, *, chat_id, acct_id):
        try:
            _provider, row = await self._require_catalog_model(self._build_settings().model or "")
        except ExternalError as exc:
            return str(exc)
        except (OSError, RuntimeError) as exc:
            return "Thinking effort could not be listed: %s" % exc
        current = self._hermes_effort_current() or row["default_effort"] or "(provider default)"
        return effort_status_text(current, row["efforts"])

    async def _after_overlay_change(self, previous=None):
        if previous is None:
            previous = self._settings
        self._settings = None
        nxt = self._build_settings()
        restart = False
        if previous is not None:
            if (previous.model or "") != (nxt.model or ""):
                restart = True
            if (previous.reasoning_effort or "") != (nxt.reasoning_effort or ""):
                restart = True
            if (previous.gateway_provider() or "") != (nxt.gateway_provider() or ""):
                restart = True
            if previous.uses_local_llm() != nxt.uses_local_llm():
                restart = True
            elif nxt.uses_local_llm():
                if previous.local_llm_base_url != nxt.local_llm_base_url:
                    restart = True
                if hermes_thinking_flag(previous) is not hermes_thinking_flag(nxt):
                    restart = True
        if restart and self._gateway is not None:
            await self._restart_gateway()
            return
        await self._sync_live_hermes_config()

    async def _sync_live_hermes_config(self, *, level="", chat_id="", acct_id=""):
        settings = self._build_settings()
        self._settings = settings
        gateway = self._gateway
        if gateway is not None:
            gateway.settings = settings
        home = self._hermes_home
        if home is not None:
            self._write_hermes_config(hermes_home=home, settings=settings)
        if gateway is None:
            return
        effort = (level or settings.reasoning_effort or "").strip()
        model = (settings.model or "").strip()
        seen = set()
        try:
            if acct_id and chat_id:
                state = await self._get_chat_state(acct_id=acct_id, chat_id=chat_id)
                live_id = (getattr(state, "session_id", None) or "").strip()
                if live_id:
                    seen.add(live_id)
                    await self._config_set_live(gateway, live_id, model=model, effort=effort)
        except Exception as exc:
            logger.error(
                "Hermes live config push failed model_id=%s error=%s",
                self.model_id,
                exc,
            )
        pairs = []
        if acct_id and chat_id:
            pairs.append((acct_id, chat_id))
        pairs.extend(self._extra_restart_chats(all_chats=True))
        for other_acct, other_chat in pairs:
            if not other_acct or not other_chat:
                continue
            runtime, stored = self._hermes_session_ids(other_acct, other_chat)
            session_id = (runtime or stored or "").strip()
            if not session_id or session_id in seen:
                continue
            resumed, stored_id = await gateway.session_resume(session_id)
            if not resumed or resumed in seen:
                continue
            seen.add(resumed)
            self._remember_hermes_session(other_acct, other_chat, resumed, stored_id or stored)
            await self._config_set_live(gateway, resumed, model=model, effort=effort)

    async def _config_set_live(self, gateway, session_id, *, model, effort):
        if model:
            await gateway.request(
                "config.set",
                {"key": "model", "value": model, "session_id": session_id},
            )
        if effort:
            await gateway.request(
                "config.set",
                {"key": "reasoning", "value": effort, "session_id": session_id},
            )

    def _cron_home(self):
        return hermes_home_path(self.storage_dir)

    def _cronjob(self, action, **kwargs):
        settings = getattr(self, "_settings", None) or self._build_settings()
        return cronjob_call(
            hermes_python=settings.hermes_python,
            hermes_root=settings.hermes_root,
            hermes_home=self._cron_home(),
            action=action,
            **kwargs,
        )

    async def _handle_cron_command(self, *, args, chat_id, acct_id, reply_to, platform="", chat_type=""):
        usage = "Usage: %s" % " or ".join(
            copy_span(item)
            for item in (
                "/cron",
                "/cron on",
                "/cron off",
                "/cron list",
                "/cron pause <id>",
                "/cron resume <id>",
                "/cron run <id>",
                "/cron remove <id>",
            )
        )
        raw = (args or "").strip()
        tokens = raw.split(None, 1)
        verb = tokens[0].lower() if tokens else ""
        job_id = tokens[1].strip() if len(tokens) > 1 else ""
        enabled = load_cron_enabled(self.storage_dir)
        if verb == "":
            status = "Cron ticker on." if enabled else "Cron ticker off."
            listing = format_cron_jobs(self._cronjob("list", include_disabled=True))
            text = "%s\n%s\n%s" % (status, listing, usage)
        elif verb == "on":
            save_cron_enabled(self.storage_dir, True, hermes_home=self._cron_home())
            text = "Cron ticker on. Jobs fire while Anya/Hermes is running. Reload if the ticker was never started."
        elif verb == "off":
            save_cron_enabled(self.storage_dir, False, hermes_home=self._cron_home())
            text = "Cron ticker off. Jobs are kept but will not fire."
        elif verb == "list":
            text = format_cron_jobs(self._cronjob("list", include_disabled=True))
        elif verb in {"pause", "resume", "run", "remove"}:
            if not job_id:
                text = usage
            else:
                result = self._cronjob(verb, job_id=job_id)
                if result.get("success"):
                    text = result.get("message") or ("%s %s" % (verb, job_id))
                else:
                    text = result.get("error") or ("%s failed" % verb)
        else:
            text = usage
        await self.send_outbound(
            text=text,
            chat_id=chat_id,
            acct_id=acct_id,
            reply_to=reply_to,
            platform=platform,
            chat_type=chat_type,
        )

    def _kind_help_commands(self):
        return [
            ("/cron", "Scheduled jobs. on/off, list, pause/resume/run/remove <id>"),
            ("/login", "Sign in"),
            ("/logout", "Sign out"),
            ("/usage", "Show device-login usage"),
            ("/image", "Generate an image"),
            ("/loop", "Repeat a prompt on an interval"),
            ("/goal", "Keep working until the goal is done"),
            ("/vision", "Set vision model"),
            ("/stt", "Set STT model"),
            ("/tts", "Set TTS model"),
            ("/image_gen", "Set image generation model"),
            ("/chat", "Set chat model for a provider"),
            ("/video_understand", "Set video understand model"),
            ("/video_gen", "Set video generation model"),
            ("/live_voice", "Set live voice model"),
        ]

    async def _handle_kind_command(self, *, cmd, args, chat_id, acct_id, reply_to, model_settings, platform="", chat_type=""):
        if cmd == "/cron":
            await self._handle_cron_command(
                args=args,
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            return True
        if cmd in TASK_COMMANDS:
            task = cmd[1:]
            return await self._handle_task_model_command(
                parse_task_model_command(task, args),
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
        if cmd == "/image":
            await self._handle_image_command(
                prompt=args,
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            return True
        if cmd in {"/loop", "/goal"}:
            await self._handle_automation_command(
                cmd=cmd,
                args=args,
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            return True
        if cmd == "/usage":
            await self._handle_usage_command(
                args=args,
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            return True
        if cmd == "/start":
            await self._ensure_provider_auth(
                acct_id=acct_id,
                chat_id=chat_id,
                text="",
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            return True
        if cmd not in {"/login", "/logout"}:
            return False
        await self._handle_auth_command(
            cmd=cmd,
            args=args,
            chat_id=chat_id,
            acct_id=acct_id,
            reply_to=reply_to,
            platform=platform,
            chat_type=chat_type,
        )
        return True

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
        if combined_text:
            history = load_messages(self.storage_dir, ctx.acct_id, ctx.chat_id)
            user_message = {
                "role": "user",
                "content": with_attachment_notes(combined_text, persisted_attachment_records(remaining or [])),
                "id": new_message_id(),
            }
            sender = history_sender(ctx.user_id, ctx.sender)
            if sender:
                user_message["sender"] = sender
            history.append(user_message)
            save_messages(self.storage_dir, ctx.acct_id, ctx.chat_id, history)

        if not combined_text and not remaining:
            if had_audio:
                await self.send_outbound(
                    text="Hermes could not transcribe the audio message. Check the STT provider or send a clearer recording.",
                    chat_id=ctx.chat_id,
                    acct_id=ctx.acct_id,
                    platform=ctx.platform,
                    chat_type=ctx.chat_type)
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
        await self._enqueue_message(
            raw_text=ctx.text,
            combined_text=combined_text,
            attachments=remaining,
            reply_with_voice=reply_with_voice,
            chat_id=ctx.chat_id,
            acct_id=ctx.acct_id,
            platform=ctx.platform,
            chat_type=ctx.chat_type,
            message_id=ctx.reply_to,
            user_id=ctx.user_id,
        )

    async def _run_media(self, command, payload):
        settings = self._settings or self._build_settings()
        hermes_home = self._hermes_home or hermes_home_path(self.storage_dir)
        from station.prototypes.hermes.gateway_client import hermes_child_env
        env = hermes_child_env(settings, hermes_home)
        script = str(Path(__file__).resolve().parent / "media_runtime.py")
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
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(json.dumps(payload).encode()),
                timeout=300,
            )
        except asyncio.TimeoutError:
            proc.kill()
            raise RuntimeError("media runtime timed out")
        if proc.returncode != 0 or not stdout.strip():
            detail = stderr.decode("utf-8", "replace").strip() or stdout.decode("utf-8", "replace").strip()
            raise RuntimeError(detail or "media runtime exited %s" % proc.returncode)
        result = json.loads(stdout.decode("utf-8", "replace").strip().splitlines()[-1])
        if type(result) is not dict:
            raise RuntimeError("media runtime returned %s" % type(result).__name__)
        return result

    async def _handle_image_command(self, *, prompt, chat_id, acct_id, reply_to=None, platform="", chat_type=""):
        prompt = (prompt or "").strip()
        if not prompt:
            await self.send_outbound(
                text="Usage: /image <prompt>",
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            return
        if not await self._ensure_provider_auth(
            acct_id=acct_id,
            chat_id=chat_id,
            text="/image %s" % prompt,
            reply_to=reply_to,
            platform=platform,
            chat_type=chat_type,
        ):
            return
        await self._ensure_gateway()
        settings = self._launch_settings()
        try:
            result = await self._run_media(
                "generate_image",
                {"prompt": prompt, "providers": image_attempts(self.storage_dir, keys=settings.keys or {})},
            )
        except Exception as exc:
            logger.error("Hermes image command failed model_id=%s error=%s", self.model_id, exc, exc_info=exc)
            await self.send_outbound(
                text="Image generation failed: %s" % exc,
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            return
        image = (result.get("image") or "").strip() if type(result.get("image")) is str else ""
        if not result.get("success") or not image:
            await self.send_outbound(
                text="Image generation failed: %s" % (result.get("error") or "no image returned"),
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            return
        attachment = self._attachment_from_path(image)
        if attachment is None:
            await self.send_outbound(
                text="Image generation finished, but the file could not be sent.",
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            return
        await self.send_outbound(
            attachments=[attachment],
            chat_id=chat_id,
            acct_id=acct_id,
            reply_to=reply_to,
            platform=platform,
            chat_type=chat_type,
        )
