import logging
from datetime import datetime, timezone
from decimal import Decimal
from fastapi import BackgroundTasks, HTTPException, status
from sqlalchemy import select, func, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from app.models.order import Order, SicarSyncOutbox
from app.models.product import SyncStatus
from app.models.refund import Refund
from app.models.chargeback import Chargeback
from app.models.admin_user import AdminUser
from app.schemas.admin import (
    AdminHealthResponse,
    SyncStatusResponse,
    AdminOrderPublic,
    ShippingQuoteRequest,
    ShippingQuoteOption,
    ShippingGenerateRequest,
)
from app.schemas.client import ClientAddressPublic
from app.core import error_tracking
from app.services.sicar_auth import sicar_auth
from app.services import shipping_service
from app.services import order_status_notification_service
from app.services import payment_service
from app.services import audit_service
from app.services.order_history_service import prepare_local_cancellation
from app.services.order_cancellation_notification_service import notify_order_cancelled
from app.services.order_display_service import resolve_client_name

logger = logging.getLogger(__name__)

OUTBOX_STATUSES = ("PENDING", "IN_PROGRESS", "SUCCEEDED", "FAILED")

# Transiciones legales para /advance-status (adelante + un paso de reversion). PENDING_ACCEPTANCE ausente: salir de ahi es trabajo exclusivo de /accept.
_LEGAL_DISPATCH_TRANSITIONS: dict[str, set[str]] = {
    "PENDING": {"PREPARING"},
    "PREPARING": {"PENDING", "COMPLETE"},
    "COMPLETE": {"PREPARING", "DISPATCHED"},
    "DISPATCHED": {"COMPLETE"},
}


async def get_health(db: AsyncSession) -> AdminHealthResponse:
    try:
        await db.execute(text("SELECT 1"))
        database_ok = True
    except Exception as e:
        logger.error(f"GET /admin/health: fallo el ping a la base de datos: {e}")
        database_ok = False

    token = await sicar_auth.get_token()

    counts_result = await db.execute(
        select(SicarSyncOutbox.status, func.count()).group_by(SicarSyncOutbox.status)
    )
    counts = {s: 0 for s in OUTBOX_STATUSES}
    counts.update({row[0]: row[1] for row in counts_result.all()})

    return AdminHealthResponse(
        database_ok=database_ok,
        sicar_token_present=bool(token),
        outbox_counts=counts,
    )


async def get_catalog_sync_status(db: AsyncSession) -> SyncStatusResponse:
    """Fila unica (id=1) escrita por sync_task.py; si el worker nunca corrio, responde con
    todos los campos en None en vez de 404."""
    row = await db.get(SyncStatus, 1)
    if row is None:
        return SyncStatusResponse()
    return SyncStatusResponse.model_validate(row)


async def list_outbox(db: AsyncSession, status_filter: list[str] | None, limit: int, offset: int) -> tuple[int, list[SicarSyncOutbox]]:
    statuses = status_filter or ["PENDING", "IN_PROGRESS", "FAILED"]
    total = await db.scalar(
        select(func.count()).select_from(SicarSyncOutbox).where(SicarSyncOutbox.status.in_(statuses))
    )
    result = await db.execute(
        select(SicarSyncOutbox)
        .where(SicarSyncOutbox.status.in_(statuses))
        .order_by(SicarSyncOutbox.next_attempt_at)
        .limit(limit)
        .offset(offset)
    )
    return total or 0, list(result.scalars().all())


async def retry_outbox_row(db: AsyncSession, row_id: int) -> SicarSyncOutbox:
    row = await db.get(SicarSyncOutbox, row_id)
    if row is None or row.status != "FAILED":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No se encontro una fila FAILED con ese id.")
    row.status = "PENDING"
    row.next_attempt_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(row)
    logger.info(f"sicar_sync_outbox {row.id} (orden {row.order_id}) reiniciada manualmente a PENDING via /admin.")
    return row


