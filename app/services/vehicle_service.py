import logging
import uuid as uuid_lib
from datetime import datetime, timezone
from fastapi import HTTPException, status
from sqlalchemy import select, func, delete, insert, or_, and_, text
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.bulk_sql import unnest_insert
from app.models.vehicle import Vehicle, product_vehicles
from app.models.product import Product

logger = logging.getLogger(__name__)


def _validate_year_range(year_start: int, year_end: int | None) -> None:
    if year_end is not None and year_end < year_start:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="yearEnd no puede ser menor que yearStart.")


async def create_vehicle(db: AsyncSession, vehicle_type: str, make: str, model: str, year_start: int, year_end: int | None, engine: str | None) -> Vehicle:
    _validate_year_range(year_start, year_end)

    vehicle = Vehicle(
        uuid=str(uuid_lib.uuid4()),
        vehicle_type=vehicle_type,
        make=make,
        model=model,
        year_start=year_start,
        year_end=year_end,
        engine=engine,
        updated_at=datetime.now(timezone.utc),
    )
    db.add(vehicle)
    await db.commit()
    await db.refresh(vehicle)
    logger.info(f"Vehiculo '{vehicle.make} {vehicle.model}' ({vehicle.uuid}) creado via /admin.")
    return vehicle


async def update_vehicle(db: AsyncSession, vehicle_uuid: str, data: dict) -> Vehicle:
    """`data` = VehicleUpdateRequest.model_dump(exclude_unset=True). El rango de anios se
    valida contra los valores EFECTIVOS (ya mezclados con lo existente)."""
    vehicle = await db.get(Vehicle, vehicle_uuid)
    if vehicle is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vehiculo no encontrado.")

    effective_year_start = data.get("year_start", vehicle.year_start)
    effective_year_end = data["year_end"] if "year_end" in data else vehicle.year_end
    _validate_year_range(effective_year_start, effective_year_end)

    for field in ("vehicle_type", "make", "model", "year_start", "year_end", "engine"):
        if field in data:
            setattr(vehicle, field, data[field])

    vehicle.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(vehicle)
    logger.info(f"Vehiculo {vehicle.uuid} actualizado via /admin.")
    return vehicle


async def delete_vehicle(db: AsyncSession, vehicle_uuid: str) -> None:
    vehicle = await db.get(Vehicle, vehicle_uuid)
    if vehicle is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vehiculo no encontrado.")

    has_products = await db.scalar(select(product_vehicles.c.product_id).where(product_vehicles.c.vehicle_uuid == vehicle_uuid).limit(1))
    if has_products:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Este vehiculo tiene productos asignados; quitalos primero.")

    await db.delete(vehicle)
    await db.commit()
    logger.info(f"Vehiculo {vehicle_uuid} eliminado via /admin.")


