import asyncio
import time

from station import logger

def _supervise_interval_s(app):
    config = app.get("config")
    server = None if config is None else getattr(config, "server", None)
    value = 5.0 if server is None else float(getattr(server, "model_supervise_interval_seconds", 5.0) or 5.0)
    if value <= 0:
        return 5.0
    return value

def _restart_backoff_s(app):
    config = app.get("config")
    server = None if config is None else getattr(config, "server", None)
    value = 5.0 if server is None else float(getattr(server, "model_restart_backoff_seconds", 5.0) or 5.0)
    if value <= 0:
        return 5.0
    return value

def _restart_backoff_cap_s(app):
    config = app.get("config")
    server = None if config is None else getattr(config, "server", None)
    value = 60.0 if server is None else float(getattr(server, "model_restart_backoff_cap_seconds", 60.0) or 60.0)
    if value <= 0:
        return 60.0
    return value

def _runtime_state(app, model_id):
    runtime = app.setdefault("instance_runtime", {})
    state = runtime.get(model_id)
    if state is None:
        state = {"unexpected": 0}
        runtime[model_id] = state
    return state

def _needs_supervise(instance):
    if not getattr(instance, "_started", False):
        return False
    if hasattr(instance, "_availability_is_down") and instance._availability_is_down():
        return True
    workers = [task for task in (getattr(instance, "_inbound_workers", None) or []) if task is not None]
    if not workers or all(task.done() for task in workers):
        return True
    if hasattr(instance, "_model_process_down") and instance._model_process_down():
        return True
    return False

async def supervise_instances(app):
    instances = app.get("instances") or {}
    now = time.time()
    for model_id, instance in list(instances.items()):
        if not _needs_supervise(instance):
            state = (app.get("instance_runtime") or {}).get(model_id)
            if state is not None:
                state["supervise_failures"] = 0
                state["supervise_next_at"] = 0
            continue
        state = _runtime_state(app, model_id)
        next_at = float(state.get("supervise_next_at") or 0)
        if now < next_at:
            continue
        try:
            await instance._supervise_runtime()
            state["supervise_failures"] = 0
            state["supervise_next_at"] = 0
            logger.info("model supervisor recovered model_id=%s", model_id)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            failures = int(state.get("supervise_failures") or 0) + 1
            delay = min(_restart_backoff_s(app) * (2 ** max(failures - 1, 0)), _restart_backoff_cap_s(app))
            state["supervise_failures"] = failures
            state["supervise_next_at"] = time.time() + delay
            logger.error(
                "model supervisor recover failed model_id=%s failures=%s retry_s=%.1f error=%s",
                model_id,
                failures,
                delay,
                e,
            )

async def model_supervisor_loop(app, stop):
    while not stop.is_set():
        try:
            await supervise_instances(app)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("model supervisor loop failed error=%s", e, exc_info=e)
        try:
            await asyncio.wait_for(stop.wait(), timeout=_supervise_interval_s(app))
        except asyncio.TimeoutError:
            continue

async def start_model_supervisor(app):
    if app.get("_model_supervisor_task") is not None:
        return
    stop = asyncio.Event()
    task = asyncio.create_task(model_supervisor_loop(app, stop), name="model-supervisor")
    app["_model_supervisor_stop"] = stop
    app["_model_supervisor_task"] = task

async def stop_model_supervisor(app):
    stop = app.pop("_model_supervisor_stop", None)
    task = app.pop("_model_supervisor_task", None)
    if stop is not None:
        stop.set()
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
