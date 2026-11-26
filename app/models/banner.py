from datetime import datetime

from sqlalchemy import (
    Boolean, CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, String, func,
)
from sqlalchemy.orm import relationship

from app.core.database import Base
from app.services import r2_storage

# Vocabularios (strings en la DB, validados en la app - convencion del proyecto).
BANNER_PLACEMENTS = ("HOME_HERO", "HOME_PROMO")
BANNER_IMAGE_VARIANTS = ("DESKTOP", "MOBILE")


def banner_status(is_active: bool, starts_at: datetime | None, ends_at: datetime | None, now: datetime) -> str:
    """LIVE | SCHEDULED | EXPIRED | INACTIVE. Misma regla que el filtro publico de
    banner_service.live_condition: la ventana incluye starts_at y excluye ends_at."""
    if not is_active:
        return "INACTIVE"
    if starts_at is not None and starts_at > now:
        return "SCHEDULED"
    if ends_at is not None and ends_at <= now:
        return "EXPIRED"
    return "LIVE"


class BannerImage(Base):
    """Un archivo subido a R2 (POST /admin/banners/images), ya validado y convertido a WebP.
    Inmutable: reemplazar la imagen de un banner es subir otra. Las que ningun banner usa se
    borran (fila y objeto) despues de 24 h - ver banner_image_cleanup_worker.py."""
    __tablename__ = "banner_images"
    __table_args__ = (
        Index("ix_banner_images_created_at", "created_at"),
    )

    id = Column(Integer, primary_key=True)
    uuid = Column(String, unique=True, nullable=False)
    # Key dentro del bucket (banners/<uuid>.webp). La URL publica se arma con
    # MEDIA_PUBLIC_BASE_URL al serializar, asi un cambio de dominio no rompe nada.
    storage_key = Column(String, unique=True, nullable=False)
    width = Column(Integer, nullable=False)
    height = Column(Integer, nullable=False)
    size_bytes = Column(Integer, nullable=False)
    # Para que placement/variante se subio: un banner solo acepta imagenes de su placement.
    placement = Column(String(32), nullable=False)
    variant = Column(String(16), nullable=False)
    created_by_admin_id = Column(Integer, ForeignKey("admin_users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    @property
    def url(self) -> str:
        return r2_storage.public_url(self.storage_key)


class Banner(Base):
    """Banner de la tienda (carrusel de la home o promocional), administrado en
    /v1/admin/banners y leido por el storefront en GET /v1/banners. El texto va dentro de la
    imagen; `alt_text` es obligatorio por accesibilidad."""
    __tablename__ = "banners"
    __table_args__ = (
        CheckConstraint("ends_at IS NULL OR starts_at IS NULL OR ends_at > starts_at", name="ck_banners_window"),
        Index("ix_banners_placement_position", "placement", "position"),
    )

    id = Column(Integer, primary_key=True)
    uuid = Column(String, unique=True, nullable=False)
    placement = Column(String(32), nullable=False)
    # Nombre interno para el admin, no se muestra en la tienda.
    title = Column(String(120), nullable=False)
    alt_text = Column(String(200), nullable=False)
    # Ruta interna (/...) o URL https. NULL = banner sin link.
    link_url = Column(String(2048), nullable=True)
    # RESTRICT: una imagen en uso nunca se borra (lo aprovecha la limpieza de huerfanas).
    desktop_image_id = Column(Integer, ForeignKey("banner_images.id", ondelete="RESTRICT"), nullable=False, index=True)
    # NULL = el frontend usa la de desktop tambien en movil.
    mobile_image_id = Column(Integer, ForeignKey("banner_images.id", ondelete="RESTRICT"), nullable=True, index=True)
    position = Column(Integer, nullable=False, default=0)
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")
    starts_at = Column(DateTime(timezone=True), nullable=True)
    ends_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    updated_by_admin_id = Column(Integer, ForeignKey("admin_users.id"), nullable=True)

    # lazy="joined": siempre se serializan con sus imagenes (evita MissingGreenlet en async).
    desktop_image = relationship(BannerImage, foreign_keys=[desktop_image_id], lazy="joined")
    mobile_image = relationship(BannerImage, foreign_keys=[mobile_image_id], lazy="joined")
