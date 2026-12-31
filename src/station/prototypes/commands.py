import time

from station.prototypes.availability import (
    AVAILABILITY_MODES,
    load_availability_mode,
    save_availability_mode,
)
from station.prototypes.copyfmt import copy_span
from station.prototypes.transcript import load_transcript_enabled, save_transcript_enabled
from station.prototypes.typing_indicator import load_typing_enabled, save_typing_enabled

BASIC_COMMANDS = {"/help", "/start", "/restart", "/reset", "/stop", "/status", "/typing", "/transcript", "/availability"}


def _command_usage(command, *args):
    return "Usage: %s" % " or ".join(copy_span("%s %s" % (command, arg)) for arg in args)


class PrototypeCommands:
    def _kind_help_commands(self):
        return []

    def _settings_extra_lines(self):
        return []

    def _effort_supported(self):
        return False

    def _has_model_config(self):
        return hasattr(self, "_config_status_text")

    def _help_commands(self):
        items = [
            ("/help", "Show commands"),
            ("/start", "Start"),
            ("/restart", "Restart the model process. Use this when it is stuck"),
            ("/reset", "Clear this chat and start fresh. Add all to clear every chat"),
            ("/stop", "Force-stop the model for this chat"),
            ("/status", "Show whether the model is up, and what to do"),
            ("/typing", "Show typing while the model works"),
            ("/transcript", "Send thinking and tool activity during a turn"),
            ("/availability", "Set passive or active availability notices"),
        ]
        if self._has_model_config():
            items.extend(
                [
                    ("/settings", "Show model settings"),
                    ("/key", "Set API key"),
                    ("/model", "Set model"),
                    ("/provider", "Set provider"),
                    ("/config reset", "Clear saved overlay"),
                ]
            )
        if self._has_model_config() and self._effort_supported():
            items.append(("/effort", "Show or set thinking effort"))
        items.extend(self._kind_help_commands())
        return items

    def _station_slash_commands(self):
        names = set(BASIC_COMMANDS)
        if self._has_model_config():
            names.update({"/key", "/model", "/provider", "/config", "/settings"})
            if self._effort_supported():
                names.add("/effort")
        for cmd, _desc in self._kind_help_commands():
            token = (cmd or "").split(None, 1)[0].split("@", 1)[0].lower()
            if token:
                names.add(token)
        return names

    def _owns_station_command(self, cmd):
        return (cmd or "").lower() in self._station_slash_commands()

    def _help_text(self):
        seen = set()
        lines = ["Commands:"]
        for cmd, desc in self._help_commands():
            if cmd in seen:
                continue
            seen.add(cmd)
            lines.append("%s - %s" % (copy_span(cmd), desc))
        return "\n".join(lines)

    async def _send_help(self, *, chat_id, acct_id, reply_to="", platform="", chat_type=""):
        await self.send_outbound(
            text=self._help_text(),
            chat_id=chat_id,
            acct_id=acct_id,
            reply_to=reply_to,
            platform=platform,
            chat_type=chat_type)

    async def _stop_chat(self, *, chat_id, acct_id):
        return

    async def _restart_model(self, *, acct_id, chat_id):
        for other_acct, other_chat in self._restart_chat_entries(
            acct_id=acct_id,
            chat_id=chat_id,
            all_chats=True,
        ):
            await self._stop_chat(chat_id=other_chat, acct_id=other_acct)
        await self._recover_runtime()

    def _extra_restart_chats(self, *, all_chats):
        return []

    def _restart_chat_entries(self, *, acct_id, chat_id, all_chats):
        seen = set()
        entries = []

        def add(other_acct, other_chat):
            other_acct = other_acct or ""
            other_chat = other_chat or ""
            if not other_acct or not other_chat:
                return
            key = (other_acct, other_chat)
            if key in seen:
                return
            seen.add(key)
            entries.append(key)

        for other_acct, other_chat in self._extra_restart_chats(all_chats=all_chats):
            add(other_acct, other_chat)
        if all_chats:
            for chat in self._known_chats():
                add(chat.get("acct_id") or "", chat.get("chat_id") or "")
        add(acct_id, chat_id)
        return entries

    async def _handle_basic_command(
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
        if cmd not in BASIC_COMMANDS:
            return False
        if cmd == "/status":
            await self.send_outbound(
                text=self._model_status_text(),
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type)
            return True
        if cmd == "/start":
            await self.send_outbound(
                text="hi",
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type)
            return True
        if cmd == "/stop":
            await self._stop_chat(chat_id=chat_id, acct_id=acct_id)
            await self.send_outbound(
                text="Stopped.",
                chat_id=chat_id,
                acct_id=acct_id,
                platform=platform,
                chat_type=chat_type)
            return True
        if cmd == "/typing":
            await self._handle_typing_command(
                args=args,
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            return True
        if cmd == "/transcript":
            await self._handle_transcript_command(
                args=args,
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            return True
        if cmd == "/availability":
            await self._handle_availability_command(
                args=args,
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            return True
        if cmd == "/restart":
            try:
                await self._restart_model(acct_id=acct_id, chat_id=chat_id)
                text = "Model restarted."
            except Exception as exc:
                from station import logger
                detail = str(exc).strip() or exc.__class__.__name__
                logger.error("model restart failed model_id=%s error=%s", getattr(self, "model_id", ""), detail)
                text = "Model restart failed: %s" % detail
            await self.send_outbound(
                text=text,
                chat_id=chat_id,
                acct_id=acct_id,
                platform=platform,
                chat_type=chat_type)
            return True
        if cmd == "/reset":
            arg = (args or "").strip().lower()
            if arg and arg != "all":
                await self.send_outbound(
                    text="%s\nOmit all to clear this chat only." % _command_usage(cmd, "all"),
                    chat_id=chat_id,
                    acct_id=acct_id,
                    reply_to=reply_to,
                    platform=platform,
                    chat_type=chat_type)
                return True
            all_chats = arg == "all"
            for other_acct, other_chat in self._restart_chat_entries(
                acct_id=acct_id,
                chat_id=chat_id,
                all_chats=all_chats,
            ):
                await self._stop_chat(chat_id=other_chat, acct_id=other_acct)
                await self._restart_chat(chat_id=other_chat, acct_id=other_acct)
            text = "all chats reset completed" if all_chats else "reset completed"
            await self.send_outbound(
                text=text,
                chat_id=chat_id,
                acct_id=acct_id,
                platform=platform,
                chat_type=chat_type)
            return True
        await self._send_help(
            chat_id=chat_id,
            acct_id=acct_id,
            reply_to=reply_to,
            platform=platform,
            chat_type=chat_type)
        return True

    def _model_process_down(self):
        return False

    def _note_turn_started(self):
        self._turn_clock_held = False
        self._turn_started_at = time.time()

    def _note_turn_finished(self):
        if getattr(self, "_turn_started_at", None) is None:
            return
        self._turn_finished_at = time.time()
        self._turn_started_at = None

    def _end_turn_clock(self, started):
        held = getattr(self, "_turn_clock_held", False)
        self._turn_clock_held = False
        if started is False and not held:
            self._turn_started_at = None
            return
        self._note_turn_finished()

    def _model_is_busy(self):
        if getattr(self, "_turn_started_at", None) is not None:
            return True
        if getattr(self, "_chat_queues", None):
            return True
        for state in (getattr(self, "_chat_states", None) or {}).values():
            if getattr(state, "busy", False) or getattr(state, "pending_messages", None):
                return True
        intake = getattr(self, "intake", None)
        if intake is not None and intake.is_busy():
            return True
        if getattr(self, "_turn_active", False):
            return True
        if getattr(self, "_live_by_chat", None):
            return True
        return False

    def _last_finished_line(self):
        finished = getattr(self, "_turn_finished_at", None)
        if finished is None:
            return "last finished never"
        return "last finished %s" % time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(finished))

    def _running_line(self):
        started = getattr(self, "_turn_started_at", None)
        if started is None:
            return ""
        elapsed = max(0, int(time.time() - started))
        if elapsed < 60:
            return "running %ds" % elapsed
        return "running %dm %ds" % (elapsed // 60, elapsed % 60)

    def _model_status_text(self):
        last = self._last_finished_line()
        if self._availability_is_down() or self._model_process_down():
            return "offline\n%s\nThis prototype is unavailable. Send /restart to bring it back." % last
        if self._model_is_busy():
            lines = ["busy"]
            running = self._running_line()
            if running:
                lines.append(running)
            lines.append(last)
            lines.append("A turn is in progress. Wait, or send /stop if it is stuck.")
            return "\n".join(lines)
        return "idle\n%s" % last

    def _typing_status_text(self):
        usage = _command_usage("/typing", "on", "off")
        if load_typing_enabled(self.storage_dir):
            return "Typing indicator on.\n%s" % usage
        return "Typing indicator off.\n%s" % usage

    async def _handle_typing_command(self, *, args, chat_id, acct_id, reply_to, platform="", chat_type=""):
        arg = (args or "").strip().lower()
        if arg == "":
            text = self._typing_status_text()
        elif arg == "on":
            save_typing_enabled(self.storage_dir, True)
            text = "Typing indicator on. The model will show typing while it works."
        elif arg == "off":
            save_typing_enabled(self.storage_dir, False)
            text = "Typing indicator off."
        else:
            text = _command_usage("/typing", "on", "off")
        await self.send_outbound(
            text=text,
            chat_id=chat_id,
            acct_id=acct_id,
            reply_to=reply_to,
            platform=platform,
            chat_type=chat_type)

    def _availability_status_text(self):
        usage = _command_usage("/availability", "passive", "active")
        mode = load_availability_mode(self.storage_dir)
        if mode == "active":
            return "Availability notices: active.\n%s" % usage
        return "Availability notices: passive.\n%s" % usage

    async def _handle_availability_command(self, *, args, chat_id, acct_id, reply_to, platform="", chat_type=""):
        arg = (args or "").strip().lower()
        if arg == "":
            text = self._availability_status_text()
        elif arg in AVAILABILITY_MODES:
            mode = save_availability_mode(self.storage_dir, arg)
            if mode == "active":
                text = "Availability notices: active. Started chats get unavailable and restored notices."
            else:
                text = "Availability notices: passive. A chat hears unavailable only when it is waiting or sends a message while the prototype is down."
        else:
            text = _command_usage("/availability", "passive", "active")
        await self.send_outbound(
            text=text,
            chat_id=chat_id,
            acct_id=acct_id,
            reply_to=reply_to,
            platform=platform,
            chat_type=chat_type,
        )

    def _transcript_status_text(self):
        usage = _command_usage("/transcript", "on", "off")
        if load_transcript_enabled(self.storage_dir):
            return "Transcript on.\n%s" % usage
        return "Transcript off.\n%s" % usage

    async def _handle_transcript_command(self, *, args, chat_id, acct_id, reply_to, platform="", chat_type=""):
        arg = (args or "").strip().lower()
        if arg == "":
            text = self._transcript_status_text()
        elif arg == "on":
            save_transcript_enabled(self.storage_dir, True)
            text = "Transcript on. The model will send thinking, tool calls, and tool results before the final reply."
        elif arg == "off":
            save_transcript_enabled(self.storage_dir, False)
            text = "Transcript off."
        else:
            text = _command_usage("/transcript", "on", "off")
        await self.send_outbound(
            text=text,
            chat_id=chat_id,
            acct_id=acct_id,
            reply_to=reply_to,
            platform=platform,
            chat_type=chat_type)
