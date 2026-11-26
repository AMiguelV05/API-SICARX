from datetime import datetime, timezone
from typing import List, Literal, Optional
from urllib.parse import urlsplit

from pydantic import AwareDatetime, Field, computed_field, field_validator, model_validator

from app.models.banner import banner_status
from app.schemas.base import CamelModel

BannerPlacement = Literal["HOME_HERO", "HOME_PROMO"]
BannerImageVariant = Literal["DESKTOP", "MOBILE"]
BannerStatus = Literal["LIVE", "SCHEDULED", "EXPIRED", "INACTIVE"]

_LINK_DESCRIPTION = (
    "Ruta interna que empieza con `/` (p. ej. `/categorias/herramientas`) o URL `https://`. "
    "`null` = banner sin link. Para medir clics, agrega parametros UTM."
)
_WINDOW_DESCRIPTION = "ISO 8601 con zona horaria. `null` = sin limite."


def validate_link_url(value: Optional[str]) -> Optional[str]:
    """Ruta interna o https con host. Rechaza `//host` y `/\\host` (el navegador los trata como
    otro dominio), otros esquemas (`javascript:`, `data:`, `http:`) y caracteres de control."""
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("El link no puede contener espacios ni caracteres de control.")
    if value.startswith("/"):
        if value.startswith("//") or value.startswith("/\\"):
            raise ValueError("Una ruta interna no puede empezar con '//' ni '/\\'.")
        return value
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError("El link debe ser una ruta interna ('/...') o una URL 'https://'.")
    return value


class _BannerWindowMixin(CamelModel):
    @model_validator(mode="after")
    def _check_window(self):
        starts_at, ends_at = getattr(self, "starts_at", None), getattr(self, "ends_at", None)
        if starts_at is not None and ends_at is not None and ends_at <= starts_at:
            raise ValueError("endsAt debe ser posterior a startsAt.")
        return self


class BannerCreate(_BannerWindowMixin):
    placement: BannerPlacement
    title: str = Field(min_length=1, max_length=120, description="Nombre interno, no se muestra en la tienda.")
    alt_text: str = Field(min_length=1, max_length=200, description="Texto alternativo (lo que dice la imagen).")
    link_url: Optional[str] = Field(default=None, max_length=2048, description=_LINK_DESCRIPTION)
    desktop_image_uuid: str = Field(description="Imagen subida con `variant=DESKTOP` y el mismo placement.")
    mobile_image_uuid: Optional[str] = Field(default=None, description="Imagen `variant=MOBILE` del mismo placement. Sin ella, se usa la de desktop.")
    is_active: bool = True
    starts_at: Optional[AwareDatetime] = Field(default=None, description=_WINDOW_DESCRIPTION)
    ends_at: Optional[AwareDatetime] = Field(default=None, description=_WINDOW_DESCRIPTION)

    @field_validator("link_url")
    @classmethod
    def check_link_url(cls, v: Optional[str]) -> Optional[str]:
        return validate_link_url(v)

    @field_validator("title", "alt_text")
    @classmethod
    def strip_text(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("No puede quedar vacio.")
        return v


class BannerUpdate(_BannerWindowMixin):
    """Parcial (`exclude_unset`). `placement` no se puede cambiar (crea otro banner). `linkUrl`,
    `mobileImageUuid`, `startsAt` y `endsAt` aceptan `null` explicito para quitarlos."""
    title: Optional[str] = Field(default=None, min_length=1, max_length=120)
    alt_text: Optional[str] = Field(default=None, min_length=1, max_length=200)
    link_url: Optional[str] = Field(default=None, max_length=2048, description=_LINK_DESCRIPTION)
    desktop_image_uuid: Optional[str] = None
    mobile_image_uuid: Optional[str] = None
    is_active: Optional[bool] = None
    starts_at: Optional[AwareDatetime] = Field(default=None, description=_WINDOW_DESCRIPTION)
    ends_at: Optional[AwareDatetime] = Field(default=None, description=_WINDOW_DESCRIPTION)

    @field_validator("link_url")
    @classmethod
    def check_link_url(cls, v: Optional[str]) -> Optional[str]:
        return validate_link_url(v)

    @field_validator("title", "alt_text")
    @classmethod
    def strip_text(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        v = v.strip()
        if not v:
            raise ValueError("No puede quedar vacio.")
        return v


class BannerReorderRequest(CamelModel):
    placement: BannerPlacement
    uuids: List[str] = Field(min_length=1, max_length=200, description="Todos los banners del placement, en el orden deseado.")


class BannerImageRef(CamelModel):
    url: str
    width: int
    height: int


class BannerPublic(CamelModel):
    uuid: str
    placement: BannerPlacement
    alt_text: str
    link_url: Optional[str]
    desktop_image: BannerImageRef
    mobile_image: Optional[BannerImageRef]


class BannerPublicListResponse(CamelModel):
    docs: List[BannerPublic]


class BannerImageAdmin(BannerImageRef):
    uuid: str
    placement: BannerPlacement
    variant: BannerImageVariant
    size_bytes: int
    created_at: datetime


class BannerAdmin(CamelModel):
    uuid: str
    placement: BannerPlacement
    title: str
    alt_text: str
    link_url: Optional[str]
    desktop_image: BannerImageAdmin
    mobile_image: Optional[BannerImageAdmin]
    position: int
    is_active: bool
    starts_at: Optional[datetime]
    ends_at: Optional[datetime]
    created_at: datetime
    updated_at: datetime

    @computed_field(description="LIVE (visible ahora), SCHEDULED (empieza despues), EXPIRED (ya termino) o INACTIVE (apagado).")
    @property
    def status(self) -> BannerStatus:
        return banner_status(self.is_active, self.starts_at, self.ends_at, datetime.now(timezone.utc))


class BannerAdminListResponse(CamelModel):
    total: int
    docs: List[BannerAdmin]


class BannerReorderResponse(CamelModel):
    docs: List[BannerAdmin]
