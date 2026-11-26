"""Cliente minimo de Cloudflare R2 (API compatible con S3) para archivos publicos del sitio,
hoy solo las imagenes de banners - ver banner_image_service.py.

httpx plano con firma AWS Signature V4 hecha a mano (sin SDK, regla del proyecto). Bucket
distinto del de backups y credenciales propias (MEDIA_R2_*), limitadas a ese bucket. Los
archivos se sirven desde MEDIA_PUBLIC_BASE_URL (dominio propio conectado al bucket), nunca a
traves de esta API."""
import hashlib
import hmac
import logging
from datetime import datetime, timezone
from urllib.parse import quote

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)

REGION = "auto"
SERVICE = "s3"
TIMEOUT = httpx.Timeout(20.0, connect=5.0)


class StorageError(Exception):
    """Fallo de red o respuesta inesperada de R2."""


def is_configured() -> bool:
    return bool(
        settings.MEDIA_R2_ACCOUNT_ID and settings.MEDIA_R2_ACCESS_KEY_ID and settings.MEDIA_R2_SECRET_ACCESS_KEY
        and settings.MEDIA_R2_BUCKET and settings.MEDIA_PUBLIC_BASE_URL
    )


def public_url(key: str) -> str:
    base = (settings.MEDIA_PUBLIC_BASE_URL or "").rstrip("/")
    return f"{base}/{key}"


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def sign_v4(
    *,
    method: str,
    host: str,
    path: str,
    headers: dict[str, str],
    payload_hash: str,
    access_key: str,
    secret_key: str,
    region: str,
    service: str,
    amz_date: str,
    query: str = "",
) -> str:
    """Devuelve el valor del encabezado Authorization (AWS SigV4). `headers` debe incluir
    x-amz-date y x-amz-content-sha256; todos se firman, mas `host`. `path` ya codificado."""
    signed = {k.lower(): " ".join(str(v).strip().split()) for k, v in headers.items()}
    signed["host"] = host
    names = sorted(signed)
    canonical_headers = "".join(f"{n}:{signed[n]}\n" for n in names)
    signed_headers = ";".join(names)
    canonical_request = "\n".join([method, path, query, canonical_headers, signed_headers, payload_hash])

    date = amz_date[:8]
    scope = f"{date}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical_request.encode()).hexdigest(),
    ])
    k_signing = _hmac(_hmac(_hmac(_hmac(f"AWS4{secret_key}".encode(), date), region), service), "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode(), hashlib.sha256).hexdigest()
    return f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, SignedHeaders={signed_headers}, Signature={signature}"


async def _request(method: str, key: str, body: bytes = b"", extra_headers: dict[str, str] | None = None) -> httpx.Response:
    if not is_configured():
        raise StorageError("R2 no esta configurado (MEDIA_R2_* / MEDIA_PUBLIC_BASE_URL).")
    host = f"{settings.MEDIA_R2_ACCOUNT_ID}.r2.cloudflarestorage.com"
    path = "/" + quote(f"{settings.MEDIA_R2_BUCKET}/{key}", safe="/-_.~")
    payload_hash = hashlib.sha256(body).hexdigest()
    amz_date = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    headers = {**(extra_headers or {}), "x-amz-content-sha256": payload_hash, "x-amz-date": amz_date}
    headers["Authorization"] = sign_v4(
        method=method, host=host, path=path, headers=headers, payload_hash=payload_hash,
        access_key=settings.MEDIA_R2_ACCESS_KEY_ID, secret_key=settings.MEDIA_R2_SECRET_ACCESS_KEY,
        region=REGION, service=SERVICE, amz_date=amz_date,
    )
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            return await client.request(method, f"https://{host}{path}", content=body, headers=headers)
    except httpx.HTTPError as e:
        raise StorageError(f"Error de red con R2 ({method} {key}): {e!r}") from e


async def put_object(key: str, body: bytes, content_type: str, cache_control: str) -> None:
    response = await _request("PUT", key, body, {"content-type": content_type, "cache-control": cache_control})
    if response.status_code != 200:
        raise StorageError(f"R2 respondio {response.status_code} al subir {key}: {response.text[:300]}")


async def delete_object(key: str) -> None:
    """Idempotente: un objeto que ya no existe cuenta como borrado."""
    response = await _request("DELETE", key)
    if response.status_code not in (200, 204, 404):
        raise StorageError(f"R2 respondio {response.status_code} al borrar {key}: {response.text[:300]}")
