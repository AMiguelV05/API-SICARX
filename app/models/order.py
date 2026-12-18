import uuid
from sqlalchemy import Column, Integer, String, Text, Numeric, JSON, DateTime, ForeignKey, Index, UniqueConstraint, CheckConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship
from app.core.database import Base

class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        # Toda orden tiene alguna identidad (cuenta o invitado) - ver checkout de invitado.
        CheckConstraint("client_account_id IS NOT NULL OR guest_email IS NOT NULL", name="ck_orders_has_identity"),
        # Respalda GET /admin/dashboard/summary|top-products|top-categories, que filtran
        # exactamente esta combinacion - declarado aqui tambien para que autogenerate no lo
        # marque para eliminar (mismo patron que ix_products_available_stock).
        Index(
            "ix_orders_paid_created_at", "created_at",
            postgresql_where=text("status = 'PAID' AND deleted_at IS NULL"),
        ),
        # Respalda abandoned_order_worker.py, que busca exactamente esta combinacion cada
        # 5 minutos
        Index(
            "ix_orders_to_pay_abandoned_created_at", "created_at",
            postgresql_where=text("status = 'TO_PAY' AND deleted_at IS NULL AND mp_payment_id IS NULL"),
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    uuid = Column(String, unique=True, index=True, nullable=False, default=lambda: str(uuid.uuid4()))

    # Sin ondelete=CASCADE (a diferencia de ClientAddress): orden es registro financiero, no debe borrarse en cascada.
    # Nullable: una orden de invitado (sin cuenta) no tiene client_account_id - ver guest_email.
    client_account_id = Column(
        Integer, ForeignKey("client_accounts.id"), nullable=True, index=True
    )
    # Unica identidad de un checkout de invitado (client_account_id IS NULL) - siempre
    # minuscula (misma convencion de lowercase que ClientAccount.email en todo el codigo).
    # Sirve para: probar propiedad al hacer /pay, /cancel, DELETE y el status de invitado
    # (junto con sicar_order_id/uuid), y para la vinculacion retroactiva por email cuando la
    # cuenta creada despues se verifica (ver client_service.link_guest_orders_by_email).
    guest_email = Column(String, nullable=True, index=True)

    # Identificador publico, generado localmente (uuid4()) - nombre historico de cuando venia de Sicar X; se conserva por el contrato de URL con el frontend.
    sicar_order_id = Column(String, unique=True, index=True, nullable=False)
    # Sin uso real (ya no hay documento Sicar X del que salga un folio) - se conserva por seguir expuesta en el contrato publico.
    serie_folio = Column(String, nullable=True)

    # PAID: pagado; TO_PAY: creada, pago pendiente/en proceso; CANCELLED: rechazado o cancelado manualmente.
    status = Column(String, nullable=False, default="TO_PAY")

    # Estado de cumplimiento segun Sicar X (dispatchStatus) - dimension separada de `status` (pago/cancelacion local).
    dispatch_status = Column(String, nullable=True)

    branch_id = Column(Integer, nullable=True)
    total = Column(Numeric(10, 2), nullable=False)
    # Numeric(12,3), no (10,2): igual que Product.stock/reserved/sales_count, para no
    # redondear silenciosamente la cantidad de una linea a granel (p. ej. 1.005 kg).
    total_quantity = Column(Numeric(12, 3), nullable=False)

    # Costo de envio cobrado al cliente (ya con margen), incluido en `total` y por lo tanto en
    # el cobro de Mercado Pago. NULL = sin costo: PICKUP, pedidos anteriores, o envio que el
    # admin cotiza a mano (ver shipping_quote["status"] == "MANUAL"). Sicar X no lo conoce.
    delivery_cost = Column(Numeric(10, 2), nullable=True)
    # Foto de la opcion de envio elegida en el checkout (shipping_quote_service.resolve_for_order):
    # {quoteUuid, status: QUOTED|MANUAL, reason, optionId, carrier, service, serviceDescription,
    # deliveryEstimate, estimatedDeliveryDate, carrierPrice, price, currency, packages}. NULL en PICKUP y pedidos previos.
    shipping_quote = Column(JSONB, nullable=True)

    # Snapshot al crear la orden (mismo shape de build_order_payload); items agrega imageUrl por linea, no enviado a Sicar X.
    delivery_info = Column(JSON, nullable=False)
    # JSONB (no JSON): dashboard_service.get_top_products/get_top_categories agregan sobre
    # esta columna via jsonb_array_elements - nativamente jsonb evita que Postgres tenga que
    # re-parsear el texto JSON de cada fila a jsonb en cada llamada al dashboard. delivery_info
    # se queda JSON, sigue sin que nada consulte dentro de el.
    items = Column(JSONB, nullable=False)

    # Foto fija (ClientAddressPublic) de la direccion al crear la orden, solo DELIVERYMAN - evita usar una direccion editada despues.
    delivery_address_snapshot = Column(JSON, nullable=True)

    # Aceptacion de Terminos y Condiciones en un checkout de invitado (sin cuenta, ver
    # guest_email) - la unica identidad de un invitado es la orden misma, asi que se guarda
    # aqui en vez de en ClientAccount. Opcional: NULL si el frontend no lo mando.
    terms_accepted_at = Column(DateTime(timezone=True), nullable=True)
    terms_accepted_version = Column(String, nullable=True)

    # Guia de envio via envia.com; None hasta generarse, sin regeneracion (409 si ya existe).
    shipping_label = Column(JSON, nullable=True)

    # Auditoria de POST /admin/orders/{uuid}/shipping/cancel - mismo patron que cancellation_reason
    # (texto libre, no hay modelo de usuarios admin). NULL si nunca se cancelo una guia en esta orden;
    # no se sobrescriben si se genera y cancela una guia mas de una vez, solo reflejan la ultima vez.
    shipping_cancellation_reason = Column(Text, nullable=True)
    shipping_label_cancelled_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=True, onupdate=func.now())

    # Soft-delete: el worker necesita que la fila siga existiendo para reintentar la cancelacion en Sicar X; se filtra en consultas de cliente.
    deleted_at = Column(DateTime(timezone=True), nullable=True)

    # Datos del pago con Mercado Pago; nulos hasta el primer intento de cobro.
    mp_payment_id = Column(String, unique=True, index=True, nullable=True)  # id de la order de MP (ORD...)
    mp_status = Column(String, nullable=True)  # approved/pending/in_process/rejected/cancelled/refunded (ver payment_service._order_as_payment)
    mp_status_detail = Column(String, nullable=True)
    mp_payment_method_id = Column(String, nullable=True)  # visa/oxxo/...
    mp_ticket_url = Column(String, nullable=True)  # ticket_url de la transaccion (p. ej. ficha OXXO)

    # Aceptacion admin; accepted_by es texto libre (no hay modelo de usuarios admin). Independiente de dispatch_status.
    accepted_at = Column(DateTime(timezone=True), nullable=True)
    accepted_by = Column(String, nullable=True)

    # Metadato local de mensajeria, texto libre - sin llamada a ninguna API de paqueteria.
    delivery_company = Column(String, nullable=True)
    delivery_assigned_at = Column(DateTime(timezone=True), nullable=True)

    # Motivo de cancelacion cuando un admin cancela la orden (POST /admin/orders/{uuid}/cancel).
    # NULL para cancelaciones del cliente (POST /orders/{id}/cancel, DELETE, pago rechazado).
    cancellation_reason = Column(Text, nullable=True)

    # Poblado una sola vez al detectar el primer contracargo ("Compra no reconocida") sobre
    # esta orden - nunca se vuelve a limpiar despues de resolverse (marcador historico,
    # misma filosofia que el resto de columnas de timestamp de este modelo). No cambia
    # `status` (se queda PAID) - ver Chargeback y CLAUDE.md, "Contracargos de Mercado Pago".
    disputed_at = Column(DateTime(timezone=True), nullable=True)

    # Cupon aplicado, si hubo uno - ver CouponRedemption para el ciclo de vida del uso.
    # coupon_code es una foto fija del texto usado (el Coupon puede editarse/borrarse despues).
    # subtotal es el total ANTES del descuento; NULL en ordenes historicas (tratar como == total).
    coupon_id = Column(Integer, ForeignKey("coupons.id"), nullable=True, index=True)
    coupon_code = Column(String, nullable=True)
    discount_amount = Column(Numeric(10, 2), nullable=True)
    subtotal = Column(Numeric(10, 2), nullable=True)

    client_account = relationship("ClientAccount", back_populates="orders")