async def _to_admin_order_public(order: Order) -> AdminOrderPublic:
    client_account = await order.awaitable_attrs.client_account
    contact_email = ((order.delivery_info or {}).get("contactInfo") or {}).get("email")
    client_email = contact_email or (client_account.email if client_account else None)

    public = AdminOrderPublic.model_validate(order)
    public.client_email = client_email
    public.client_name = resolve_client_name(order, client_account)
    public.is_guest = client_account is None
    public.client_uuid = client_account.uuid if client_account else None
    public.guest_email = order.guest_email
    # delivery_address_snapshot no coincide de nombre con AdminOrderPublic.delivery_address - se mapea a mano.
    if order.delivery_address_snapshot:
        public.delivery_address = ClientAddressPublic.model_validate(order.delivery_address_snapshot)
    return public


async def list_orders_admin(
    db: AsyncSession,
    *,
    status_filter: str | None,
    dispatch_status: str | None,
    client_email: str | None,
    client_uuid: str | None,
    include_deleted: bool,
    limit: int,
    offset: int,
    has_backorder: bool | None = None,
    zone_review: bool | None = None,
) -> tuple[int, list[AdminOrderPublic]]:
    """A diferencia del resto de order_history_service.py, no esta acotado a un cliente -
    busqueda admin sobre todas las cuentas."""
    from app.models.client import ClientAccount  # import perezoso: evita ciclo import-time con order.py

    # selectinload evita N+1 en _to_admin_order_public (order.awaitable_attrs.client_account).
    query = select(Order).options(selectinload(Order.client_account))
    count_query = select(func.count()).select_from(Order)

    if not include_deleted:
        query = query.where(Order.deleted_at.is_(None))
        count_query = count_query.where(Order.deleted_at.is_(None))
    if status_filter:
        query = query.where(Order.status == status_filter)
        count_query = count_query.where(Order.status == status_filter)
    if dispatch_status:
        query = query.where(Order.dispatch_status == dispatch_status)
        count_query = count_query.where(Order.dispatch_status == dispatch_status)
    if has_backorder is not None:
        # items @> '[{"fulfillment": "BACKORDER"}]': alguna linea va sobre pedido.
        backorder = Order.items.contains([{"fulfillment": "BACKORDER"}])
        condition = backorder if has_backorder else ~backorder
        query = query.where(condition)
        count_query = count_query.where(condition)
    if zone_review is not None:
        # Entregas locales cuya direccion hay que confirmar antes de despachar (ver
        # shipping_rules.local_review_reasons); false = locales sin senales.
        condition = Order.shipping_quote.contains({"zone": "LOCAL", "zoneReview": zone_review})
        query = query.where(condition)
        count_query = count_query.where(condition)
    if client_uuid:
        query = query.join(ClientAccount, Order.client_account_id == ClientAccount.id).where(ClientAccount.uuid == client_uuid)
        count_query = count_query.join(ClientAccount, Order.client_account_id == ClientAccount.id).where(ClientAccount.uuid == client_uuid)
    if client_email:
        query = query.join(ClientAccount, Order.client_account_id == ClientAccount.id).where(ClientAccount.email == client_email.lower())
        count_query = count_query.join(ClientAccount, Order.client_account_id == ClientAccount.id).where(ClientAccount.email == client_email.lower())

    total = await db.scalar(count_query)
    result = await db.execute(query.order_by(Order.created_at.desc()).limit(limit).offset(offset))
    orders = list(result.scalars().all())

    return total or 0, [await _to_admin_order_public(o) for o in orders]


async def get_order_admin(db: AsyncSession, order_uuid: str, *, include_deleted: bool) -> AdminOrderPublic:
    query = select(Order).where(Order.uuid == order_uuid)
    if not include_deleted:
        query = query.where(Order.deleted_at.is_(None))
    order = await db.scalar(query)
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Orden no encontrada.")
    return await _to_admin_order_public(order)


