"""Subida de imagenes de banners: validacion y conversion a WebP con Pillow, subida a R2
(r2_storage.py) y registro en banner_images. Tambien la limpieza diaria de huerfanas.

Las medidas son por placement y variante. La imagen se adapta sola: se recorta a la
proporcion objetivo (el area que elija el admin con un cropper, o centrada si no manda
ninguna), se reduce al tamano objetivo y se recomprime. Solo se rechaza si el area usada
queda muy chica (se veria borrosa)."""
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
MIN_WIDTH_RATIO = 0.8  # el area recortada puede ser hasta 20 % mas chica que el ancho objetivo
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


@dataclass(frozen=True)
class CropBox:
    """Area elegida por el admin, en pixeles de la imagen ya orientada (como la muestra el
    navegador, que aplica la orientacion EXIF)."""
    x: int
    y: int
    width: int
    height: int


def _cover_box(left: int, top: int, w: int, h: int, ratio: float) -> tuple[int, int, int, int]:
    """El mayor rectangulo centrado de proporcion `ratio` dentro de (left, top, w, h), como
    (left, top, right, bottom) para Image.crop."""
    if w / h > ratio:
        new_w = max(1, round(h * ratio))
        left += (w - new_w) // 2
        w = new_w
    else:
        new_h = max(1, round(w / ratio))
        top += (h - new_h) // 2
        h = new_h
    return left, top, left + w, top + h


def process_image(data: bytes, spec: ImageSpec, crop: CropBox | None = None) -> tuple[bytes, int, int]:
    """Valida, recorta a la proporcion objetivo (`crop` o centrado), reduce al tamano objetivo
    si es mas grande y convierte a WebP (sin metadatos, orientacion EXIF aplicada).
    Bloqueante: llamar con asyncio.to_thread. Devuelve (bytes, ancho, alto)."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            if img.format not in ACCEPTED_FORMATS:
                raise ImageRejected(415, "Formato no soportado: usa JPG, PNG o WebP.")
            w, h = img.size
            if w * h > MAX_SOURCE_PIXELS:
                raise ImageRejected(422, f"La imagen es demasiado grande ({w}x{h}).")
            img = ImageOps.exif_transpose(img)
            w, h = img.size

            left, top, area_w, area_h = 0, 0, w, h
            if crop is not None:
                # Se recorta a los bordes: los croppers redondean y a veces se pasan 1 px.
                left, top = max(crop.x, 0), max(crop.y, 0)
                area_w = min(crop.x + crop.width, w) - left
                area_h = min(crop.y + crop.height, h) - top
                if area_w < 1 or area_h < 1:
                    raise ImageRejected(422, f"El recorte queda fuera de la imagen ({w}x{h}).")
            # El recorte del cropper ya trae la proporcion bloqueada; esto solo corrige el
            # redondeo. Sin recorte, toma el centro de la imagen completa.
            box = _cover_box(left, top, area_w, area_h, spec.width / spec.height)
            box_w, box_h = box[2] - box[0], box[3] - box[1]
            min_w = round(spec.width * MIN_WIDTH_RATIO)
            if box_w < min_w:
                raise ImageRejected(
                    422,
                    f"La imagen es muy chica: el area usada mide {box_w}x{box_h} y se necesitan al menos "
                    f"{min_w}x{round(spec.height * MIN_WIDTH_RATIO)} (ideal {spec.width}x{spec.height}).",
                )
            if box != (0, 0, w, h):
                img = img.crop(box)
            if box_w > spec.width:
                img = img.resize((spec.width, spec.height), Image.Resampling.LANCZOS)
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