def _escape_ilike(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def list_vehicles(
    db: AsyncSession,
    *,
    vehicle_type: str | None,
    make: str | None,
    model: str | None,
    limit: int,
    offset: int,
) -> tuple[int, list[Vehicle]]:
    """Unico punto donde el admin puede ver que vehiculos ya existen antes de asignarles
    productos (a diferencia de categories, no hay otro endpoint para esto)."""
    stmt = select(Vehicle)
    if vehicle_type:
        stmt = stmt.where(Vehicle.vehicle_type == vehicle_type)
    if make:
        stmt = stmt.where(Vehicle.make.ilike(f"%{_escape_ilike(make)}%", escape="\\"))
    if model:
        stmt = stmt.where(Vehicle.model.ilike(f"%{_escape_ilike(model)}%", escape="\\"))

    total = await db.scalar(select(func.count()).select_from(stmt.subquery()))
    result = await db.execute(stmt.order_by(Vehicle.make, Vehicle.model, Vehicle.year_start).limit(limit).offset(offset))
    return total or 0, list(result.scalars().all())


async def replace_vehicle_products(db: AsyncSession, vehicle_uuid: str, product_uuids: list[str]) -> list[str]:
    """Reemplaza el conjunto COMPLETO de productos del vehiculo (no incremental) - mismo
    patron que taxonomy_service.replace_category_products."""
    vehicle = await db.get(Vehicle, vehicle_uuid)
    if vehicle is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vehiculo no encontrado.")

    unique_uuids = sorted(set(product_uuids))
    product_ids: list[int] = []
    if unique_uuids:
        result = await db.execute(
            select(Product.id, Product.sicar_uuid).where(Product.sicar_uuid.in_(unique_uuids), Product.is_deleted == False)
        )
        found = {row.sicar_uuid: row.id for row in result.all()}
        missing = [u for u in unique_uuids if u not in found]
        if missing:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Productos no encontrados: {', '.join(missing)}")
        product_ids = [found[u] for u in unique_uuids]

    await db.execute(delete(product_vehicles).where(product_vehicles.c.vehicle_uuid == vehicle_uuid))
    if product_ids:
        await db.execute(
            insert(product_vehicles),
            [{"vehicle_uuid": vehicle_uuid, "product_id": pid} for pid in product_ids],
        )
    await db.commit()
    logger.info(f"Vehiculo {vehicle_uuid}: productos asignados reemplazados via /admin ({len(product_ids)} productos).")
    return unique_uuids


async def patch_vehicle_products(db: AsyncSession, vehicle_uuid: str, add_uuids: list[str], remove_uuids: list[str]) -> tuple[list[str], list[str], int, int]:
    """Incremental (a diferencia de replace_vehicle_products): agrega/quita sin tocar el
    resto del conjunto asignado - pensado para vehiculos con mas productos asignados que
    el limite de GET .../products. `remove_uuids` es tolerante (no valida existencia)."""
    vehicle = await db.get(Vehicle, vehicle_uuid)
    if vehicle is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vehiculo no encontrado.")

    unique_add = sorted(set(add_uuids))
    add_product_ids: list[int] = []
    if unique_add:
        result = await db.execute(
            select(Product.id, Product.sicar_uuid).where(Product.sicar_uuid.in_(unique_add), Product.is_deleted == False)
        )
        found = {row.sicar_uuid: row.id for row in result.all()}
        missing = [u for u in unique_add if u not in found]
        if missing:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Productos no encontrados: {', '.join(missing)}")
        add_product_ids = [found[u] for u in unique_add]

    added_count = 0
    if add_product_ids:
        # unnest_insert, no .values(lista): SQL constante sin importar cuantas filas (app/core/bulk_sql.py).
        insert_stmt = unnest_insert(
            product_vehicles, [{"vehicle_uuid": vehicle_uuid, "product_id": pid} for pid in add_product_ids]
        ).on_conflict_do_nothing(index_elements=["vehicle_uuid", "product_id"]).returning(product_vehicles.c.product_id)
        insert_result = await db.execute(insert_stmt)
        added_count = len(insert_result.all())

    unique_remove = sorted(set(remove_uuids))
    removed_count = 0
    if unique_remove:
        delete_stmt = delete(product_vehicles).where(
            product_vehicles.c.vehicle_uuid == vehicle_uuid,
            product_vehicles.c.product_id.in_(select(Product.id).where(Product.sicar_uuid.in_(unique_remove))),
        ).returning(product_vehicles.c.product_id)
        delete_result = await db.execute(delete_stmt)
        removed_count = len(delete_result.all())

    await db.commit()
    logger.info(
        f"Vehiculo {vehicle_uuid}: {added_count} producto(s) agregado(s), {removed_count} quitado(s) via PATCH /admin."
    )
    return unique_add, unique_remove, added_count, removed_count


async def list_vehicle_products(db: AsyncSession, vehicle_uuid: str, limit: int, offset: int) -> tuple[int, list[Product]]:
    vehicle = await db.get(Vehicle, vehicle_uuid)
    if vehicle is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vehiculo no encontrado.")

    base = select(Product).join(product_vehicles, Product.id == product_vehicles.c.product_id).where(
        product_vehicles.c.vehicle_uuid == vehicle_uuid,
        Product.is_deleted == False,
    )
    total = await db.scalar(select(func.count()).select_from(base.subquery()))
    result = await db.execute(base.order_by(Product.name).limit(limit).offset(offset))
    return total or 0, list(result.scalars().all())


async def get_vehicles_for_product(db: AsyncSession, product_uuid: str) -> list[Vehicle]:
    """Direccion inversa de `list_vehicle_products` - precarga la pantalla admin de "editar
    tags de este producto"."""
    product = await db.scalar(select(Product).where(Product.sicar_uuid == product_uuid, Product.is_deleted == False))
    if product is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Producto no encontrado.")

    stmt = select(Vehicle).join(
        product_vehicles, Vehicle.uuid == product_vehicles.c.vehicle_uuid
    ).where(
        product_vehicles.c.product_id == product.id
    ).order_by(Vehicle.make, Vehicle.model, Vehicle.year_start)
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def get_distinct_models_for_years(db: AsyncSession, *, make: str, years: list[int], vehicle_type: str | None = None) -> list[str]:
    """Modelos de `make` presentes en TODOS los `years` (interseccion, no union) - para la
    asignacion masiva. Mismo patron `generate_series` que `get_distinct_years`, agrupado
    con `HAVING COUNT(DISTINCT y) = :num_years` para exigir cobertura completa."""
    distinct_years = sorted(set(years))
    current_year = datetime.now(timezone.utc).year
    query = text("""
        SELECT model
        FROM vehicles v, generate_series(v.year_start, COALESCE(v.year_end, :current_year)) AS y
        WHERE v.make = :make
          AND (CAST(:vehicle_type AS VARCHAR) IS NULL OR v.vehicle_type = CAST(:vehicle_type AS VARCHAR))
          AND y = ANY(CAST(:years AS INTEGER[]))
        GROUP BY model
        HAVING COUNT(DISTINCT y) = :num_years
        ORDER BY model
    """)
    result = await db.execute(query, {
        "make": make,
        "vehicle_type": vehicle_type,
        "years": distinct_years,
        "current_year": current_year,
        "num_years": len(distinct_years),
    })
    return [row[0] for row in result.all()]


async def assign_products_to_model_years(
    db: AsyncSession,
    *,
    make: str,
    model: str,
    years: list[int],
    vehicle_type: str | None = None,
    engine: str | None = None,
    product_uuids: list[str],
) -> tuple[list[str], list[str], int]:
    """Asignacion ADITIVA (no reemplaza, a diferencia de `replace_vehicle_products`) -
    agrega `product_uuids` a todos los fitments de `make`/`model` cuyo rango de anios
    toque `years`; `engine` opcional aplica a todas las variantes si se omite.

    Devuelve (vehicle_uuids, product_uuids, vinculos nuevos insertados) - pares ya
    existentes se ignoran via `ON CONFLICT DO NOTHING` (idempotente ante reintentos)."""
    unique_product_uuids = sorted(set(product_uuids))
    result = await db.execute(
        select(Product.id, Product.sicar_uuid).where(Product.sicar_uuid.in_(unique_product_uuids), Product.is_deleted == False)
    )
    found = {row.sicar_uuid: row.id for row in result.all()}
    missing = [u for u in unique_product_uuids if u not in found]
    if missing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Productos no encontrados: {', '.join(missing)}")
    product_ids = [found[u] for u in unique_product_uuids]

    year_conditions = [
        and_(Vehicle.year_start <= y, or_(Vehicle.year_end.is_(None), Vehicle.year_end >= y))
        for y in sorted(set(years))
    ]
    stmt = select(Vehicle).where(Vehicle.make == make, Vehicle.model == model, or_(*year_conditions))
    if vehicle_type:
        stmt = stmt.where(Vehicle.vehicle_type == vehicle_type)
    if engine:
        stmt = stmt.where(Vehicle.engine == engine)

    result = await db.execute(stmt)
    vehicles = list(result.scalars().all())
    if not vehicles:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No se encontraron vehiculos para esa combinacion de marca/modelo/anios.")

    rows = [{"vehicle_uuid": v.uuid, "product_id": pid} for v in vehicles for pid in product_ids]
    insert_stmt = unnest_insert(product_vehicles, rows).on_conflict_do_nothing(
        index_elements=["vehicle_uuid", "product_id"]
    ).returning(product_vehicles.c.vehicle_uuid)
    insert_result = await db.execute(insert_stmt)
    inserted_count = len(insert_result.all())
    await db.commit()

    vehicle_uuids = sorted({v.uuid for v in vehicles})
    logger.info(
        f"Asignacion masiva via /admin: {len(unique_product_uuids)} producto(s) -> "
        f"{make} {model} anios={years} -> {len(vehicle_uuids)} vehiculo(s), {inserted_count} vinculo(s) nuevos."
    )
    return vehicle_uuids, unique_product_uuids, inserted_count


# --- Publico (/v1/vehicles/*): facets en cascada - a diferencia de list_vehicles (admin, ILIKE), asume que cada valor ya viene de un paso previo, por eso usa igualdad exacta -----

async def get_distinct_makes(db: AsyncSession, *, vehicle_type: str | None = None) -> list[str]:
    stmt = select(Vehicle.make).distinct()
    if vehicle_type:
        stmt = stmt.where(Vehicle.vehicle_type == vehicle_type)
    result = await db.execute(stmt.order_by(Vehicle.make))
    return [row[0] for row in result.all()]


async def get_distinct_years(db: AsyncSession, *, make: str, vehicle_type: str | None = None) -> list[int]:
    """`year_start`/`year_end` es un rango; se expande con `generate_series` (raw SQL,
    mismo patron que `taxonomy_service.get_descendant_uuids`). `year_end IS NULL` se trata
    como vigente hasta el anio actual."""
    current_year = datetime.now(timezone.utc).year
    query = text("""
        SELECT DISTINCT y AS year
        FROM vehicles v, generate_series(v.year_start, COALESCE(v.year_end, :current_year)) AS y
        WHERE v.make = :make
          AND (CAST(:vehicle_type AS VARCHAR) IS NULL OR v.vehicle_type = CAST(:vehicle_type AS VARCHAR))
        ORDER BY y DESC
    """)
    result = await db.execute(query, {"make": make, "vehicle_type": vehicle_type, "current_year": current_year})
    return [row[0] for row in result.all()]


async def get_distinct_models(db: AsyncSession, *, make: str, year: int, vehicle_type: str | None = None) -> list[str]:
    """Segundo paso de la cascada (anio antes que modelo, ver CLAUDE.md) - filtra por
    contencion de rango, igual que `get_distinct_engines`."""
    stmt = select(Vehicle.model).distinct().where(
        Vehicle.make == make,
        Vehicle.year_start <= year,
        or_(Vehicle.year_end.is_(None), Vehicle.year_end >= year),
    )
    if vehicle_type:
        stmt = stmt.where(Vehicle.vehicle_type == vehicle_type)
    result = await db.execute(stmt.order_by(Vehicle.model))
    return [row[0] for row in result.all()]


async def get_distinct_engines(db: AsyncSession, *, make: str, model: str, year: int, vehicle_type: str | None = None) -> list[str]:
    stmt = select(Vehicle.engine).distinct().where(
        Vehicle.make == make,
        Vehicle.model == model,
        Vehicle.year_start <= year,
        or_(Vehicle.year_end.is_(None), Vehicle.year_end >= year),
        Vehicle.engine.is_not(None),
    )
    if vehicle_type:
        stmt = stmt.where(Vehicle.vehicle_type == vehicle_type)
    result = await db.execute(stmt.order_by(Vehicle.engine))
    return [row[0] for row in result.all()]


async def list_matching_vehicles(
    db: AsyncSession,
    *,
    vehicle_type: str | None = None,
    make: str | None = None,
    model: str | None = None,
    year: int | None = None,
    engine: str | None = None,
    limit: int,
    offset: int,
) -> tuple[int, list[Vehicle]]:
    """Paso final de la cascada publica: resuelve la seleccion a fitment(s) reales, cada
    uno con su `uuid` listo para `vehicleUuid` en `POST /products`/`POST /search`."""
    stmt = select(Vehicle)
    if vehicle_type:
        stmt = stmt.where(Vehicle.vehicle_type == vehicle_type)
    if make:
        stmt = stmt.where(Vehicle.make == make)
    if model:
        stmt = stmt.where(Vehicle.model == model)
    if year is not None:
        stmt = stmt.where(Vehicle.year_start <= year, or_(Vehicle.year_end.is_(None), Vehicle.year_end >= year))
    if engine:
        stmt = stmt.where(Vehicle.engine == engine)

    total = await db.scalar(select(func.count()).select_from(stmt.subquery()))
    result = await db.execute(stmt.order_by(Vehicle.make, Vehicle.model, Vehicle.year_start).limit(limit).offset(offset))
    return total or 0, list(result.scalars().all())