async def accept_order(db: AsyncSession, order_uuid: str, accepted_by: str | None) -> Order:
    """Marca aceptada y avanza dispatch_status a PENDING localmente de inmediato; encola
    SicarSyncOutbox(action="ACCEPT") para que el worker descuente inventario real en
    Sicar X - el unico aviso que este backend le hace a Sicar X en todo el ciclo de vida
    de una orden (ver CLAUDE.md, "SICAR es solo ERP de inventario"). Requiere
    `status == "PAID"`: no tiene sentido descontar inventario de una orden sin cobrar."""
    order = await db.scalar(select(Order).where(Order.uuid == order_uuid, Order.deleted_at.is_(None)))
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Orden no encontrada.")
    if order.accepted_at is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Esta orden ya fue aceptada.")
    if order.status != "PAID":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Solo se pueden aceptar ordenes ya pagadas.")

    order.accepted_at = datetime.now(timezone.utc)
    order.accepted_by = accepted_by
    order.dispatch_status = "PENDING"

    db.add(SicarSyncOutbox(
        order_id=order.id,
        action="ACCEPT",
        cash_register_uuid="",  # no aplica a esta accion, pero la columna es NOT NULL
        status="PENDING",
        next_attempt_at=datetime.now(timezone.utc),
    ))

    await db.commit()
    await db.refresh(order)
    logger.info(f"Orden {order.uuid} aceptada por '{accepted_by}' via /admin (dispatchStatus=PENDING de inmediato); encolado el descuento de inventario en Sicar X.")

    try:
        await order_status_notification_service.notify_order_accepted(order)
    except Exception as e:
        logger.error(f"Fallo inesperado notificando 'orden aceptada' para la orden {order.uuid}: {type(e).__name__}: {e!r}")

    return order


