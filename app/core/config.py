from decimal import Decimal
from typing import Optional
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    DATABASE_URL: str
    X_API_KEY: str
    SICAR_ADMIN_EMAIL: str
    SICAR_ADMIN_PASSWORD: str
    SICAR_TOKEN: str
    SICAR_PRICE_LIST_ID: str
    CASH_REGISTER_UUID: str
    CLIENT_JWT_SECRET: str
    # Secreto anterior tras una rotacion. Solo se acepta para los tokens de baja de los correos
    # (sin exp, ya enviados), nunca para sesiones ni verificacion: ver decode_unsubscribe_token.
    CLIENT_JWT_SECRET_PREVIOUS: Optional[str] = None
    CLIENT_JWT_EXPIRE_MINUTES: int = 10080  # 7 dias
    ENVIRONMENT: str = "production"  # "development" habilita cookies validas sobre HTTP local

    # Pool de conexiones de cada proceso (ver database.py). Cada conexion ociosa es un backend
    # de Postgres que ocupa RAM facturada; en Railway el worker usa uno mas chico que api.
    DB_POOL_SIZE: int = 5
    DB_MAX_OVERFLOW: int = 5

    # Minutos que una orden TO_PAY sin ningun intento de pago (mp_payment_id IS NULL) puede
    # quedar reservando stock localmente antes de que abandoned_order_worker.py la cancele automaticamente
    ABANDONED_ORDER_TIMEOUT_MINUTES: int = 30

    MP_ACCESS_TOKEN: str
    MP_WEBHOOK_SECRET: str  # valida x-signature en las notificaciones entrantes
    FRONTEND_BASE_URL: str  # dominio real del frontend

    # Webhook saliente hacia el frontend (correo de confirmacion de pedido via Resend en el frontend)
    FRONTEND_WEBHOOK_SECRET: str

    # Secreto servidor-a-servidor con el que el frontend se identifica (header X-Frontend-Auth) para
    # que el rate limit se cuente por visitante (X-Client-IP) y no por la IP de salida del propio
    # frontend - ver core/rate_limit.py. Opcional: sin el, el rate limit se comporta como antes.
    FRONTEND_PROXY_SECRET: Optional[str] = None

    GOOGLE_CLIENT_ID: str

    # Webhook saliente hacia el dashboard admin (order-cancelled/sicar-sync-failed). Optional,
    # a diferencia del resto de variables de este archivo: sin dashboard real todavia,
    # admin_notification_service simplemente no-opea (loggea INFO) si falta.
    ADMIN_DASHBOARD_BASE_URL: Optional[str] = None
    ADMIN_WEBHOOK_SECRET: Optional[str] = None

    # Reporte de errores via Sentry (ver error_tracking.py). Opcional, mismo trato que
    # ADMIN_DASHBOARD_BASE_URL - sin DSN, capture_exception/capture_message siguen
    # comportandose exactamente como antes (solo loggean), sin fallar al importar.
    SENTRY_DSN: Optional[str] = None

    # Motor de busqueda Typesense (ver CLAUDE.md, "Busqueda con Typesense"). Opcionales, mismo
    # trato que SENTRY_DSN: si falta cualquiera de los dos, POST /search y /search/suggest
    # usan la busqueda de Postgres de siempre y el worker de indexado no hace nada - asi un
    # entorno local/de pruebas sin Typesense arranca limpio. En Railway van en AMBOS servicios
    # (api consulta, worker indexa).
    TYPESENSE_URL: Optional[str] = None  # p. ej. http://typesense.railway.internal:8108
    TYPESENSE_API_KEY: Optional[str] = None

    # Webservice B2B de Grupo URREA (disponibilidad e informacion de producto, ver
    # urrea_client.py). Opcionales, mismo trato que TYPESENSE_*: sin usuario/password la
    # integracion no hace nada (ni el worker ni la API llaman a URREA). Las credenciales
    # viajan en el body JSON de cada peticion - nunca loggear ese body.
    URREA_WS_URL: str = "https://www.urreanet.com/urreanetnuevo/wsInformacionProducto.php"
    URREA_USER: Optional[str] = None
    URREA_PASSWORD: Optional[str] = None
    # Prefijo del sku en Sicar X para productos de URREA (sku = prefijo + codigo de URREA).
    URREA_SKU_PREFIX: str = "U"
    # Venta sobre pedido cuando el stock local no alcanza y URREA reporta "Disponible".
    URREA_BACKORDER_ENABLED: bool = False
    URREA_BACKORDER_LEAD_DAYS: int = 5

    @property
    def urrea_backorder_active(self) -> bool:
        """Venta sobre pedido encendida y con credenciales de URREA para confirmarla."""
        return bool(self.URREA_BACKORDER_ENABLED and self.URREA_USER and self.URREA_PASSWORD)

    # Bucket R2 publico para archivos del sitio (imagenes de banners, ver r2_storage.py).
    # Distinto del bucket de backups y con un token limitado a este bucket. Opcionales: sin
    # ellas la subida de imagenes responde 503 y el worker no limpia huerfanas; lo demas
    # funciona. En Railway van en AMBOS servicios (api sube, worker limpia).
    MEDIA_R2_ACCOUNT_ID: Optional[str] = None
    MEDIA_R2_ACCESS_KEY_ID: Optional[str] = None
    MEDIA_R2_SECRET_ACCESS_KEY: Optional[str] = None
    MEDIA_R2_BUCKET: Optional[str] = None
    # Dominio propio conectado al bucket, p. ej. https://media.ejemplo.com (r2.dev tiene
    # limite de tasa, no es para produccion).
    MEDIA_PUBLIC_BASE_URL: Optional[str] = None

    # Firma los JWT de sesion de AdminUser (login admin, ver security.py::get_current_admin).
    # Dominio de firma separado de CLIENT_JWT_SECRET a proposito - distinto radio de
    # impacto si alguno de los dos se filtra. Reemplaza al antiguo ADMIN_API_KEY
    # (X-Admin-Key compartido) - ver CLAUDE.md, "Admin RBAC y auditoria".
    ADMIN_JWT_SECRET: str

    # Guias de envio con envia.com (ver shipping_service.py). Requeridas en AMBOS servicios
    # de Railway (api y worker) aunque solo api las use - pydantic-settings falla al importar
    # si falta cualquiera en cualquiera de los dos procesos.
    ENVIA_API_TOKEN: str  # Bearer token de la API de envios de envia.com (distinta de su API de Geocodes, que el frontend llama directo sin llave)
    # Sandbox/produccion usan dominios y tokens separados (api-test. vs api.envia.com) - un
    # token de un ambiente da 401 contra el dominio del otro. "sandbox" porque el token hoy
    # configurado es de sandbox; no cambiar hasta tener un token real de produccion.
    ENVIA_ENVIRONMENT: str = "sandbox"  # "sandbox" o "production"
    # Sin prefijo ENVIA_ORIGIN_: shipping_service.py reusa el mismo valor para origin y
    # destination (negocio exclusivo de Mexico en ambos lados).
    ENVIA_COUNTRY: str = "MX"  # ISO 3166-1 alpha-2 (envia.com lo exige asi, a diferencia de Sicar X, que usa alpha-3 "MEX")
    ENVIA_PHONE_CODE: str = "+52"
    ENVIA_ORIGIN_NAME: str
    ENVIA_ORIGIN_COMPANY: str  # razon social de la tienda para el campo "company" del origen (envia.com); el destino nunca lleva company, ver shipping_service._destination_address
    ENVIA_ORIGIN_PHONE: str
    ENVIA_ORIGIN_EMAIL: str
    ENVIA_ORIGIN_STREET: str
    ENVIA_ORIGIN_NUMBER: str
    ENVIA_ORIGIN_DISTRICT: str
    ENVIA_ORIGIN_CITY: str
    ENVIA_ORIGIN_STATE: str  # codigo corto de estado (2-3 caracteres, p. ej. "NL"), NO el nombre completo - envia.com lo exige asi, ver shipping_service._origin_address
    ENVIA_ORIGIN_ZIP_CODE: str
    # Opcional (envia.com no lo exige) - referencia de ubicacion para el origen, p. ej.
    # "Local 3, junto a la ferreteria". None si no se configura.
    ENVIA_ORIGIN_REFERENCE: Optional[str] = None

    # Cotizacion y cobro de envio en el checkout (ver shipping_quote_service.py). Todas
    # opcionales: el worker arranca sin ellas.
    # Apagada = POST /orders se comporta como antes (envio sin costo, no exige cotizacion),
    # aunque POST /shipping/quotes ya responda. Encenderla cuando el frontend mande `shipping`.
    SHIPPING_CHECKOUT_ENABLED: bool = False
    # Precio cobrado = tarifa de envia.com * (1 + %/100) + fijo, redondeado a centavos.
    SHIPPING_MARGIN_PERCENT: Decimal = Decimal("0")
    SHIPPING_MARGIN_FIXED_MXN: Decimal = Decimal("0")
    # Paqueterias a consultar en el checkout, separadas por coma (nombres de envia.com, p. ej.
    # "fedex,dhl,estafeta"). Vacio = todas las del catalogo (~24 llamadas por cotizacion).
    SHIPPING_QUOTE_CARRIERS: str = ""
    # Envio gratis por zona (ver shipping_rules.py). LOCAL = CP en la lista Y ciudad igual
    # (normalizada); todo lo demas es NATIONAL. Base del umbral = subtotal - cupon.
    SHIPPING_LOCAL_ZIP_CODES: str = "48970,48972,48974"  # cabecera de Cihuatlan (catalogo de geocodes.envia.com)
    SHIPPING_LOCAL_CITY: str = "Cihuatlán"
    SHIPPING_LOCAL_FEE_MXN: Decimal = Decimal("30")
    SHIPPING_LOCAL_FREE_FROM_MXN: Decimal = Decimal("300")
    SHIPPING_NATIONAL_FREE_FROM_MXN: Decimal = Decimal("1500")
    # Foraneo >= umbral: gratis la mas rapida de las opciones que cuestan <= este % de la base
    # (si ninguna, la mas barata).
    SHIPPING_FREE_MAX_ORDER_PCT: Decimal = Decimal("10")
    # Senales para revisar un pedido LOCAL antes de despachar (no rechazan nada): coordenadas
    # a mas de SHIPPING_LOCAL_RADIUS_KM del centro, o colonia fuera de la lista (catalogo de
    # geocodes.envia.com para 48970/48972/48974, mas "Centro"). Comparacion normalizada.
    SHIPPING_LOCAL_CENTER_LAT: float = 19.244391
    SHIPPING_LOCAL_CENTER_LNG: float = -104.570807
    SHIPPING_LOCAL_RADIUS_KM: float = 4.0
    SHIPPING_LOCAL_NEIGHBORHOODS: str = (
        "Centro,Cihuatlán Centro,Casimiro Castillo,Costalegre,El Barrito,El Brasil,Loma Bonita,"
        "Santa Cecilia,Villa de las Flores,Educadores de México,Miguel Hidalgo,Nuevo"
    )

    model_config = SettingsConfigDict(env_file=".env")

settings = Settings()