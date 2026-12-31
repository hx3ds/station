import asyncio
import json
from dataclasses import dataclass
from pathlib import Path

from station import logger
from station.errors import ExternalError
from station.prototypes.boundary import ext_dict, ext_str
from station.prototypes.device_auth import PrototypeDeviceAuth, copy_commands, copy_span, format_device_login_start, local_llm_auth_reply
from station.prototypes.gateway_lifecycle import PrototypeGateway
from station.prototypes.hermes.gateway_client import hermes_child_env

from station.prototypes.model_config import SECRET_DELETE_HINT
from .config import DEVICE_CODE_PROVIDERS, XAI_PROVIDERS, hermes_home_path
from .credentials import collect_credentials, drop_save, oauth_cred_id, record_save

CLOUD_API_ENV_KEYS = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENROUTER_API_KEY",
    "GROQ_API_KEY",
    "XAI_API_KEY",
    "MISTRAL_API_KEY",
    "GOOGLE_API_KEY",
    "GEMINI_API_KEY",
    "MINIMAX_API_KEY",
)


@dataclass(frozen=True, slots=True)
class DeviceCodeLoginOption:
    id: str
    label: str
    provider: str
    aliases: tuple


DEVICE_CODE_LOGINS = (
    DeviceCodeLoginOption(id="nous", label="Nous Portal", provider="nous", aliases=("nous",)),
    DeviceCodeLoginOption(
        id="openai-codex",
        label="ChatGPT / Codex",
        provider="openai-codex",
        aliases=("openai-codex", "codex", "chatgpt", "openai"),
    ),
    DeviceCodeLoginOption(
        id="minimax",
        label="MiniMax",
        provider="minimax-oauth",
        aliases=("minimax", "minimax-oauth"),
    ),
    DeviceCodeLoginOption(
        id="xai",
        label="xAI / Grok",
        provider="xai-oauth",
        aliases=("xai", "xai-oauth", "grok", "grok-oauth"),
    ),
)


def _login_index_map():
    mapping = {}
    for index, option in enumerate(DEVICE_CODE_LOGINS, start=1):
        mapping[str(index)] = option
        mapping[option.id] = option
        mapping[option.provider] = option
        mapping[option.label.lower()] = option
        for alias in option.aliases:
            mapping[alias.lower()] = option
    return mapping


LOGIN_CHOICE_MAP = _login_index_map()


def _short_login_failure(detail):
    text = (detail or "").strip()
    if not text:
        return "Hermes login failed"
    if "Timed out waiting for device authorization" in text or "device_code_timeout" in text:
        return "The sign-in code expired before it was approved. Finish signing in in the browser, including any CAPTCHA."
    chosen = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith((
            "Traceback ",
            "File ",
            "During handling",
            "Starting Hermes",
            "Portal:",
            "To continue",
            "Waiting for approval",
            "1. Open:",
            "2. If prompted",
            "The above exception",
        )):
            continue
        if line[:1] in "~^":
            continue
        if any(token in line for token in ("Error:", "Exception:", "Expired:")):
            chosen = line.split(":", 1)[-1].strip()
            continue
        if chosen:
            break
        chosen = line
    if not chosen:
        return "Hermes login failed"
    if len(chosen) > 240:
        chosen = chosen[:240].rstrip()
    return chosen