class OrderIdempotencyKey(Base):
    """Soporte de idempotencia para POST /orders: evita duplicar la orden en un reintento/doble-submit."""
    __tablename__ = "order_idempotency_keys"
    __table_args__ = (
        UniqueConstraint("client_account_id", "idempotency_key", name="ux_order_idempotency_client_key"),
        # Camino de invitado: client_account_id siempre NULL ahi, y Postgres trata NULL !=
        # NULL en un unique constraint normal, asi que la restriccion de arriba nunca
        # detectaria una colision entre invitados - este indice parcial la reemplaza para ese caso.
        Index(
            "ux_order_idempotency_guest_key", "guest_email", "idempotency_key",
            unique=True, postgresql_where=text("client_account_id IS NULL"),
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    # Nullable: un reclamo de invitado no tiene cuenta - ver guest_email y el indice parcial arriba.
    client_account_id = Column(Integer, ForeignKey("client_accounts.id"), nullable=True, index=True)
    guest_email = Column(String, nullable=True)
    idempotency_key = Column(String, nullable=False)
    # NULL mientras la orden se sigue creando o si un intento previo se abandono a medio camino.
    order_uuid = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class SicarSyncOutbox(Base):
    """Cola de sincronizacion asincrona hacia Sicar X (drenada con reintentos por
    sicar_sync_worker.py) para que un Sicar X caido nunca bloquee una cancelacion/aceptacion
    local. `status` incluye IN_PROGRESS para soltar el lock antes de la llamada HTTP; una
    fila IN_PROGRESS vieja (worker caido a medio proceso) vuelve a ser reclamable."""
    __tablename__ = "sicar_sync_outbox"
    __table_args__ = (
        Index("ix_sicar_sync_outbox_order_id", "order_id"),
        Index("ix_sicar_sync_outbox_status_next_attempt_at", "status", "next_attempt_at"),
        Index(
            "ix_sicar_sync_outbox_one_pending_per_order_action",
            "order_id", "action",
            unique=True,
            postgresql_where=text("status in ('PENDING', 'IN_PROGRESS')"),
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    order_id = Column(Integer, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False)
    action = Column(String, nullable=False)  # "CANCEL"/"ACCEPT" hoy
    cash_register_uuid = Column(String, nullable=False)
    status = Column(String, nullable=False, default="PENDING")  # PENDING/IN_PROGRESS/SUCCEEDED/FAILED
    attempts = Column(Integer, nullable=False, default=0)
    last_error = Column(String, nullable=True)
    # product_uuid ya aplicados con exito contra Sicar X en un intento previo de esta misma
    # fila - permite que un reintento tras fallo parcial (item 3 de 5 fallo) solo reprocese
    # los items que faltan, en vez de volver a aplicar TODOS los items (lo que doble-ajustaria
    # el stock real de los que ya tuvieron exito). Ver sicar_stock_service.apply_order_stock_delta
    # y sicar_sync_worker.py::_process_claimed_row. Reasignado completo (nunca mutado
    # in-place) en cada intento, mismo patron que Cart.items.
    completed_uuids = Column(JSON, nullable=False, default=list, server_default="[]")
    next_attempt_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=True, onupdate=func.now())