async def cancel_order_admin(db: AsyncSession, order_uuid: str, reason: str, background_tasks: BackgroundTasks) -> tuple[Order, bool]:
    """Cancela una orden como admin - mismo mecanismo local-first que
    `routes/orders.py::cancel_order` (reembolso/cancelación de Mercado Pago si aplica,
    luego `prepare_local_cancellation`), pero sin ownership de cliente (admin puede
    cancelar cualquier orden) y persistiendo `reason` en `Order.cancellation_reason` -
    visible después vía `OrderPublic`/`AdminOrderPublic` y en el webhook `order-cancelled`
    (NULL ahí para cancelaciones del cliente). Devuelve además si la orden ya había sido
    aceptada, para que la ruta reporte si de verdad se encoló un aviso asíncrono a Sicar X."""
    order = await db.scalar(select(Order).where(Order.uuid == order_uuid, Order.deleted_at.is_(None)))
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Orden no encontrada.")
    if order.status == "CANCELLED":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Esta orden ya fue cancelada.")
    # COMPLETE se excluye a proposito: tambien es el estado terminal de pedidos PICKUP.
    if order.dispatch_status == "DISPATCHED":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Esta orden ya fue enviada y no puede cancelarse.")

    was_accepted = order.accepted_at is not None

    # Ver el comentario equivalente en orders.py::cancel_order - misma razon (no revertir
    # un hecho de Mercado Pago ya resuelto si prepare_local_cancellation rechaza despues).
    mp_resolved_here = False

    try:
        if order.mp_payment_id:
            if order.mp_status == "approved":
                mp_refund = await payment_service.refund_payment(order.mp_payment_id)
                order.mp_status = "refunded"
                mp_resolved_here = True
                # Misma razon que en routes/orders.py::cancel_order - Refund es la unica
                # fuente de verdad de cuanto se ha reembolsado. issued_by_admin_id NULL
                # aqui tambien: esto es el reembolso AUTOMATICO de la cancelacion, no un
                # reembolso parcial explicito via POST .../refund (ver refund_order abajo).
                db.add(Refund(
                    order_id=order.id,
                    amount=Decimal(str(mp_refund.get("amount", order.total))),
                    reason="Cancelación de orden (admin)",
                    mp_refund_id=str(mp_refund.get("id")) if mp_refund.get("id") is not None else None,
                    issued_by_admin_id=None,
                ))
            elif order.mp_status in ("pending", "in_process", "authorized"):
                # "authorized" (pago de dos pasos, autorizado sin capturar) se cancela
                # igual que pending/in_process - mismo criterio que routes/orders.py::cancel_order.
                await payment_service.cancel_payment(order.mp_payment_id)
                order.mp_status = "cancelled"
                mp_resolved_here = True

        order.cancellation_reason = reason
        order = await prepare_local_cancellation(db, order)
        await db.commit()
    except HTTPException:
        if mp_resolved_here:
            await db.commit()
        else:
            await db.rollback()
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Error inesperado al cancelar la orden {order_uuid} (admin): {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Ocurrió un error interno al cancelar el pedido.")

    logger.info(f"Orden {order.uuid} cancelada por admin (motivo: {reason!r}). Stock restaurado, sincronizacion con Sicar X encolada." if was_accepted else f"Orden {order.uuid} cancelada por admin (motivo: {reason!r}). Nunca fue aceptada, Sicar X no fue notificado.")

    try:
        await notify_order_cancelled(order, background_tasks)
    except Exception as e:
        logger.error(f"Fallo inesperado (no manejado por notify_order_cancelled) notificando la orden {order.uuid}: {type(e).__name__}: {e!r}")

    return order, was_accepted


async def refund_order(db: AsyncSession, order_uuid: str, amount: float, reason: str, admin: AdminUser) -> Refund:
    """Reembolso parcial (o total, si `amount == order.total - ya_reembolsado`) sobre una
    orden `PAID`. No toca `Order.status` ni `Product.stock`/`reserved` - ver CLAUDE.md,
    "Reembolsos parciales". `amount` ya viene validado > 0 por `RefundCreateRequest`."""
    order = await db.scalar(select(Order).where(Order.uuid == order_uuid, Order.deleted_at.is_(None)))
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Orden no encontrada.")
    if order.status != "PAID" or not order.mp_payment_id:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Solo se pueden reembolsar ordenes pagadas con un pago de Mercado Pago asociado.")

    already_refunded = await db.scalar(select(func.coalesce(func.sum(Refund.amount), 0)).where(Refund.order_id == order.id))
    amount_decimal = Decimal(str(amount))
    remaining = order.total - Decimal(str(already_refunded))
    if amount_decimal > remaining:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"El monto excede lo reembolsable ({remaining} restante de {order.total}).",
        )

    try:
        mp_refund = await payment_service.refund_payment(order.mp_payment_id, amount=amount_decimal)
    except HTTPException:
        raise
    except Exception as e:
        # A diferencia de un rechazo limpio de MP (HTTPException via raise_upstream_error,
        # re-lanzado arriba tal cual), esto es un fallo de red/timeout tras agotar los
        # reintentos de request_with_backoff - no hay forma de saber si MP ya proceso el
        # reembolso o no. Se reporta explicitamente (antes esta funcion no llamaba
        # capture_exception en absoluto) para que no quede invisible fuera de app.log, y se
        # convierte en un 502 claro en vez de dejar la excepcion cruda propagarse.
        error_tracking.capture_exception(
            e,
            order_uuid=order.uuid,
            mp_payment_id=order.mp_payment_id,
            amount=str(amount_decimal),
            admin_email=admin.email,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="No se pudo confirmar el reembolso con Mercado Pago. Verifica el estado del pago antes de reintentar.",
        )

    refund = Refund(
        order_id=order.id,
        amount=amount_decimal,
        reason=reason,
        mp_refund_id=str(mp_refund.get("id")) if mp_refund.get("id") is not None else None,
        issued_by_admin_id=admin.id,
    )
    db.add(refund)
    await db.flush()
    await db.refresh(refund)
    logger.info(f"Reembolso de {amount_decimal} emitido sobre la orden {order.uuid} por {admin.email} (motivo: {reason!r}).")
    return refund


