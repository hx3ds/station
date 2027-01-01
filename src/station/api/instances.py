import asyncio
import time

from station import logger

MODEL_START_FAILED_REPLY = "The model had issues, please try later."
PROTOTYPE_FAILED_REPLY = "The prototype had issues. You can reach this prototype's support for support. It is shown in the prototype details."

class ModelStartError(Exception):
    pass

def _precheck_failed(app):
    failed = app.get("prototype_start_failed")
    if not isinstance(failed, dict):
        failed = {}
        app["prototype_start_failed"] = failed
    return failed

def precheck_cooldown_s(app):
    config = app.get("config")
    server = None if config is None else getattr(config, "server", None)
    value = 30.0 if server is None else float(getattr(server, "precheck_cooldown_seconds", 30.0) or 30.0)
    if value <= 0:
        return 30.0
    return value

def _precheck_in_cooldown(app, prototype_id):
    failed_at = _precheck_failed(app).get(prototype_id)
    if failed_at is None:
        return False
    return (time.time() - float(failed_at)) < precheck_cooldown_s(app)

def _mark_precheck_failed(app, prototype_id):
    _precheck_failed(app)[prototype_id] = time.time()

async def check_hosted_prototype_dependencies(app):
    registry = app.get("tenants")
    if registry is None:
        return
    for prototype_id in registry.prototype_ids:
        if _precheck_in_cooldown(app, prototype_id):
            continue
        tenant = registry.get(prototype_id)
        if tenant is None:
            continue
        instance = create_tenant_instance(
            app,
            tenant,
            prototype_id=prototype_id,
            model_id="deps-%s" % prototype_id,
            model_settings={},
        )
        try:
            await instance._ensure_dependencies()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            _mark_precheck_failed(app, prototype_id)
            logger.error(
                "prototype dependencies failed prototype_id=%s kind=%s error=%s",
                prototype_id,
                tenant.kind,
                e,
            )
            logger.error("prototype start skipped prototype_id=%s kind=%s", prototype_id, tenant.kind)

async def precheck_prototype(app, prototype_id):
    ready = app.setdefault("prototype_start_ready", set())
    if prototype_id in ready:
        return True
    if _precheck_in_cooldown(app, prototype_id):
        return False
    lock = app.setdefault("_prototype_precheck_lock", asyncio.Lock())
    async with lock:
        if prototype_id in ready:
            return True
        if _precheck_in_cooldown(app, prototype_id):
            return False
        _precheck_failed(app).pop(prototype_id, None)
        registry = app.get("tenants")
        tenant = None if registry is None else registry.get(prototype_id)
        if tenant is None:
            _mark_precheck_failed(app, prototype_id)
            logger.error("prototype start skipped prototype_id=%s", prototype_id)
            return False
        instance = create_tenant_instance(
            app,
            tenant,
            prototype_id=prototype_id,
            model_id="precheck-%s" % prototype_id,
            model_settings={},
        )
        try:
            await instance.start()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            _mark_precheck_failed(app, prototype_id)
            logger.error(
                "prototype start failed prototype_id=%s kind=%s error=%s",
                prototype_id,
                tenant.kind,
                e,
            )
            logger.error("prototype start skipped prototype_id=%s kind=%s", prototype_id, tenant.kind)
            try:
                await instance.stop()
            except Exception as stop_error:
                logger.error(
                    "unexpected where=prototype_precheck_stop prototype_id=%s error=%s",
                    prototype_id,
                    stop_error,
                    exc_info=stop_error,
                )
            return False
        ready.add(prototype_id)
        try:
            await instance.stop()
        except Exception as stop_error:
            logger.error(
                "unexpected where=prototype_precheck_stop prototype_id=%s error=%s",
                prototype_id,
                stop_error,
                exc_info=stop_error,
            )
        return True

def clear_prototype_precheck(app, prototype_id):
    ready = app.setdefault("prototype_start_ready", set())
    ready.discard(prototype_id)
    _precheck_failed(app).pop(prototype_id, None)

def instance_health(instance):
    started = bool(getattr(instance, "_started", False))
    process_down = bool(instance._model_process_down()) if hasattr(instance, "_model_process_down") else False
    availability_down = bool(instance._availability_is_down()) if hasattr(instance, "_availability_is_down") else False
    busy = bool(instance._model_is_busy()) if hasattr(instance, "_model_is_busy") else False
    if not started or process_down or availability_down:
        status = "offline"
    elif busy:
        status = "busy"
    else:
        status = "idle"
    return {
        "model_id": getattr(instance, "model_id", ""),
        "prototype_id": getattr(instance, "prototype_id", None),
        "started": started,
        "process_down": process_down,
        "availability_down": availability_down,
        "busy": busy,
        "status": status,
    }

def models_health(app):
    instances = app.get("instances") or {}
    rows = [instance_health(instance) for instance in instances.values()]
    rows.sort(key=lambda row: str(row.get("model_id") or ""))
    return rows

def instance_kind(app, instance):
    registry = app.get("tenants")
    if registry is None:
        return ""
    tenant = registry.get(instance.prototype_id)
    if tenant is None:
        return ""
    return tenant.kind

def create_tenant_instance(app, tenant, *, prototype_id, model_id, model_settings=None):
    cls = tenant.prototype_class
    instance = cls(
        app,
        prototype_id,
        model_id,
        model_settings=model_settings,
        config_file=tenant.config_file,
        secret_file=tenant.secret_file,
    )
    if tenant.client_context is not None:
        instance.client_context = tenant.client_context
    return instance

def mark_needs_manual(app, where):
    app["needs_manual"] = True
    logger.critical("needs_manual handle=administrator where=%s", where)

def note_instance_ok(app, model_id):
    state = app["instance_runtime"].get(model_id)
    if state is not None:
        state["unexpected"] = 0

def note_instance_unexpected(app, model_id):
    runtime = app["instance_runtime"]
    state = runtime.get(model_id)
    if state is None:
        state = {"unexpected": 0}
        runtime[model_id] = state
    state["unexpected"] = state["unexpected"] + 1
    return state["unexpected"]

def should_isolate(count, app):
    return count >= app["config"].server.isolate_after

async def isolate_instance(app, model_id, instance=None):
    instances = app["instances"]
    instance_lock = app["instance_lock"]
    db = app["db"]
    async with instance_lock:
        current = instances.pop(model_id, None)
        app["instance_runtime"].pop(model_id, None)
    target = current or instance
    if target is None:
        return True
    try:
        await target.stop()
    except Exception as e:
        logger.error("unexpected where=instance isolate stop model_id=%s error=%s", model_id, e, exc_info=e)
        mark_needs_manual(app, "instance model_id=%s" % model_id)
        try:
            await db.release_model_lock_from_app(app, model_id)
        except Exception as inner:
            logger.error(
                "unexpected where=instance isolate unlock model_id=%s error=%s",
                model_id,
                inner,
                exc_info=inner,
            )
        return False
    try:
        await db.release_model_lock_from_app(app, model_id)
    except Exception as e:
        logger.error(
            "unexpected where=instance isolate unlock model_id=%s error=%s",
            model_id,
            e,
            exc_info=e,
        )
    logger.error("instance isolated model_id=%s", model_id)
    return True
