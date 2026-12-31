from station.timeouts import BoundedLock

from station import logger
from station.prototypes.cli_tools import PrototypeCli
from station.prototypes.inbound import PrototypeInbound
from station.prototypes.prototype import Prototype

class PrototypeGateway:
    def _init_gateway_lifecycle(self):
        self._gateway = None
        self._settings = None
        self._gateway_lock = BoundedLock(where="gateway")
        self._gateway_pid = None

    async def start(self):
        await PrototypeInbound.start(self)

    async def _start_body(self):
        await self._ensure_gateway()
        await PrototypeInbound._start_body(self)

    async def stop(self):
        await self._quiesce()
        await self._teardown_gateway()
        await PrototypeCli.stop(self)

    async def reload(self, model_settings=None):
        await Prototype.reload(self, model_settings=model_settings)
        await self._quiesce()
        await self._teardown_gateway()
        await self._ensure_gateway()
        await self._restore_availability()

    async def _restart_gateway(self):
        self._settings = None
        await self._ensure_dependencies()
        await self._teardown_gateway()
        await self._ensure_gateway()

    async def _restart_runtime(self):
        await self._restart_gateway()

    async def _teardown_gateway(self):
        await self._before_teardown_gateway()
        async with self._gateway_lock:
            gateway = self._gateway
            self._gateway = None
            self._settings = None
            self._clear_gateway_state()
        await self._cancel_chat_workers()
        if gateway is not None:
            self._unregister_gateway_process(gateway)
            await gateway.close()
        logger.info("%s gateway stopped model_id=%s", self._gateway_label(), self.model_id)

    def _gateway_process_alive(self, gateway):
        proc = getattr(gateway, "proc", None)
        if proc is None or proc.returncode is not None:
            return False
        stdout = getattr(gateway, "_stdout_task", None)
        if stdout is not None and stdout.done():
            logger.error("%s gateway stdout reader stopped model_id=%s", self._gateway_label(), self.model_id)
            return False
        return True

    def _model_process_down(self):
        gateway = getattr(self, "_gateway", None)
        if gateway is None:
            return True
        return not self._gateway_process_alive(gateway)

    async def _retire_gateway(self, gateway):
        if gateway is None:
            return
        async with self._gateway_lock:
            if self._gateway is gateway:
                self._gateway = None
                self._settings = None
                self._clear_gateway_state()
                self._unregister_gateway_process(gateway)
        await gateway.close()

    async def _ensure_gateway(self):
        async with self._gateway_lock:
            current = self._gateway
            if current is not None and self._gateway_process_alive(current):
                return current
            if current is not None:
                self._gateway = None
                self._settings = None
                self._clear_gateway_state()
                self._unregister_gateway_process(current)
                await current.close()
            gateway = await self._start_gateway_locked()
            self._gateway = gateway
            self._register_gateway_process(gateway)
        await self._after_gateway_started(gateway)
        return gateway

    def _gateway_registry(self):
        return self.app.get("gateway_processes")

    def _register_gateway_process(self, gateway):
        registry = self._gateway_registry()
        proc = gateway.proc
        if registry is None or proc is None:
            return
        registry.register(model_id=self.model_id, kind=self._gateway_label(), proc=proc)
        self._gateway_pid = proc.pid

    def _unregister_gateway_process(self, gateway):
        registry = self._gateway_registry()
        if registry is None:
            return
        proc = gateway.proc
        if proc is not None:
            registry.unregister(proc)
        elif self._gateway_pid is not None:
            registry.unregister_pid(self._gateway_pid)
        self._gateway_pid = None

    async def _before_teardown_gateway(self):
        return

    def _clear_gateway_state(self):
        return

    async def _after_gateway_started(self, gateway):
        return

    def _gateway_label(self):
        raise NotImplementedError

    async def _start_gateway_locked(self):
        raise NotImplementedError
