import importlib.metadata

from station.errors import ExternalError

GROUP = "station.prototypes"

_class_cache = {}


def register_kind(kind, cls):
    kind = kind.strip()
    _class_cache[kind] = cls
    return cls


def resolve_prototype_class(kind):
    cached = _class_cache.get(kind)
    if cached is not None:
        return cached
    matches = [ep for ep in importlib.metadata.entry_points(group=GROUP) if ep.name == kind]
    if not matches:
        if not importlib.metadata.entry_points(group=GROUP):
            raise ExternalError(
                "Unknown prototype kind: %s. No %s entry points are installed" % (kind, GROUP)
            )
        raise ExternalError("Unknown prototype kind: %s" % kind)
    if len(matches) > 1:
        listed = ", ".join(sorted(ep.value for ep in matches))
        raise ExternalError("Duplicate prototype kind %s: %s" % (kind, listed))
    try:
        cls = matches[0].load()
    except Exception as exc:
        raise ExternalError("Cannot load prototype kind %s: %s" % (kind, exc)) from exc
    _class_cache[kind] = cls
    return cls
