"""Asignacion de productos a vehiculos (PATCH incremental y asignacion por marca/modelo/anios):
cuenta solo los vinculos nuevos y manda un solo texto SQL sin importar cuantas filas
(unnest_insert, app/core/bulk_sql.py)."""
from datetime import datetime, timezone

from app.models.vehicle import Vehicle, product_vehicles
from app.services import vehicle_service
from tests.conftest import capture_sql, make_product


def _vehicle(uuid: str, year: int, model: str = "Tsuru") -> Vehicle:
    return Vehicle(
        uuid=uuid, vehicle_type="AUTOMOTIVE", make="Nissan", model=model,
        year_start=year, year_end=year, engine=None, updated_at=datetime.now(timezone.utc),
    )


async def test_patch_vehicle_products_counts_new_links_with_one_sql_text(db):
    vehicle = _vehicle("veh-patch", 1995)
    products = [make_product() for _ in range(5)]
    db.add(vehicle)
    db.add_all(products)
    await db.flush()
    await db.execute(product_vehicles.insert().values(vehicle_uuid=vehicle.uuid, product_id=products[0].id))

    async with capture_sql(db, "INSERT INTO product_vehicles") as seen:
        _, _, added_first, _ = await vehicle_service.patch_vehicle_products(
            db, vehicle.uuid, [p.sicar_uuid for p in products[:2]], []
        )
        _, _, added_second, _ = await vehicle_service.patch_vehicle_products(
            db, vehicle.uuid, [p.sicar_uuid for p in products], []
        )

    assert (added_first, added_second) == (1, 3)
    assert len(seen) == 1


async def test_assign_products_to_model_years_counts_new_links_with_one_sql_text(db):
    vehicles = [_vehicle("veh-assign-1", 2001), _vehicle("veh-assign-2", 2002), _vehicle("veh-other", 2001, model="Sentra")]
    products = [make_product() for _ in range(3)]
    db.add_all(vehicles + products)
    await db.flush()

    async with capture_sql(db, "INSERT INTO product_vehicles") as seen:
        vehicle_uuids, _, inserted_first = await vehicle_service.assign_products_to_model_years(
            db, make="Nissan", model="Tsuru", years=[2001], product_uuids=[products[0].sicar_uuid]
        )
        _, _, inserted_second = await vehicle_service.assign_products_to_model_years(
            db, make="Nissan", model="Tsuru", years=[2001, 2002], product_uuids=[p.sicar_uuid for p in products]
        )

    assert vehicle_uuids == ["veh-assign-1"]
    # 2 vehiculos x 3 productos = 6 pares, 1 ya existia de la primera llamada.
    assert (inserted_first, inserted_second) == (1, 5)
    assert len(seen) == 1
