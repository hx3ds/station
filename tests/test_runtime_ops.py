import asyncio
import tempfile
import time
import unittest
from types import SimpleNamespace

from station.api.instances import (
    clear_prototype_precheck,
    instance_health,
    models_health,
    precheck_prototype,
)
from station.api.supervisor import supervise_instances
from station.prototypes.echo import EchoPrototype


class FakeClient:
    token = "t"


class FakeTenant:
    def __init__(self, start_error=None):
        self.id = 1
        self.client_context = FakeClient()
        self.kind = "echo"
        self.config_file = None
        self.secret_file = None
        self.token = "t"
        self.config = {}
        self.reply_to = False
        self.is_local = True
        self.prototype_class = EchoPrototype
        self.start_error = start_error


class FakeRegistry:
    def __init__(self, tenant):
        self.tenant = tenant
        self.prototype_ids = [tenant.id]

    def get(self, prototype_id):
        if prototype_id == self.tenant.id:
            return self.tenant
        return None

    def hosts(self, prototype_id):
        return True


def make_app(tmp, *, cooldown=0.2):
    server = SimpleNamespace(
        inbound_workers=1,
        inbound_queue=16,
        inbound_batch=4,
        inbound_at_least_once=False,
        precheck_cooldown_seconds=cooldown,
        model_supervise_interval_seconds=0.05,
        model_restart_backoff_seconds=0.05,
        model_restart_backoff_cap_seconds=0.2,
    )
    tenant = FakeTenant()
    return {
        "config": SimpleNamespace(server=server),
        "fs_root": tmp,
        "tenants": FakeRegistry(tenant),
        "db": None,
        "instances": {},
        "instance_runtime": {},
        "prototype_start_failed": {},
        "prototype_start_ready": set(),
    }


def command_data(text):
    return {
        "text": text,
        "platform": "telegram",
        "chat_type": "private",
        "msg_id": "1",
        "attachments": [],
        "caption": "",
        "method": "",
        "params": {},
        "is_expired": False,
        "webrtc": None,
        "discord_voice": None,
    }


class RuntimeOpsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp(prefix="station-ops-")
        self.app = make_app(self.tmp)
        self.proto = EchoPrototype(self.app, 1, "model-ops", client_context=FakeClient())
        self.sent = []

        async def capture(**kwargs):
            self.sent.append(kwargs.get("text") or "")
            return True

        self.proto.send_outbound = capture

    async def asyncTearDown(self):
        if getattr(self.proto, "_started", False):
            await self.proto.stop()

    async def test_commands_run_before_start(self):
        self.assertFalse(self.proto._started)
        await self.proto.handle_command(command_data("/help"), "model-ops", {}, chat_id="c1", acct_id="a1")
        self.assertTrue(self.sent[-1].startswith("Commands:"))
        await self.proto.handle_command(command_data("/status"), "model-ops", {}, chat_id="c1", acct_id="a1")
        self.assertIn(self.sent[-1].split("\n", 1)[0], {"idle", "offline", "busy"})

    async def test_restart_starts_and_recovers(self):
        await self.proto.handle_command(command_data("/restart"), "model-ops", {}, chat_id="c1", acct_id="a1")
        self.assertTrue(self.proto._started)
        self.assertIn("restarted", self.sent[-1].lower())
        self.proto._availability_down = True
        self.proto._availability_restored = False
        for task in list(self.proto._inbound_workers):
            task.cancel()
        await asyncio.sleep(0)
        await self.proto.handle_command(command_data("/restart"), "model-ops", {}, chat_id="c1", acct_id="a1")
        self.assertTrue(self.proto._started)
        self.assertFalse(self.proto._availability_is_down())
        self.assertTrue(any(not task.done() for task in self.proto._inbound_workers))
        health = instance_health(self.proto)
        self.assertEqual(health["status"], "idle")

    async def test_precheck_retries_after_cooldown(self):
        starts = {"count": 0}

        async def flaky_start(self):
            starts["count"] += 1
            if starts["count"] == 1:
                raise RuntimeError("temporary start failure")
            self._started = True

        original = EchoPrototype.start
        EchoPrototype.start = flaky_start
        try:
            first = await precheck_prototype(self.app, 1)
            self.assertFalse(first)
            second = await precheck_prototype(self.app, 1)
            self.assertFalse(second)
            self.assertEqual(starts["count"], 1)
            await asyncio.sleep(0.25)
            third = await precheck_prototype(self.app, 1)
            self.assertTrue(third)
            self.assertEqual(starts["count"], 2)
        finally:
            EchoPrototype.start = original
            clear_prototype_precheck(self.app, 1)

    async def test_supervisor_recovers_dead_inbound_workers(self):
        await self.proto.start()
        self.app["instances"]["model-ops"] = self.proto
        for task in list(self.proto._inbound_workers):
            task.cancel()
        await asyncio.sleep(0)
        self.assertTrue(all(task.done() for task in self.proto._inbound_workers))
        await supervise_instances(self.app)
        self.assertTrue(any(not task.done() for task in self.proto._inbound_workers))
        self.assertEqual(models_health(self.app)[0]["status"], "idle")

    async def test_restart_clears_precheck_failure(self):
        self.app["prototype_start_failed"][1] = time.time()
        await self.proto.handle_command(command_data("/restart"), "model-ops", {}, chat_id="c1", acct_id="a1")
        self.assertNotIn(1, self.app["prototype_start_failed"])
        self.assertTrue(self.proto._started)


if __name__ == "__main__":
    unittest.main()