async def list_order_refunds(db: AsyncSession, order_uuid: str, limit: int, offset: int) -> tuple[int, list[Refund]]:
    order = await db.scalar(select(Order.id).where(Order.uuid == order_uuid))
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Orden no encontrada.")

    total = await db.scalar(select(func.count()).select_from(Refund).where(Refund.order_id == order))
    result = await db.execute(
        select(Refund).where(Refund.order_id == order).order_by(Refund.created_at.desc()).limit(limit).offset(offset)
    )
    return total or 0, list(result.scalars().all())


async def list_order_chargebacks(db: AsyncSession, order_uuid: str, limit: int, offset: int) -> tuple[int, list[Chargeback]]:
    """Contracargos ("Compra no reconocida") registrados sobre una orden - detectados por
    finalize_order_payment/chargeback_service.py via el webhook de Mercado Pago, nunca
    emitidos por un admin (a diferencia de refunds, no hay ruta POST equivalente aqui)."""
    order = await db.scalar(select(Order.id).where(Order.uuid == order_uuid))
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Orden no encontrada.")

    total = await db.scalar(select(func.count()).select_from(Chargeback).where(Chargeback.order_id == order))
    result = await db.execute(
        select(Chargeback).where(Chargeback.order_id == order).order_by(Chargeback.created_at.desc()).limit(limit).offset(offset)
    )
    return total or 0, list(result.scalars().all())


async def advance_order_dispatch_status(db: AsyncSession, order_uuid: str, target_status: str) -> Order:
    """Avanza/revierte dispatch_status localmente de inmediato - puramente local, ya no le
    avisa nada a Sicar X (el unico aviso real es el inventario en
    accept_order/prepare_local_cancellation). COMPLETE->DISPATCHED solo aplica a
    DELIVERYMAN (PICKUP ya es terminal en COMPLETE); DISPATCHED->COMPLETE se bloquea si
    ya existe un shipping_label real de envia.com (guia con costo ya pagado, no
    reversible)."""
    order = await db.scalar(select(Order).where(Order.uuid == order_uuid, Order.deleted_at.is_(None)))
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Orden no encontrada.")
    if order.status == "CANCELLED":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Esta orden ya fue cancelada.")

    current = order.dispatch_status
    if target_status not in _LEGAL_DISPATCH_TRANSITIONS.get(current, set()):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Transición de estado no permitida (de '{current}' a '{target_status}').",
        )

    if target_status == "DISPATCHED" and (order.delivery_info or {}).get("deliveryType") != "DELIVERYMAN":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Los pedidos de recolección en tienda no tienen paso de envío.")
    if current == "DISPATCHED" and target_status == "COMPLETE" and order.shipping_label:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No se puede revertir: esta orden ya tiene una guía de envío real generada con envia.com.",
        )

    order.dispatch_status = target_status

    await db.commit()
    await db.refresh(order)
    logger.info(f"Orden {order.uuid}: dispatchStatus '{current}' -> '{target_status}' via /admin.")

    delivery_type = (order.delivery_info or {}).get("deliveryType")
    try:
        if target_status == "COMPLETE" and delivery_type == "PICKUP":
            await order_status_notification_service.notify_order_ready_for_pickup(order)
        elif target_status == "DISPATCHED":
            await order_status_notification_service.notify_order_dispatched(order)
    except Exception as e:
        logger.error(f"Fallo inesperado notificando el cambio de estado de la orden {order.uuid}: {type(e).__name__}: {e!r}")

    return order