class HermesAuthFlow(PrototypeDeviceAuth):
    def _init_auth_flow(self):
        self._init_device_auth()
        self._provider_ready = None

    def _hermes_home_path(self):
        if self._hermes_home is not None:
            return Path(self._hermes_home)
        return hermes_home_path(self.storage_dir)

    def _has_cloud_api_key(self, settings):
        for key in CLOUD_API_ENV_KEYS:
            if (settings.extra_env.get(key) or "").strip():
                return True
        return False

    async def _provider_is_ready(self):
        settings = self._launch_settings()
        if settings.uses_local_llm() or self._has_cloud_api_key(settings):
            return True
        if collect_credentials(self.storage_dir, keys=getattr(settings, "keys", None) or {}):
            return True
        provider = (settings.provider or "").strip().lower()
        if provider and provider not in DEVICE_CODE_PROVIDERS and provider not in XAI_PROVIDERS:
            return False
        if self._provider_ready is not None:
            return self._provider_ready
        try:
            result = await self._run_provider_auth("status", settings.gateway_provider())
        except RuntimeError as e:
            logger.error("Hermes auth status failed model_id=%s error=%s", self.model_id, e)
            return False
        self._provider_ready = bool(result.get("logged_in"))
        return self._provider_ready

    def _is_missing_provider_error(self, message):
        text = (message or "").lower()
        return "no llm provider configured" in text

    def _default_login_option(self, settings):
        if settings.uses_xai():
            return LOGIN_CHOICE_MAP["xai"]
        provider = (settings.provider or "").strip().lower()
        if not provider:
            return None
        return LOGIN_CHOICE_MAP.get(provider)

    def _login_picker_keyboard(self):
        return [
            [{"text": option.label, "id": "/login %s" % option.id}]
            for option in DEVICE_CODE_LOGINS
        ]

    def _login_picker_text(self):
        lines = [
            "Choose a sign-in:",
        ]
        for index, option in enumerate(DEVICE_CODE_LOGINS, start=1):
            lines.append("%d. %s — %s" % (index, option.label, copy_span("/login %s" % option.id)))
        lines.extend(
            [
                "",
                "Choose a provider to sign in, or send %s <api_key>." % copy_span("/key"),
                "If the key does not show its provider, send %s <provider> <api_key>." % copy_span("/key"),
                "Commands: %s" % copy_commands("/login · /logout · /key · /model · /provider"),
                SECRET_DELETE_HINT,
            ]
        )
        return "\n".join(lines)

    def _resolve_device_login_choice(self, text):
        raw = (text or "").strip()
        if not raw:
            return None
        if raw.startswith("/"):
            cmd, args = self._slash_command(raw)
            if cmd == "/login":
                raw = args.strip()
            else:
                return None
        if not raw:
            return None
        return LOGIN_CHOICE_MAP.get(raw.lower())

    async def _before_teardown_gateway(self):
        await self._cancel_device_auth()
        await PrototypeGateway._before_teardown_gateway(self)

    async def _reload_gateway_after_login(self):
        await self._restart_gateway()

    async def _send_login_picker(self, *, chat_id, acct_id, reply_to=None, platform="", chat_type=""):
        await self.send_outbound(
            text=self._login_picker_text(),
            chat_id=chat_id,
            acct_id=acct_id,
            reply_to=reply_to,
            platform=platform,
            chat_type=chat_type,
            keyboard=self._login_picker_keyboard())

    def _usage_targets(self, args):
        raw = (args or "").strip().lower()
        if not raw:
            return list(DEVICE_CODE_LOGINS)
        option = LOGIN_CHOICE_MAP.get(raw)
        if option is None:
            return None
        return [option]

    async def _handle_usage_command(self, *, args="", chat_id, acct_id, reply_to=None, platform="", chat_type=""):
        targets = self._usage_targets(args)
        if targets is None:
            await self.send_outbound(
                text="Send %s for every signed-in device login, or %s, %s, %s, %s." % (
                    copy_span("/usage"),
                    copy_span("/usage nous"),
                    copy_span("/usage openai-codex"),
                    copy_span("/usage minimax"),
                    copy_span("/usage xai"),
                ),
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type)
            return
        sections = []
        signed_in = False
        for option in targets:
            try:
                result = await self._run_provider_auth("usage", option.provider)
            except Exception:
                logger.exception("Hermes usage failed provider=%s", option.provider)
                sections.append("%s\nCould not read usage." % option.label)
                continue
            if result.get("logged_in") is not True:
                if len(targets) == 1:
                    sections.append("%s\nNot signed in." % option.label)
                continue
            signed_in = True
            lines = result.get("lines")
            if type(lines) is not list:
                lines = []
            lines = [line.strip() for line in lines if type(line) is str and line.strip()]
            error = result.get("error")
            if not lines and type(error) is str and error.strip():
                lines = ["Could not read usage (%s)." % error.strip()]
            if not lines:
                lines = ["No usage reported."]
            sections.append("%s\n%s" % (option.label, "\n".join(lines)))
        if not sections and not signed_in:
            text = "No device login is signed in. Send %s to choose one." % copy_span("/login")
        else:
            text = "\n\n".join(sections)
        await self.send_outbound(
            text=text,
            chat_id=chat_id,
            acct_id=acct_id,
            reply_to=reply_to,
            platform=platform,
            chat_type=chat_type)

    async def _handle_auth_command(self, *, cmd, args="", chat_id, acct_id, reply_to=None, platform="", chat_type=""):
        settings = self._launch_settings()
        if settings.uses_local_llm():
            await self.send_outbound(
                text=local_llm_auth_reply(
                    "Hermes",
                    logout=cmd == "/logout",
                    base_url=settings.local_llm_base_url,
                    provider=settings.gateway_provider(),
                    model=settings.model or settings.provider,
                ),
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type)
            return
        if cmd == "/logout":
            await self._logout(
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            return
        choice = self._resolve_device_login_choice(args)
        if choice is None:
            await self._send_login_picker(
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            return
        await self._start_provider_login(
            choice,
            acct_id=acct_id,
            chat_id=chat_id,
            reply_to=reply_to,
            platform=platform,
            chat_type=chat_type,
        )

    def _strip_saved_provider(self):
        path = self._hermes_home_path() / "config.yaml"
        if not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            raise ExternalError("hermes config is not valid JSON")
        data = ext_dict("hermes config", data)
        model = data.get("model")
        if model is not None:
            model = ext_dict("hermes config model", model)
            model.pop("provider", None)
            model.pop("default", None)
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    async def _logout(self, *, chat_id, acct_id, reply_to=None, platform="", chat_type=""):
        await self._cancel_device_auth(acct_id=acct_id)
        current = self._launch_settings().gateway_provider()
        oauth_for_chat = {
            "xai": "xai-oauth",
            "openai": "openai-codex",
            "minimax": "minimax-oauth",
        }.get(current, current)
        if oauth_for_chat in DEVICE_CODE_PROVIDERS:
            await self._run_provider_auth("clear", oauth_for_chat)
            drop_save(self.storage_dir, oauth_cred_id(oauth_for_chat))
        else:
            await self._run_provider_auth("clear", current)
            drop_save(self.storage_dir, oauth_cred_id(current))
        self._strip_saved_provider()
        self._settings = None
        remaining = collect_credentials(self.storage_dir, keys=getattr(self._launch_settings(), "keys", None) or {})
        self._provider_ready = bool(remaining)
        logger.info("Hermes device login removed acct_id=%s", acct_id)
        if remaining:
            try:
                await self._reload_gateway_after_login()
            except Exception:
                logger.exception("Hermes gateway restart after logout failed acct_id=%s", acct_id)
            nxt = remaining[0]
            await self.send_outbound(
                text="Signed out of the current Hermes login. Using %s next." % (nxt.get("chat_provider") or nxt.get("provider")),
                chat_id=chat_id,
                acct_id=acct_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            return
        await self.send_outbound(
            text="Signed out of Hermes device login. Send %s to choose a provider." % copy_span("/login"),
            chat_id=chat_id,
            acct_id=acct_id,
            reply_to=reply_to,
            platform=platform,
            chat_type=chat_type)

    async def _ensure_provider_auth(self, *, acct_id, chat_id, text="", reply_to=None, platform="", chat_type=""):
        if await self._provider_is_ready():
            return True
        settings = self._launch_settings()
        choice = self._default_login_option(settings)
        if choice is None:
            choice = self._resolve_device_login_choice(text)
        if choice is not None:
            await self._start_provider_login(
                choice,
                acct_id=acct_id,
                chat_id=chat_id,
                reply_to=reply_to,
                platform=platform,
                chat_type=chat_type,
            )
            return False
        await self._send_login_picker(
            chat_id=chat_id,
            acct_id=acct_id,
            reply_to=reply_to,
            platform=platform,
            chat_type=chat_type,
        )
        return False

    async def _start_provider_login(self, option, *, acct_id, chat_id="", reply_to=None, platform="", chat_type=""):
        reply = await self._start_device_login(
            option,
            acct_id=acct_id,
            chat_id=chat_id,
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
            chat_type=chat_type)

    def _provider_auth_script(self):
        return Path(__file__).resolve().parent / "provider_auth.py"

    async def _run_provider_auth(self, command, provider):
        settings = self._launch_settings()
        if not settings.hermes_root.exists():
            raise RuntimeError("Hermes root not found: %s" % settings.hermes_root)
        proc = await asyncio.create_subprocess_exec(
            settings.hermes_python,
            str(self._provider_auth_script()),
            command,
            provider,
            cwd=str(settings.hermes_root),
            env=hermes_child_env(settings, self._hermes_home_path()),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        if proc.returncode != 0:
            detail = stderr.decode("utf-8", "replace").strip() or stdout.decode("utf-8", "replace").strip()
            raise RuntimeError(detail or "Hermes %s failed" % command)
        line = stdout.decode("utf-8", "replace").strip().splitlines()
        if not line:
            return {}
        result = json.loads(line[-1])
        return ext_dict("Hermes %s result" % command, result)

    async def _start_provider_login_process(self, provider):
        settings = self._launch_settings()
        if not settings.hermes_root.exists():
            raise RuntimeError("Hermes root not found: %s" % settings.hermes_root)
        proc = await asyncio.create_subprocess_exec(
            settings.hermes_python,
            str(self._provider_auth_script()),
            "login",
            provider,
            cwd=str(settings.hermes_root),
            env=hermes_child_env(settings, self._hermes_home_path()),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            line = await asyncio.wait_for(proc.stdout.readline(), timeout=60)
        except BaseException:
            if proc.returncode is None:
                proc.kill()
            raise
        if not line:
            stderr = await proc.stderr.read()
            if proc.returncode is None:
                proc.kill()
            detail = stderr.decode("utf-8", "replace").strip()
            raise RuntimeError(_short_login_failure(detail) if detail else "Hermes login did not start")
        pending = json.loads(line.decode("utf-8", "replace"))
        pending = ext_dict("Hermes login", pending)
        pending["_proc"] = proc
        return pending

    async def _finish_provider_login_process(self, pending):
        proc = pending.get("_proc")
        if proc is None:
            raise RuntimeError("Hermes login process is missing")
        try:
            stdout, stderr = await proc.communicate()
        finally:
            if proc.returncode is None:
                proc.kill()
        if proc.returncode != 0:
            detail = stderr.decode("utf-8", "replace").strip() or stdout.decode("utf-8", "replace").strip()
            raise RuntimeError(_short_login_failure(detail))
        lines = stdout.decode("utf-8", "replace").strip().splitlines()
        if not lines:
            return {}
        return ext_dict("Hermes login result", json.loads(lines[-1]))

    async def _start_device_login(self, option, *, acct_id, chat_id="", reply_to=None, platform="", chat_type=""):
        name = "Hermes %s" % option.label

        async def begin():
            return await self._start_provider_login_process(option.provider)

        async def poll(pending):
            return await self._finish_provider_login_process(pending)

        async def on_success(result):
            model = ext_str("model", result.get("model")).strip()
            settings = self._launch_settings()
            settings.provider = option.provider
            if model and not (settings.model or "").strip():
                settings.model = model
            record_save(self.storage_dir, oauth_cred_id(option.provider))
            self._write_hermes_config(hermes_home=self._hermes_home_path(), settings=settings)
            self._settings = None
            self._provider_ready = True
            try:
                await self._reload_gateway_after_login()
            except Exception:
                logger.exception(
                    "Hermes gateway restart after %s login failed acct_id=%s",
                    option.label,
                    acct_id,
                )
            if chat_id:
                shown = (settings.model or "").strip()
                text = "Signed in to %s. Send a message to start." % option.label
                if shown:
                    text = "Signed in to %s (%s). Send a message to start." % (option.label, shown)
                await self.send_outbound(
                    text=text,
                    chat_id=chat_id,
                    acct_id=acct_id,
                    reply_to=reply_to,
                    platform=platform,
                    chat_type=chat_type)

        def start_message(pending):
            return format_device_login_start(
                title="Sign in to %s (device login):" % option.label,
                verification_uri=ext_str("verification_uri", pending.get("verification_uri")),
                user_code=ext_str("user_code", pending.get("user_code")),
                verification_uri_complete=ext_str(
                    "verification_uri_complete",
                    pending.get("verification_uri_complete"),
                ),
            )

        return await self._run_device_auth(
            acct_id=acct_id,
            chat_id=chat_id,
            reply_to=reply_to,
            platform=platform,
            chat_type=chat_type,
            name=name,
            begin=begin,
            poll=poll,
            on_success=on_success,
            start_message=start_message,
        )
