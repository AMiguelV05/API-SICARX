from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Query

from app.core.database import DbDep
from app.core.security import validate_api_key
from app.schemas.banner import BannerPlacement, BannerPublic, BannerPublicListResponse
from app.services import banner_service

router = APIRouter(tags=["Banners"], dependencies=[Depends(validate_api_key)])


@router.get("/banners", response_model=BannerPublicListResponse, summary="Banners vigentes de la tienda")
async def list_banners(
    db: DbDep,
    placement: Annotated[Optional[BannerPlacement], Query(description="Sin el, todos los placements.")] = None,
):
    """Solo los activos y dentro de su ventana (`startsAt` incluido, `endsAt` excluido), por
    placement y en el orden que definio el admin. Sin paginar. `docs` vacio = no mostrar la
    seccion. Cachea la respuesta del lado del frontend (p. ej. `revalidate: 60`)."""
    rows = await banner_service.list_live_banners(db, placement)
    return BannerPublicListResponse(docs=[BannerPublic.model_validate(r) for r in rows])