async def assign_delivery(db: AsyncSession, order_uuid: str, delivery_company: str) -> Order:
    """Metadato local de mensajeria, texto libre - no llama a ninguna API de paqueteria.
    A diferencia de accept_order/cancel_order_admin/advance_order_dispatch_status, esta
    funcion SI permite reasignar sobre un valor ya existente sin 409 - corregir el nombre
    de la mensajeria es un caso de uso legitimo, a diferencia de "ya se acepto"/"ya se
    cancelo". Lo que si se bloquea es asignar mensajeria a un estado donde no tiene sentido:
    una orden ya cancelada, o un pedido PICKUP (sin paso de envio - mismo criterio que el
    guard de DISPATCHED en advance_order_dispatch_status)."""
    order = await db.scalar(select(Order).where(Order.uuid == order_uuid, Order.deleted_at.is_(None)))
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Orden no encontrada.")
    if order.status == "CANCELLED":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Esta orden ya fue cancelada.")
    if (order.delivery_info or {}).get("deliveryType") != "DELIVERYMAN":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Los pedidos de recolección en tienda no tienen mensajería que asignar.")

    order.delivery_company = delivery_company
    order.delivery_assigned_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(order)
    logger.info(f"Orden {order.uuid} asignada a mensajeria '{delivery_company}' via /admin.")
    return order


async def _get_order_ready_for_shipping(db: AsyncSession, order_uuid: str) -> Order:
    """Lookup + validaciones compartidas por quote_shipping/generate_shipping_label - no
    asume que el frontend ya valido deliveryType/dispatchStatus."""
    order = await db.scalar(select(Order).where(Order.uuid == order_uuid, Order.deleted_at.is_(None)))
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Orden no encontrada.")
    if (order.delivery_info or {}).get("deliveryType") != "DELIVERYMAN":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Esta orden no es de entrega a domicilio.")
    if (order.shipping_quote or {}).get("zone") == "LOCAL":
        # Entrega propia en la cabecera: se despacha con el cambio manual COMPLETE -> DISPATCHED.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Entrega local: no lleva guía de paquetería.")
    if order.dispatch_status != "COMPLETE":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Esta orden todavía no está lista para generar envío (dispatchStatus debe ser COMPLETE).",
        )
    missing = shipping_service.missing_address_fields(order.delivery_address_snapshot)
    if missing:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"La dirección de entrega de esta orden está incompleta para generar un envío (faltan: {', '.join(missing)}).",
        )
    return order


def _shipping_boxes(order: Order, data) -> list[dict]:
    """Cajas para envia.com: las que capturo el admin (una), o si no mando ninguna medida,
    las que se empacaron al cotizar en el checkout. 422 si faltan unas medidas y otras no,
    o si no hay ni medidas ni cotizacion guardada."""
    given = [data.weight, data.length, data.width, data.height]
    if all(v is not None for v in given):
        return [{"weight": data.weight, "length": data.length, "width": data.width, "height": data.height}]
    if any(v is not None for v in given):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Manda las cuatro medidas (weight, length, width, height) o ninguna.")
    packages = (order.shipping_quote or {}).get("packages") or []
    if not packages:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Esta orden no tiene cajas cotizadas en el checkout: captura weight, length, width y height.",
        )
    return [{"weight": p["weightKg"], "length": p["lengthCm"], "width": p["widthCm"], "height": p["heightCm"]} for p in packages]


async def quote_shipping(db: AsyncSession, order_uuid: str, data: ShippingQuoteRequest) -> list[ShippingQuoteOption]:
    """No persiste - se puede llamar repetidamente mientras el admin ajusta peso/medidas.
    `data.origin` (opcional) overridea campos del origen - ver ShippingOriginOverride. Sin
    medidas usa las cajas cotizadas en el checkout (ver _shipping_boxes)."""
    order = await _get_order_ready_for_shipping(db, order_uuid)
    origin_overrides = data.origin.model_dump(exclude_none=True) if data.origin else None
    options = await shipping_service.get_shipping_quote(order, _shipping_boxes(order, data), origin_overrides)
    return [ShippingQuoteOption(**opt) for opt in options]


