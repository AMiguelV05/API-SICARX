"""Borra imagenes de banners que ningun banner usa, con mas de 24 h (fila y objeto en R2).
No-op sin MEDIA_R2_* - ver banner_image_service.prune_orphan_images."""
import logging

from app.core.database import AsyncSessionLocal
from app.core.error_tracking import capture_exception
from app.services.banner_image_service import prune_orphan_images

logger = logging.getLogger(__name__)


async def scheduled_banner_image_cleanup_job() -> None:
    try:
        async with AsyncSessionLocal() as session:
            deleted = await prune_orphan_images(session)
        if deleted:
            logger.info(f"Imagenes de banners sin usar borradas: {deleted}.")
    except Exception as e:
        logger.error(f"Fallo en la tarea programada de limpieza de imagenes de banners: {e!r}")
        capture_exception(e, job="banner_image_cleanup")
