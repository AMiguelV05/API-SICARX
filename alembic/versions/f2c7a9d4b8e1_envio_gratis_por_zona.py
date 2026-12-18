"""Envio gratis por zona: columnas de zona, cupon, base y opcion gratis en shipping_quotes

Revision ID: f2c7a9d4b8e1
Revises: e9b3d7f1a5c2
Create Date: 2026-12-17 00:00:00.000000

Ver shipping_rules.py. Todas nulas y sin indices: las cotizaciones viejas (zone NULL) se leen
como NATIONAL sin envio gratis, y caducan a los 30 min de todos modos. ADD COLUMN nulo sin
default no reescribe la tabla.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = 'f2c7a9d4b8e1'
down_revision: Union[str, None] = 'e9b3d7f1a5c2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("shipping_quotes", sa.Column("zone", sa.String(length=16), nullable=True))
    op.add_column("shipping_quotes", sa.Column("coupon_code", sa.String(), nullable=True))
    op.add_column("shipping_quotes", sa.Column("pricing_base", sa.Numeric(10, 2), nullable=True))
    op.add_column("shipping_quotes", sa.Column("free_option_id", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("shipping_quotes", "free_option_id")
    op.drop_column("shipping_quotes", "pricing_base")
    op.drop_column("shipping_quotes", "coupon_code")
    op.drop_column("shipping_quotes", "zone")