async def generate_shipping_label(db: AsyncSession, order_uuid: str, data: ShippingGenerateRequest) -> Order:
    """Genera una guia real via envia.com y, si tiene exito, persiste el resultado y avanza
    dispatch_status a DISPATCHED de inmediato - puramente local, Sicar X no se entera."""
    order = await _get_order_ready_for_shipping(db, order_uuid)
    if order.shipping_label:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Esta orden ya tiene una guía de envío generada.")

    origin_overrides = data.origin.model_dump(exclude_none=True) if data.origin else None
    boxes = _shipping_boxes(order, data)
    chosen = order.shipping_quote if (order.shipping_quote or {}).get("status") == "QUOTED" else {}
    carrier = data.carrier or chosen.get("carrier")
    service = data.service or chosen.get("service")
    if not carrier or not service:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Esta orden no tiene una opción de envío elegida en el checkout: manda carrier y service.",
        )
    label = await shipping_service.generate_shipping_label(order, boxes, carrier, service, origin_overrides)

    if chosen.get("carrierPrice") is not None:
        # La tarifa real puede diferir de la cotizada (medidas reales, cambio de tarifa): la
        # diferencia la absorbe la tienda; se deja en el log para dar seguimiento.
        quoted = float(chosen["carrierPrice"])
        actual = float(label.get("totalPrice") or 0)
        if abs(actual - quoted) >= 0.01:
            logger.warning(f"Orden {order.uuid}: la guia costo {actual:.2f} y se cotizo en {quoted:.2f} en el checkout (diferencia {actual - quoted:+.2f}).")

    order.shipping_label = label
    order.dispatch_status = "DISPATCHED"

    await db.commit()
    await db.refresh(order)
    logger.info(f"Guía de envío generada para la orden {order.uuid} (carrier={carrier}, service={service}) via /admin.")

    try:
        await order_status_notification_service.notify_order_dispatched(order)
    except Exception as e:
        logger.error(f"Fallo inesperado notificando 'orden enviada' para la orden {order.uuid}: {type(e).__name__}: {e!r}")

    return order


async def cancel_shipping_label(db: AsyncSession, order_uuid: str, reason: str) -> tuple[Order, dict]:
    """Cancela ante envia.com la guia real ya generada para esta orden y, si tiene exito, en
    una sola transaccion limpia shipping_label y revierte dispatch_status de DISPATCHED a
    COMPLETE - el hecho fisico (el envio real ya no existe) ya ocurrio en el momento en que
    envia.com confirma, mismo principio "Postgres local autoritativo de inmediato" que
    generate_shipping_label. Esto es lo unico que desbloquea /advance-status (que se niega a
    revertir DISPATCHED -> COMPLETE mientras shipping_label siga poblado) y vuelve a dejar la
    orden en el estado que /shipping/quote y /shipping/generate esperan.

    `reason` se persiste (mismo patron que Order.cancellation_reason en cancel_order_admin) -
    no se le notifica al cliente, es auditoria interna."""
    order = await db.scalar(select(Order).where(Order.uuid == order_uuid, Order.deleted_at.is_(None)))
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Orden no encontrada.")
    if not order.shipping_label:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Esta orden no tiene una guía de envío para cancelar.")

    carrier = order.shipping_label.get("carrier")
    tracking_number = order.shipping_label.get("trackingNumber")
    refund = await shipping_service.cancel_shipping_label(order, carrier, tracking_number)

    order.shipping_label = None
    order.dispatch_status = "COMPLETE"
    order.shipping_cancellation_reason = reason
    order.shipping_label_cancelled_at = datetime.now(timezone.utc)

    await db.commit()
    await db.refresh(order)
    logger.info(f"Guía de envío cancelada para la orden {order.uuid} (reason={reason!r}) via /admin.")

    return order, refund
