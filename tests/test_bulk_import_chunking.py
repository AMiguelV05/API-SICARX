"""_bulk_insert_pairs: una hoja Vehiculos grande se expande a miles de pares.

- Antes iba en un solo INSERT y asyncpg lo rechazaba (limite de 32767 parametros).
- Despues se partio en lotes con .values(lista): cada tamano de lote era un texto SQL distinto,
  y asyncpg guarda una sentencia preparada por texto y por conexion (memoria retenida).
Ahora usa unnest_insert (app/core/bulk_sql.py): un arreglo por columna, un solo texto SQL."""
from datetime import datetime, timezone

from sqlalchemy import func, select

from app.models.vehicle import Vehicle, product_vehicles
from app.services import bulk_import_service
from tests.conftest import capture_sql, make_product


def _vehicles(prefix: str, n: int) -> list[Vehicle]:
    return [
        Vehicle(
            uuid=f"{prefix}-{i}", vehicle_type="AUTOMOTIVE", make="Nissan", model="Tsuru",
            year_start=1990, year_end=1990, engine=f"E{i}", updated_at=datetime.now(timezone.utc),
        )
        for i in range(n)
    ]


async def _insert(db, pairs) -> int:
    return await bulk_import_service._bulk_insert_pairs(
        db, product_vehicles, pairs, ["vehicle_uuid", "product_id"], product_vehicles.c.vehicle_uuid
    )


async def test_bulk_insert_pairs_counts_only_new_across_batches(db):
    # 2500 pares x 2 columnas: antes eran varios lotes; el conteo debe sumar todos.
    product = make_product()
    db.add(product)
    vehicles = _vehicles("veh-chunk", 2500)
    db.add_all(vehicles)
    await db.flush()

    pairs = [{"vehicle_uuid": v.uuid, "product_id": product.id} for v in vehicles]
    # Uno ya asignado: ON CONFLICT DO NOTHING no lo cuenta.
    await db.execute(product_vehicles.insert().values(pairs[1500]))

    assert await _insert(db, pairs) == 2499
    total = await db.scalar(
        select(func.count()).select_from(product_vehicles).where(product_vehicles.c.product_id == product.id)
    )
    assert total == 2500


async def test_bulk_insert_pairs_sends_one_sql_text_whatever_the_row_count(db):
    product = make_product()
    db.add(product)
    vehicles = _vehicles("veh-cache", 12)
    db.add_all(vehicles)
    await db.flush()
    pairs = [{"vehicle_uuid": v.uuid, "product_id": product.id} for v in vehicles]

    async with capture_sql(db, "INSERT INTO product_vehicles") as seen:
        assert await _insert(db, pairs[:1]) == 1
        assert await _insert(db, pairs[1:4]) == 3
        assert await _insert(db, pairs[4:12]) == 8

    assert len(seen) == 1
