import asyncio
import os
import signal
import subprocess
from dataclasses import dataclass

from station import logger
from station.gateway_processes import install_parent_death_signal
from station.timeouts import process_stop_timeout_s, DeadlineExceeded, wait

@dataclass(slots=True)
class SessionEvent:
    type: str
    session_id: str
    payload: dict

class SessionEventBus:
    def __init__(self):
        self._queues = {}

    def queue(self, session_id):
        queue = self._queues.get(session_id)
        if queue is None:
            queue = asyncio.Queue()
            self._queues[session_id] = queue
        return queue

    async def put(self, event):
        if event.session_id:
            await self.queue(event.session_id).put(event)

    def drop_queued(self, session_id):
        queue = self._queues.get(session_id)
        if queue is None:
            return
        while True:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                return

    def clear(self):
        self._queues.clear()

def descendant_pids(pid):
    try:
        listing = subprocess.check_output(["ps", "-ax", "-o", "pid=,ppid="], text=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        logger.info("process tree lookup failed pid=%s error=%s", pid, exc)
        return []
    children = {}
    for line in listing.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        child = int(parts[0])
        parent = int(parts[1])
        children.setdefault(parent, []).append(child)
    found = []
    pending = list(children.get(pid, []))
    while pending:
        current = pending.pop()
        found.append(current)
        pending.extend(children.get(current, []))
    return found


def signal_descendants(pid, sig):
    for child in reversed(descendant_pids(pid)):
        try:
            os.kill(child, sig)
        except ProcessLookupError:
            continue
        except OSError as exc:
            logger.info("descendant signal failed pid=%s error=%s", child, exc)


async def close_subprocess(proc, tasks, *, terminate_timeout_s=5.0):
    if proc is not None and proc.returncode is None:
        signal_descendants(proc.pid, signal.SIGTERM)
        proc.terminate()
        try:
            await wait(proc.wait(), terminate_timeout_s, "process terminate")
        except DeadlineExceeded:
            logger.error("process did not exit after terminate pid=%s; killing", proc.pid)
            signal_descendants(proc.pid, signal.SIGKILL)
            proc.kill()
            await wait(proc.wait(), terminate_timeout_s, "process kill")
        except ProcessLookupError as exc:
            logger.info("process already exited during terminate pid=%s error=%s", proc.pid, exc)
    for task in tasks:
        if task is None:
            continue
        finished = task.done()
        task.cancel()
        try:
            await wait(task, process_stop_timeout_s(), "cancelled task")
        except asyncio.CancelledError:
            logger.info("cancelled task finished name=%s", task.get_name())
        except DeadlineExceeded:
            if finished:
                logger.error("reader task already stopped name=%s", task.get_name())
                continue
            logger.error("cancelled task did not finish name=%s", task.get_name())
            raise
        except Exception:
            if finished:
                logger.exception("reader task already stopped name=%s", task.get_name())
                continue
            raise

def gateway_subprocess_kwargs():
    return {"preexec_fn": install_parent_death_signal}
