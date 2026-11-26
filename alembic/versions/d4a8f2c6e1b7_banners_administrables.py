"""Banners administrables: tablas banner_images y banners

Revision ID: d4a8f2c6e1b7
Revises: c1e5b8d3f9a2
Create Date: 2026-11-26 00:00:00.000000

Ver banner_service.py y banner_image_service.py. Las imagenes viven en R2 (bucket media); aqui
solo su key, medidas y para que placement/variante se subieron.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = 'd4a8f2c6e1b7'
down_revision: Union[str, None] = 'c1e5b8d3f9a2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "banner_images",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("uuid", sa.String(), nullable=False, unique=True),
        sa.Column("storage_key", sa.String(), nullable=False, unique=True),
        sa.Column("width", sa.Integer(), nullable=False),
        sa.Column("height", sa.Integer(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("placement", sa.String(length=32), nullable=False),
        sa.Column("variant", sa.String(length=16), nullable=False),
        sa.Column("created_by_admin_id", sa.Integer(), sa.ForeignKey("admin_users.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_banner_images_created_at", "banner_images", ["created_at"])

    op.create_table(
        "banners",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("uuid", sa.String(), nullable=False, unique=True),
        sa.Column("placement", sa.String(length=32), nullable=False),
        sa.Column("title", sa.String(length=120), nullable=False),
        sa.Column("alt_text", sa.String(length=200), nullable=False),
        sa.Column("link_url", sa.String(length=2048), nullable=True),
        sa.Column("desktop_image_id", sa.Integer(), sa.ForeignKey("banner_images.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("mobile_image_id", sa.Integer(), sa.ForeignKey("banner_images.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_by_admin_id", sa.Integer(), sa.ForeignKey("admin_users.id"), nullable=True),
        sa.CheckConstraint("ends_at IS NULL OR starts_at IS NULL OR ends_at > starts_at", name="ck_banners_window"),
    )
    op.create_index("ix_banners_placement_position", "banners", ["placement", "position"])
    op.create_index("ix_banners_desktop_image_id", "banners", ["desktop_image_id"])
    op.create_index("ix_banners_mobile_image_id", "banners", ["mobile_image_id"])


def downgrade() -> None:
    op.drop_index("ix_banners_mobile_image_id", table_name="banners")
    op.drop_index("ix_banners_desktop_image_id", table_name="banners")
    op.drop_index("ix_banners_placement_position", table_name="banners")
    op.drop_table("banners")
    op.drop_index("ix_banner_images_created_at", table_name="banner_images")
    op.drop_table("banner_images")
