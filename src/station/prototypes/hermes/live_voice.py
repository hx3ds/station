import asyncio
import json
from dataclasses import dataclass
from pathlib import Path

from station import logger
from station.prototypes.hermes.credentials import live_voice_attempts
from station.prototypes.hermes.gateway_client import hermes_child_env
from station.timeouts import BoundedLock

_LIVE_TOOLS = [
    {
        "type": "function",
        "name": "ask_hermes",
        "description": "Hand the user's question or request to Hermes, the full agent with tools.",
        "parameters": {
            "type": "object",
            "properties": {"request": {"type": "string"}},
            "required": ["request"],
        },
    },
    {
        "type": "function",
        "name": "steer_hermes",
        "description": "Change or extend the task Hermes is already working on.",
        "parameters": {
            "type": "object",
            "properties": {"message": {"type": "string"}},
            "required": ["message"],
        },
    },
    {
        "type": "function",
        "name": "cancel_hermes",
        "description": "Stop the task Hermes is working on.",
        "parameters": {"type": "object", "properties": {}},
    },
]


@dataclass(slots=True)
class LiveCallState:
    session: object
    chat_id: str
    acct_id: str
    platform: str = ""
    chat_type: str = ""
    engine: str = ""


class HermesLiveVoice:
    def _init_live_voice(self):
        self._live_by_call = {}
        self._live_by_chat = {}
        self._live_guard = BoundedLock(where="hermes live voice")
        self._live_reply_capture = None
        self._live_task = None

    def _live_enabled(self):
        settings = getattr(self, "_settings", None) or self._launch_settings()
        return bool(getattr(settings, "live_voice", False))

    def _live_call_key(self, *, call_id="", guild_id="", channel_id="", chat_id=""):
        if call_id:
            return call_id
        if chat_id:
            return "discord:%s" % chat_id
        if guild_id and channel_id:
            return "discord:%s:%s" % (guild_id, channel_id)
        return ""

    async def _run_live_runtime(self, payload, command="resolve"):
        settings = self._settings or self._launch_settings()
        hermes_home = self._hermes_home or Path(self.storage_dir) / "hermes_home"
        env = hermes_child_env(settings, hermes_home)
        script = str(Path(__file__).resolve().parent / "live_runtime.py")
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
        stdout, stderr = await proc.communicate(json.dumps(payload).encode())
        if proc.returncode != 0 or not stdout.strip():
            detail = stderr.decode("utf-8", "replace").strip() or "live runtime failed"
            raise RuntimeError(detail)
        result = json.loads(stdout.decode("utf-8", "replace").strip().splitlines()[-1])
        if type(result) is not dict:
            raise RuntimeError("live runtime returned a non-object")
        return result

    async def _resolve_live_attempts(self):
        settings = self._settings or self._launch_settings()
        attempts = live_voice_attempts(self.storage_dir, keys=getattr(settings, "keys", None) or {})
        resolved = []
        for attempt in attempts:
            try:
                result = await self._run_live_runtime(attempt)
            except Exception as exc:
                logger.info("Hermes live credential skipped engine=%s error=%s", attempt.get("engine"), exc)
                continue
            if not result.get("ok"):
                continue
            if attempt.get("engine") == "gpt-live" or result.get("transport") == "webrtc":
                resolved.append({**attempt, **result, "engine": "gpt-live", "transport": "webrtc"})
                continue
            if result.get("token"):
                resolved.append({**attempt, **result})
        return resolved

    async def _live_tool(self, name, arguments):
        args = arguments if type(arguments) is dict else {}
        if name == "cancel_hermes":
            task = self._live_task
            if task is not None and not task.done():
                task.cancel()
            return json.dumps({"ok": True, "cancelled": True})
        text = (args.get("request") or args.get("message") or "").strip()
        if not text:
            return json.dumps({"ok": False, "error": "request is required"})
        state = None
        async with self._live_guard:
            for item in self._live_by_call.values():
                state = item
                break
        if state is None:
            return json.dumps({"ok": False, "error": "no live call"})
        reply = await self._run_live_hermes_task(
            text=text,
            chat_id=state.chat_id,
            acct_id=state.acct_id,
            platform=state.platform,
            chat_type=state.chat_type,
        )
        return json.dumps({"ok": True, "result": reply})

    async def _run_live_hermes_task(self, *, text, chat_id, acct_id, platform="", chat_type=""):
        captured = []
        self._live_reply_capture = captured
        try:
            runner = getattr(self, "_run_hermes_chat_turn", None)
            if runner is not None:
                await runner(
                    chat_id=chat_id,
                    acct_id=acct_id,
                    text=text,
                    platform=platform,
                    chat_type=chat_type,
                )
            else:
                await self._enqueue_message(
                    raw_text=text,
                    combined_text=text,
                    attachments=[],
                    reply_with_voice=False,
                    chat_id=chat_id,
                    acct_id=acct_id,
                    platform=platform,
                    chat_type=chat_type,
                )
                for _ in range(600):
                    if captured:
                        break
                    await asyncio.sleep(0.5)
        except Exception as exc:
            logger.error("Hermes live task failed model_id=%s error=%s", self.model_id, exc, exc_info=exc)
            return "Hermes could not finish that request."
        finally:
            self._live_reply_capture = None
        return " ".join(part for part in captured if part).strip() or "Done."

    async def _start_live_call(self, *, call_key, chat_id, acct_id, push_audio_pcm, platform="", chat_type=""):
        if not self._live_enabled():
            return None
        if not call_key or not chat_id or not acct_id:
            return None
        attempts = await self._resolve_live_attempts()
        if not attempts:
            await self.send_outbound(
                text="Live voice needs a stored credential that can run grok-live or gpt-live.",
                chat_id=chat_id,
                acct_id=acct_id,
                platform=platform,
                chat_type=chat_type,
            )
            return None
        last_error = "Live voice failed to start."
        session = None
        engine = ""
        from station.prototypes.eva.realtime import GrokRealtimeSession
        from station.prototypes.hermes.gpt_live import GptLiveSession
        for attempt in attempts:
            candidate = None
            try:
                if attempt.get("engine") == "gpt-live" or attempt.get("transport") == "webrtc":
                    provider = attempt.get("provider") or ""

                    async def open_session(sdp, *, _attempt=attempt, _provider=provider):
                        return await self._run_live_runtime(
                            {
                                "provider": _provider,
                                "kind": _attempt.get("kind") or "",
                                "model": _attempt.get("model") or "",
                                "sdp": sdp,
                            },
                            "open",
                        )

                    async def release_session(release_id):
                        return await self._run_live_runtime({"release_id": release_id}, "release")

                    async def on_delegation(_delegation_id, request):
                        state = None
                        async with self._live_guard:
                            for item in self._live_by_call.values():
                                state = item
                                break
                        chat_id_now = state.chat_id if state is not None else chat_id
                        acct_id_now = state.acct_id if state is not None else acct_id
                        platform_now = state.platform if state is not None else platform
                        chat_type_now = state.chat_type if state is not None else chat_type
                        return await self._run_live_hermes_task(
                            text=request,
                            chat_id=chat_id_now,
                            acct_id=acct_id_now,
                            platform=platform_now,
                            chat_type=chat_type_now,
                        )

                    candidate = GptLiveSession(
                        open_session=open_session,
                        release_session=release_session,
                        push_audio_pcm_48k=push_audio_pcm,
                        on_delegation=on_delegation,
                    )
                else:
                    candidate = GrokRealtimeSession(
                        access_token=attempt["token"],
                        base_url=attempt.get("base_url") or "https://api.x.ai/v1",
                        model=attempt.get("model") or "grok-voice-latest",
                        voice=attempt.get("voice") or "ara",
                        instructions=(
                            "You are the live voice of Hermes. Hand real work to Hermes with ask_hermes. "
                            "Speak the Hermes result back to the user."
                        ),
                        sample_rate=24000,
                        push_audio_pcm_48k=push_audio_pcm,
                        on_tool=self._live_tool,
                        function_tools=_LIVE_TOOLS,
                    )
                    candidate._openai = bool(attempt.get("openai"))
                await candidate.start()
            except Exception as exc:
                last_error = str(exc)
                logger.info(
                    "Hermes live start failed engine=%s error=%s",
                    attempt.get("engine"),
                    last_error,
                )
                if candidate is not None:
                    try:
                        await candidate.close()
                    except Exception:
                        pass
                continue
            session = candidate
            engine = attempt.get("engine") or ""
            break
        if session is None:
            await self.send_outbound(
                text=last_error,
                chat_id=chat_id,
                acct_id=acct_id,
                platform=platform,
                chat_type=chat_type,
            )
            return None
        async with self._live_guard:
            old = self._live_by_call.pop(call_key, None)
            self._live_by_call[call_key] = LiveCallState(
                session=session,
                chat_id=chat_id,
                acct_id=acct_id,
                platform=platform or "",
                chat_type=chat_type or "",
                engine=engine,
            )
            self._live_by_chat[chat_id] = call_key
        if old is not None:
            await old.session.close()
        logger.info("Hermes live voice started engine=%s chat_id=%s", engine, chat_id)
        return None

    async def _append_live_audio(self, *, call_key, pcm_s16le_mono_48k):
        if not call_key or not pcm_s16le_mono_48k:
            return None
        async with self._live_guard:
            state = self._live_by_call.get(call_key)
        if state is None:
            return None
        await state.session.append_pcm_48k_mono(pcm_s16le_mono_48k)
        return None

    async def _end_live_call(self, *, call_key):
        if not call_key:
            return None
        async with self._live_guard:
            state = self._live_by_call.pop(call_key, None)
            if state is not None and self._live_by_chat.get(state.chat_id) == call_key:
                self._live_by_chat.pop(state.chat_id, None)
        if state is not None:
            await state.session.close()
        return None

    async def on_webrtc_call_ready(self, *, call_id, chat_id, acct_id, model_id, push_audio_pcm):
        return await self._start_live_call(
            call_key=call_id,
            chat_id=chat_id,
            acct_id=acct_id,
            push_audio_pcm=push_audio_pcm,
        )

    async def on_webrtc_audio_in(self, *, call_id, chat_id, acct_id, model_id, pcm_s16le_mono_48k):
        return await self._append_live_audio(call_key=call_id, pcm_s16le_mono_48k=pcm_s16le_mono_48k)

    async def on_webrtc_call_ended(self, *, call_id, chat_id, acct_id, model_id):
        return await self._end_live_call(call_key=call_id)

    async def on_discord_voice_ready(self, *, guild_id, channel_id, chat_id, acct_id, model_id, push_audio_pcm):
        return await self._start_live_call(
            call_key=self._live_call_key(guild_id=guild_id, channel_id=channel_id, chat_id=chat_id),
            chat_id=chat_id,
            acct_id=acct_id,
            push_audio_pcm=push_audio_pcm,
            platform="discord",
        )

    async def on_discord_voice_audio_in(self, *, guild_id, channel_id, chat_id, acct_id, model_id, pcm_s16le_mono_48k):
        return await self._append_live_audio(
            call_key=self._live_call_key(guild_id=guild_id, channel_id=channel_id, chat_id=chat_id),
            pcm_s16le_mono_48k=pcm_s16le_mono_48k,
        )

    async def on_discord_voice_ended(self, *, guild_id, channel_id, chat_id, acct_id, model_id):
        return await self._end_live_call(
            call_key=self._live_call_key(guild_id=guild_id, channel_id=channel_id, chat_id=chat_id),
        )
