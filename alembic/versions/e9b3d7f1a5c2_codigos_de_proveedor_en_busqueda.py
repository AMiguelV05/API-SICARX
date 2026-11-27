"""Codigos de proveedor en la busqueda: triggers de supplier_products que marcan search_dirty_at

Revision ID: e9b3d7f1a5c2
Revises: d4a8f2c6e1b7
Create Date: 2026-11-27 00:00:00.000000

El documento de Typesense ahora lleva en additional_skus los supplier_products.supplier_code
del producto (search_index.additional_codes), para que buscar el codigo original de URREA
("1222V") encuentre el producto cuyo sku de SICAR es "U1222V".

- INSERT/DELETE: mark_products_dirty_from_link (la misma de product_categories/product_vehicles,
  por sentencia con tabla de transicion `changed`).
- UPDATE: solo marca si cambio supplier_code o product_id (el producto viejo y el nuevo). El
  worker de URREA reescribe disponibilidad/precio de miles de filas en cada pasada; eso no debe
  reindexar nada. Postgres no admite lista de columnas (UPDATE OF ...) con tablas de
  transicion, de ahi la comparacion dentro de la funcion.
- Sin subir SCHEMA_VERSION (el esquema no cambio): se marcan para reindexar solo los productos
  que ya tienen supplier_products, y drain_dirty los lleva al indice.
"""
from typing import Sequence, Union

from alembic import op


revision: str = 'e9b3d7f1a5c2'
down_revision: Union[str, None] = 'd4a8f2c6e1b7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_MARK_SUPPLIER_PRODUCTS = "UPDATE products SET search_dirty_at = now() WHERE id IN (SELECT product_id FROM supplier_products)"


def upgrade() -> None:
    op.execute("""
        CREATE OR REPLACE FUNCTION mark_products_dirty_from_supplier_update() RETURNS trigger AS $$
        BEGIN
            UPDATE products SET search_dirty_at = now()
            WHERE id IN (
                SELECT unnest(ARRAY[o.product_id, n.product_id])
                FROM old_rows o JOIN new_rows n ON n.id = o.id
                WHERE o.product_id IS DISTINCT FROM n.product_id
                   OR o.supplier_code IS DISTINCT FROM n.supplier_code
            );
            RETURN NULL;
        END
        $$ LANGUAGE plpgsql
    """)
    op.execute("""
        CREATE TRIGGER trg_supplier_products_search_dirty_ins
        AFTER INSERT ON supplier_products
        REFERENCING NEW TABLE AS changed
        FOR EACH STATEMENT EXECUTE FUNCTION mark_products_dirty_from_link()
    """)
    op.execute("""
        CREATE TRIGGER trg_supplier_products_search_dirty_del
        AFTER DELETE ON supplier_products
        REFERENCING OLD TABLE AS changed
        FOR EACH STATEMENT EXECUTE FUNCTION mark_products_dirty_from_link()
    """)
    op.execute("""
        CREATE TRIGGER trg_supplier_products_search_dirty_upd
        AFTER UPDATE ON supplier_products
        REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
        FOR EACH STATEMENT EXECUTE FUNCTION mark_products_dirty_from_supplier_update()
    """)
    op.execute(_MARK_SUPPLIER_PRODUCTS)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_supplier_products_search_dirty_upd ON supplier_products")
    op.execute("DROP TRIGGER IF EXISTS trg_supplier_products_search_dirty_del ON supplier_products")
    op.execute("DROP TRIGGER IF EXISTS trg_supplier_products_search_dirty_ins ON supplier_products")
    op.execute("DROP FUNCTION IF EXISTS mark_products_dirty_from_supplier_update()")
    # Con el codigo anterior, los documentos vuelven a no llevar los codigos de proveedor.
    op.execute(_MARK_SUPPLIER_PRODUCTS)
