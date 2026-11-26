from fastapi import HTTPException, UploadFile, status

_READ_CHUNK_SIZE = 1024 * 1024  # 1 MB


async def read_upload_bounded(file: UploadFile, max_bytes: int, status_code: int = status.HTTP_400_BAD_REQUEST) -> bytes:
    """Lee el archivo en chunks, abortando en cuanto se excede max_bytes, en vez de
    bufferear el body entero en memoria antes de siquiera revisar el tamano: un archivo
    gigante nunca llega a estar completo en memoria. Compartido por la importacion masiva
    (400) y la subida de imagenes de banners (413)."""
    chunks = []
    total = 0
    while True:
        chunk = await file.read(_READ_CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=status_code,
                detail=f"Archivo demasiado grande (limite {max_bytes // (1024 * 1024)} MB).",
            )
        chunks.append(chunk)
    return b"".join(chunks)
