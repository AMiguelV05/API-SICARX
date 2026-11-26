"""Subida de imagenes de banners: validacion y conversion a WebP con Pillow, subida a R2
(r2_storage.py) y registro en banner_images. Tambien la limpieza diaria de huerfanas.

Las medidas son por placement y variante: el diseno entrega cada pieza a ese tamano (o mas
grande, en la misma proporcion) y aqui se reduce al ancho objetivo y se recomprime."""
import io
import logging
import uuid as uuid_lib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import delete, exists, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.admin_user import AdminUser
from app.models.banner import Banner, BannerImage
from app.services import r2_storage

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ImageSpec:
    width: int
    height: int


# Medidas objetivo (px). Acordarlas con diseno antes de cambiarlas: las imagenes ya subidas
# conservan las suyas.
BANNER_IMAGE_SPECS: dict[tuple[str, str], ImageSpec] = {
    ("HOME_HERO", "DESKTOP"): ImageSpec(1920, 600),
    ("HOME_HERO", "MOBILE"): ImageSpec(800, 1000),
    ("HOME_PROMO", "DESKTOP"): ImageSpec(900, 450),
    ("HOME_PROMO", "MOBILE"): ImageSpec(800, 800),
}

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
# Tope de pixeles del archivo de origen, revisado ANTES de decodificar (anti bomba de
# descompresion): 40 MP sobra para cualquier pieza de banner.
MAX_SOURCE_PIXELS = 40_000_000
ASPECT_TOLERANCE = 0.03  # +-3 % de la proporcion objetivo
MIN_WIDTH_RATIO = 0.8  # se acepta hasta 20 % mas chica que el ancho objetivo
ACCEPTED_FORMATS = {"JPEG", "PNG", "WEBP"}
WEBP_QUALITY = 82
CACHE_CONTROL = "public, max-age=31536000, immutable"  # cada subida es un key nuevo
ORPHAN_GRACE = timedelta(hours=24)
CLEANUP_BATCH = 200


class ImageRejected(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def process_image(data: bytes, spec: ImageSpec) -> tuple[bytes, int, int]:
    """Valida y convierte a WebP (sin metadatos, orientacion EXIF aplicada, reducida al ancho
    objetivo si es mas grande). Bloqueante: llamar con asyncio.to_thread. Devuelve (bytes,
    ancho, alto)."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            if img.format not in ACCEPTED_FORMATS:
                raise ImageRejected(415, "Formato no soportado: usa JPG, PNG o WebP.")
            w, h = img.size
            if w * h > MAX_SOURCE_PIXELS:
                raise ImageRejected(422, f"La imagen es demasiado grande ({w}x{h}).")
            img = ImageOps.exif_transpose(img)
            w, h = img.size
            expected = spec.width / spec.height
            if abs((w / h) / expected - 1) > ASPECT_TOLERANCE:
                raise ImageRejected(
                    422, f"Proporcion incorrecta ({w}x{h}): se espera {spec.width}x{spec.height} o la misma proporcion.",
                )
            if w < spec.width * MIN_WIDTH_RATIO:
                raise ImageRejected(
                    422, f"La imagen es muy chica ({w}x{h}): se espera {spec.width}x{spec.height}.",
                )
            if w > spec.width:
                img = img.resize((spec.width, round(spec.width * h / w)), Image.Resampling.LANCZOS)
            has_alpha = img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info)
            target_mode = "RGBA" if has_alpha else "RGB"
            if img.mode != target_mode:
                img = img.convert(target_mode)
            out = io.BytesIO()
            # Sin exif=/icc_profile=: el WebP sale sin metadatos (ni GPS de la camara).
            img.save(out, "WEBP", quality=WEBP_QUALITY, method=4)
            return out.getvalue(), img.width, img.height
    except UnidentifiedImageError:
        raise ImageRejected(415, "El archivo no es una imagen valida (JPG, PNG o WebP).")
    except Image.DecompressionBombError:
        raise ImageRejected(422, "La imagen es demasiado grande.")
    except (OSError, ValueError) as e:
        # Archivo truncado o corrupto a mitad de la decodificacion.
        raise ImageRejected(422, f"No se pudo leer la imagen: {e}")


async def create_image_row(
    db: AsyncSession, admin: AdminUser, placement: str, variant: str, body: bytes, width: int, height: int,
) -> BannerImage:
    """Registra la imagen ANTES de subirla (el llamador hace commit y luego put_object): asi
    nunca queda en R2 un objeto que la limpieza no conozca. Si la subida falla, la fila sin
    banner se borra sola en la limpieza (o la borra el llamador)."""
    image_uuid = str(uuid_lib.uuid4())
    row = BannerImage(
        uuid=image_uuid, storage_key=f"banners/{image_uuid}.webp", width=width, height=height,
        size_bytes=len(body), placement=placement, variant=variant, created_by_admin_id=admin.id,
    )
    db.add(row)
    await db.flush()
    await db.refresh(row)
    return row


async def upload_object(row: BannerImage, body: bytes) -> None:
    await r2_storage.put_object(row.storage_key, body, "image/webp", CACHE_CONTROL)


def _is_referenced():
    return exists().where(or_(Banner.desktop_image_id == BannerImage.id, Banner.mobile_image_id == BannerImage.id))


async def prune_orphan_images(db: AsyncSession, now: datetime | None = None) -> int:
    """Borra imagenes que ningun banner usa y con mas de 24 h (subidas abandonadas, imagenes
    reemplazadas, banners borrados). Primero la fila (commit) y despues el objeto: si un
    banner la tomo justo ahora, la FK RESTRICT hace fallar el DELETE y la imagen se queda.
    Un fallo de R2 deja el objeto huerfano (solo se loggea; cuesta centavos). Devuelve cuantas
    se borraron."""
    if not r2_storage.is_configured():
        return 0
    cutoff = (now or datetime.now(timezone.utc)) - ORPHAN_GRACE
    candidates = (await db.execute(
        select(BannerImage.id, BannerImage.storage_key)
        .where(BannerImage.created_at < cutoff, ~_is_referenced())
        .order_by(BannerImage.id)
        .limit(CLEANUP_BATCH)
    )).all()

    deleted = 0
    for image_id, storage_key in candidates:
        try:
            result = await db.execute(
                delete(BannerImage).where(BannerImage.id == image_id, ~_is_referenced())
                .execution_options(synchronize_session=False)
            )
            await db.commit()
        except IntegrityError:
            await db.rollback()
            continue
        if not result.rowcount:
            continue
        deleted += 1
        try:
            await r2_storage.delete_object(storage_key)
        except r2_storage.StorageError as e:
            logger.warning(f"No se pudo borrar {storage_key} de R2 (queda huerfano en el bucket): {e}")
    return deleted


def spec_for(placement: str, variant: str) -> ImageSpec:
    spec = BANNER_IMAGE_SPECS.get((placement, variant))
    if spec is None:  # los Literal del schema ya lo impiden; defensa por si se agrega un placement
        raise HTTPException(status_code=422, detail=f"Sin medidas definidas para {placement}/{variant}.")
    return spec
