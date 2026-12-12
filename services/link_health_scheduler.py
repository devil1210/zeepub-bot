import asyncio
import logging
from datetime import datetime, timedelta

from services.link_health_service import LinkHealthService
from services.settings_service import SettingsService

logger = logging.getLogger(__name__)


async def link_health_loop(bot=None):
    """Ejecuta la auditoría automática de enlaces diariamente a la hora configurada."""
    logger.info("Link health scheduler started")
    settings = SettingsService()
    while True:
        try:
            target_time = await settings.get_setting("link_health_time", "05:00")
            try:
                hour_str, minute_str = str(target_time).split(":")
                hour, minute = int(hour_str), int(minute_str)
            except Exception:
                logger.warning(f"Formato link_health_time inválido '{target_time}', usando 05:00")
                hour, minute = 5, 0

            now = datetime.now()
            next_run = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if next_run <= now:
                next_run += timedelta(days=1)

            wait_seconds = (next_run - now).total_seconds()
            logger.info(
                f"Próxima auditoría automática de enlaces: {next_run.strftime('%Y-%m-%d %H:%M')}"
            )
            await asyncio.sleep(wait_seconds)

            await LinkHealthService.run_full_check(bot=bot, trigger="scheduled")
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            logger.info("Link health scheduler cancelled")
            break
        except Exception as exc:
            logger.error(f"Error en link_health_loop: {exc}", exc_info=True)
            await asyncio.sleep(3600)


def start_link_health_scheduler(bot=None):
    """Inicia el scheduler de salud de enlaces en background."""
    task = asyncio.create_task(link_health_loop(bot))
    logger.info("Link health scheduler task created")
    return task
