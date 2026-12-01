"""_bulk_insert_pairs inserta por lotes: una hoja Vehiculos grande se expandia a >16k pares
en un solo INSERT y asyncpg rechazaba la sentencia (limite de 32767 parametros)."""
from datetime import datetime, timezone

from sqlalchemy import func, select

from app.models.vehicle import Vehicle, product_vehicles
from app.services import bulk_import_service
from tests.conftest import make_product


async def test_bulk_insert_pairs_splits_into_chunks_and_counts_only_new(db, monkeypatch):
    # 2 columnas por fila -> lotes de 3 filas.
    monkeypatch.setattr(bulk_import_service, "_MAX_INSERT_PARAMS", 6)

    product = make_product()
    db.add(product)
    vehicles = [
        Vehicle(
            uuid=f"veh-chunk-{i}", vehicle_type="AUTOMOTIVE", make="Nissan", model="Tsuru",
            year_start=1990 + i, year_end=1990 + i, engine=None, updated_at=datetime.now(timezone.utc),
        )
        for i in range(8)
    ]
    db.add_all(vehicles)
    await db.flush()

    pairs = [{"vehicle_uuid": v.uuid, "product_id": product.id} for v in vehicles]
    # Uno ya asignado: ON CONFLICT DO NOTHING no lo cuenta.
    await db.execute(product_vehicles.insert().values(pairs[4]))

    inserted = await bulk_import_service._bulk_insert_pairs(
        db, product_vehicles, pairs, ["vehicle_uuid", "product_id"], product_vehicles.c.vehicle_uuid
    )

    assert inserted == 7
    total = await db.scalar(
        select(func.count()).select_from(product_vehicles).where(product_vehicles.c.product_id == product.id)
    )
    assert total == 8
