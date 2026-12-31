from pathlib import Path

from station import logger
from station.prototypes.hermes.config import hermes_home_path
from station.prototypes.hermes.config_write import write_hermes_config
from station.prototypes.hermes.gateway_client import HermesGatewayProcess


async def boot_hermes_process(*, settings, storage_dir, extra_env=None, prepare_home=None):
    Path(settings.workspace_dir).expanduser().mkdir(parents=True, exist_ok=True)
    if not settings.hermes_root.exists():
        raise FileNotFoundError("Hermes root not found: %s" % settings.hermes_root)
    hermes_home = hermes_home_path(storage_dir)
    if prepare_home is not None:
        await prepare_home(hermes_home=hermes_home, settings=settings)
    write_hermes_config(
        hermes_home=hermes_home,
        settings=settings,
        storage_dir=storage_dir,
    )
    gateway = HermesGatewayProcess(settings=settings, hermes_home=hermes_home)
    await gateway.start(extra_env=extra_env or {})
    logger.info(
        "Hermes process started provider=%s model=%s workspace=%s",
        settings.gateway_provider(),
        settings.model,
        settings.workspace_dir,
    )
    return gateway, hermes_home
