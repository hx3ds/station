import asyncio

from station import logger
from station.prototypes.device_auth import PrototypeDeviceAuth, format_device_login_start

from .client import parse_device_login, run_grok_login

_LOGIN_COMMANDS = "/help · /login · /logout · /usage · /models · /effort · /settings · /key"


class GrokCliAuthFlow(PrototypeDeviceAuth):
    async def _start_login(self, *, acct_id, chat_id, reply_to=None, platform="", chat_type=""):
        settings = self._build_settings()

        async def begin():
            self._awaiting_secret_keys().discard((acct_id, chat_id))
            self._drop_api_key()
            pending = {
                "verification_uri": "",
                "user_code": "",
                "live": False,
                "task": None,
            }
            ready = asyncio.Event()

            async def on_text(text):
                url, code = parse_device_login(text)
                if not url and not code:
                    return
                changed = False
                if url and url != pending["verification_uri"]:
                    pending["verification_uri"] = url
                    changed = True
                if code and code != pending["user_code"]:
                    pending["user_code"] = code
                    changed = True
                if pending["verification_uri"] or pending["user_code"]:
                    ready.set()
                if not changed or not pending["live"]:
                    return
                await self.send_outbound(
                    text=format_device_login_start(
                        title="Sign in to Grok (device login):",
                        verification_uri=pending["verification_uri"],
                        user_code=pending["user_code"],
                        commands=_LOGIN_COMMANDS,
                    ),
                    chat_id=chat_id,
                    acct_id=acct_id,
                    reply_to=reply_to,
                    platform=platform,
                    chat_type=chat_type,
                )

            pending["task"] = asyncio.create_task(run_grok_login(settings, on_text))
            waiter = asyncio.create_task(ready.wait())
            try:
                done, _pending_wait = await asyncio.wait(
                    {pending["task"], waiter},
                    return_when=asyncio.FIRST_COMPLETED,
                )
            except asyncio.CancelledError:
                pending["task"].cancel()
                waiter.cancel()
                raise
            if waiter not in done:
                waiter.cancel()
            task = pending["task"]
            if task in done:
                if task.cancelled():
                    raise RuntimeError("grok login cancelled")
                error = task.exception()
                if error is not None:
                    raise error
                code, text = task.result()
                if not pending["verification_uri"] and not pending["user_code"] and code != 0:
                    raise RuntimeError(text.strip() or "grok login --device-auth exited %s" % code)
            return pending

        async def poll(pending):
            task = pending["task"]
            try:
                code, text = await task
            except asyncio.CancelledError:
                task.cancel()
                raise
            if code != 0:
                raise RuntimeError(text.strip() or "grok login --device-auth exited %s" % code)
            return code, text

        async def on_success(_result):
            try:
                await self._restart_gateway()
            except Exception as exc:
                logger.error(
                    "Grok bridge restart after login failed model_id=%s error=%s",
                    self.model_id,
                    exc,
                    exc_info=exc,
                )
                await self.send_outbound(
                    text="Grok login saved, but the bridge did not start: %s" % exc,
                    chat_id=chat_id,
                    acct_id=acct_id,
                    reply_to=reply_to,
                    platform=platform,
                    chat_type=chat_type,
                )
                return
            await self.send_outbound(
                text="Grok login saved.",
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )

        def start_message(pending):
            pending["live"] = True
            return format_device_login_start(
                title="Sign in to Grok (device login):",
                verification_uri=pending["verification_uri"],
                user_code=pending["user_code"],
                commands=_LOGIN_COMMANDS,
            )

        return await self._run_device_auth(
            acct_id=acct_id,
            chat_id=chat_id,
            reply_to=reply_to,
            platform=platform,
            chat_type=chat_type,
            name="Grok",
            begin=begin,
            poll=poll,
            on_success=on_success,
            start_message=start_message,
            errors=(Exception,),
        )
