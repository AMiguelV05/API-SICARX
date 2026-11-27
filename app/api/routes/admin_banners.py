import asyncio
import logging
from typing import Annotated, Optional

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, UploadFile, status

from app.core.database import DbDep
from app.core.error_tracking import capture_exception
from app.core.security import CurrentAdminDep, SuperAdminDep, get_current_admin
from app.core.uploads import read_upload_bounded
from app.schemas.banner import (
    BannerAdmin,
    BannerAdminListResponse,
    BannerCreate,
    BannerImageAdmin,
    BannerImageVariant,
    BannerPlacement,
    BannerReorderRequest,
    BannerReorderResponse,
    BannerStatus,
    BannerUpdate,
)
from app.services import audit_service, banner_image_service, banner_service, r2_storage

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/admin/banners", tags=["Admin - Banners"], dependencies=[Depends(get_current_admin)])


@router.post("/images", response_model=BannerImageAdmin, status_code=status.HTTP_201_CREATED, summary="Subir una imagen de banner")
async def admin_upload_banner_image(
    db: DbDep,
    current: CurrentAdminDep,
    file: Annotated[UploadFile, File(description="JPG, PNG o WebP, maximo 5 MB.")],
    placement: Annotated[BannerPlacement, Form()],
    variant: Annotated[BannerImageVariant, Form()],
    crop_x: Annotated[Optional[int], Form(alias="cropX", ge=0)] = None,
    crop_y: Annotated[Optional[int], Form(alias="cropY", ge=0)] = None,
    crop_width: Annotated[Optional[int], Form(alias="cropWidth", ge=1)] = None,
    crop_height: Annotated[Optional[int], Form(alias="cropHeight", ge=1)] = None,
):
    """Adapta la imagen a las medidas del placement/variante: la recorta a la proporcion
    objetivo (el area `cropX/cropY/cropWidth/cropHeight` en pixeles, o centrada si no se
    manda), la reduce al tamano objetivo, la convierte a WebP sin metadatos y la sube al
    bucket publico. Devuelve el `uuid` que se usa en `desktopImageUuid`/`mobileImageUuid`.
    Una imagen que ningun banner usa se borra a las 24 h. `413` > 5 MB; `415` formato; `422`
    area muy chica o recorte invalido; `502` fallo al guardar; `503` almacenamiento no
    configurado."""
    if not r2_storage.is_configured():
        raise HTTPException(status_code=503, detail="El almacenamiento de imagenes no esta configurado.")
    crop_fields = (crop_x, crop_y, crop_width, crop_height)
    if any(v is not None for v in crop_fields) and any(v is None for v in crop_fields):
        raise HTTPException(status_code=422, detail="El recorte necesita cropX, cropY, cropWidth y cropHeight.")
    crop = banner_image_service.CropBox(*crop_fields) if crop_x is not None else None
    spec = banner_image_service.spec_for(placement, variant)
    data = await read_upload_bounded(file, banner_image_service.MAX_UPLOAD_BYTES, status.HTTP_413_CONTENT_TOO_LARGE)
    try:
        body, width, height = await asyncio.to_thread(banner_image_service.process_image, data, spec, crop)
    except banner_image_service.ImageRejected as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail)

    row = await banner_image_service.create_image_row(db, current, placement, variant, body, width, height)
    await db.commit()
    try:
        await banner_image_service.upload_object(row, body)
    except r2_storage.StorageError as e:
        logger.error(f"No se pudo subir la imagen de banner {row.uuid} a R2: {e}")
        capture_exception(e, job="banner_image_upload")
        await db.delete(row)
        await db.commit()
        raise HTTPException(status_code=502, detail="No se pudo guardar la imagen. Intenta de nuevo.")
    return BannerImageAdmin.model_validate(row)


@router.get("", response_model=BannerAdminListResponse, summary="Listar banners")
async def admin_list_banners(
    db: DbDep,
    placement: Annotated[Optional[BannerPlacement], Query()] = None,
    banner_status: Annotated[Optional[BannerStatus], Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 60,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    """Por placement y posicion. `status` filtra por el estado calculado al momento."""
    total, rows = await banner_service.list_banners(db, placement, banner_status, limit, offset)
    return BannerAdminListResponse(total=total, docs=[BannerAdmin.model_validate(r) for r in rows])


@router.put("/order", response_model=BannerReorderResponse, summary="Reordenar los banners de un placement")
async def admin_reorder_banners(db: DbDep, current: CurrentAdminDep, data: BannerReorderRequest = Body()):
    """`uuids` = todos los banners del placement (de cualquier estado) en el orden deseado.
    `409` si falta o sobra alguno."""
    rows = await banner_service.reorder_banners(db, current, data.placement, data.uuids)
    await audit_service.log_action(db, current, "banner.reorder", "banner", data.placement, {"uuids": data.uuids})
    await db.commit()
    return BannerReorderResponse(docs=[BannerAdmin.model_validate(r) for r in rows])


@router.get("/{banner_uuid}", response_model=BannerAdmin, summary="Detalle de un banner")
async def admin_get_banner(banner_uuid: str, db: DbDep):
    return BannerAdmin.model_validate(await banner_service.get_banner(db, banner_uuid))


@router.post("", response_model=BannerAdmin, status_code=status.HTTP_201_CREATED, summary="Crear un banner")
async def admin_create_banner(db: DbDep, current: CurrentAdminDep, data: BannerCreate = Body()):
    """Queda al final de su placement. Las imagenes deben haberse subido para ese placement y
    variante (`422` si no)."""
    row = await banner_service.create_banner(db, current, data.model_dump())
    await audit_service.log_action(db, current, "banner.create", "banner", row.uuid, banner_service.snapshot(row))
    await db.commit()
    return BannerAdmin.model_validate(row)


@router.patch("/{banner_uuid}", response_model=BannerAdmin, summary="Actualizar un banner")
async def admin_update_banner(banner_uuid: str, db: DbDep, current: CurrentAdminDep, data: BannerUpdate = Body()):
    """Parcial (`exclude_unset`). Para apagarlo sin borrarlo: `isActive: false`."""
    row, before = await banner_service.update_banner(db, current, banner_uuid, data.model_dump(exclude_unset=True))
    await audit_service.log_action(db, current, "banner.update", "banner", row.uuid,
                                   {"before": before, "after": banner_service.snapshot(row)})
    await db.commit()
    return BannerAdmin.model_validate(row)


@router.delete("/{banner_uuid}", status_code=status.HTTP_204_NO_CONTENT, summary="Eliminar un banner (solo super_admin)")
async def admin_delete_banner(banner_uuid: str, db: DbDep, current: SuperAdminDep):
    """Borrado real, solo `super_admin` (mismo reparto que cupones y sinonimos); el staff lo
    apaga con `isActive: false`. Sus imagenes se borran solas a las 24 h."""
    snapshot = await banner_service.delete_banner(db, banner_uuid)
    await audit_service.log_action(db, current, "banner.delete", "banner", banner_uuid, snapshot)
    await db.commit()
