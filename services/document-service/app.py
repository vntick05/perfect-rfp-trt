import io
import json
import os
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import httpx
import psycopg
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse
from minio import Minio
from minio.error import S3Error
from redis import Redis


DOCUMENT_SERVICE_PORT = int(os.environ.get("DOCUMENT_SERVICE_PORT", "8081"))
POSTGRES_HOST = os.environ.get("POSTGRES_HOST", "postgres")
POSTGRES_PORT = int(os.environ.get("POSTGRES_PORT", "5432"))
POSTGRES_DB = os.environ["POSTGRES_DB"]
POSTGRES_USER = os.environ["POSTGRES_USER"]
POSTGRES_PASSWORD = os.environ["POSTGRES_PASSWORD"]
REDIS_URL = os.environ.get("REDIS_URL", "redis://redis:6379/0")
MINIO_ENDPOINT = os.environ.get("MINIO_ENDPOINT", "minio:9000")
MINIO_ACCESS_KEY = os.environ["MINIO_ACCESS_KEY"]
MINIO_SECRET_KEY = os.environ["MINIO_SECRET_KEY"]
MINIO_BUCKET_RAW = os.environ.get("MINIO_BUCKET_RAW", "raw")
MINIO_BUCKET_PARSED = os.environ.get("MINIO_BUCKET_PARSED", "parsed")
TIKA_BASE_URL = os.environ.get("TIKA_BASE_URL", "http://tika:9998").rstrip("/")


app = FastAPI(title="Perfect RFP Document Service", version="0.1.0")


def postgres_dsn() -> str:
    return (
        f"host={POSTGRES_HOST} port={POSTGRES_PORT} dbname={POSTGRES_DB} "
        f"user={POSTGRES_USER} password={POSTGRES_PASSWORD}"
    )


def get_minio_client() -> Minio:
    return Minio(
        MINIO_ENDPOINT,
        access_key=MINIO_ACCESS_KEY,
        secret_key=MINIO_SECRET_KEY,
        secure=False,
    )


def get_redis_client() -> Redis:
    return Redis.from_url(REDIS_URL, decode_responses=True)


def ensure_schema() -> None:
    ddl = """
    CREATE TABLE IF NOT EXISTS documents (
      id TEXT PRIMARY KEY,
      project_id TEXT NOT NULL,
      filename TEXT NOT NULL,
      content_type TEXT,
      size_bytes BIGINT NOT NULL,
      raw_object_key TEXT NOT NULL,
      parsed_object_key TEXT NOT NULL,
      extraction_status TEXT NOT NULL,
      extracted_text TEXT,
      created_at TIMESTAMPTZ NOT NULL,
      updated_at TIMESTAMPTZ NOT NULL
    );
    """
    with closing(psycopg.connect(postgres_dsn())) as conn:
      with conn.cursor() as cur:
          cur.execute(ddl)
      conn.commit()


@app.on_event("startup")
def startup() -> None:
    ensure_schema()


@app.get("/healthz")
def healthz() -> JSONResponse:
    checks: dict[str, str] = {}

    try:
        with closing(psycopg.connect(postgres_dsn())) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        checks["postgres"] = "ok"
    except Exception as exc:
        checks["postgres"] = f"error: {exc}"

    try:
        client = get_redis_client()
        client.ping()
        checks["redis"] = "ok"
    except Exception as exc:
        checks["redis"] = f"error: {exc}"

    try:
        client = get_minio_client()
        client.bucket_exists(MINIO_BUCKET_RAW)
        checks["minio"] = "ok"
    except Exception as exc:
        checks["minio"] = f"error: {exc}"

    try:
        response = httpx.get(f"{TIKA_BASE_URL}/tika", timeout=10.0)
        response.raise_for_status()
        checks["tika"] = "ok"
    except Exception as exc:
        checks["tika"] = f"error: {exc}"

    ok = all(value == "ok" for value in checks.values())
    return JSONResponse(status_code=200 if ok else 503, content={"status": "ok" if ok else "degraded", "checks": checks})


async def extract_text_with_tika(filename: str, content: bytes, content_type: str | None) -> str:
    headers = {
        "Accept": "text/plain",
        "Content-Disposition": f'attachment; filename="{filename}"',
    }
    if content_type:
        headers["Content-Type"] = content_type
    async with httpx.AsyncClient(timeout=120.0) as client:
        response = await client.put(f"{TIKA_BASE_URL}/tika", content=content, headers=headers)
    response.raise_for_status()
    return response.text


def insert_document(
    document_id: str,
    project_id: str,
    filename: str,
    content_type: str | None,
    size_bytes: int,
    raw_object_key: str,
    parsed_object_key: str,
    extracted_text: str,
) -> None:
    now = datetime.now(timezone.utc)
    sql = """
    INSERT INTO documents (
      id, project_id, filename, content_type, size_bytes,
      raw_object_key, parsed_object_key, extraction_status,
      extracted_text, created_at, updated_at
    ) VALUES (
      %(id)s, %(project_id)s, %(filename)s, %(content_type)s, %(size_bytes)s,
      %(raw_object_key)s, %(parsed_object_key)s, %(extraction_status)s,
      %(extracted_text)s, %(created_at)s, %(updated_at)s
    )
    """
    with closing(psycopg.connect(postgres_dsn())) as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql,
                {
                    "id": document_id,
                    "project_id": project_id,
                    "filename": filename,
                    "content_type": content_type,
                    "size_bytes": size_bytes,
                    "raw_object_key": raw_object_key,
                    "parsed_object_key": parsed_object_key,
                    "extraction_status": "extracted",
                    "extracted_text": extracted_text,
                    "created_at": now,
                    "updated_at": now,
                },
            )
        conn.commit()


def publish_event(document_id: str, project_id: str, raw_object_key: str, parsed_object_key: str) -> None:
    payload = {
        "event": "document.extracted",
        "document_id": document_id,
        "project_id": project_id,
        "raw_object_key": raw_object_key,
        "parsed_object_key": parsed_object_key,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    client = get_redis_client()
    client.lpush("perfect-rfp:document-events", json.dumps(payload))


@app.post("/v1/documents/upload")
async def upload_document(
    project_id: str = Form(...),
    file: UploadFile = File(...),
) -> JSONResponse:
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")

    document_id = str(uuid.uuid4())
    filename = file.filename or f"{document_id}.bin"
    suffix = Path(filename).suffix
    raw_object_key = f"{project_id}/{document_id}/original{suffix}"
    parsed_object_key = f"{project_id}/{document_id}/text.txt"

    minio_client = get_minio_client()
    try:
        minio_client.put_object(
            MINIO_BUCKET_RAW,
            raw_object_key,
            io.BytesIO(content),
            length=len(content),
            content_type=file.content_type or "application/octet-stream",
        )
    except S3Error as exc:
        raise HTTPException(status_code=502, detail=f"MinIO upload failed: {exc}") from exc

    try:
        extracted_text = await extract_text_with_tika(filename, content, file.content_type)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Tika extraction failed: {exc}") from exc

    try:
        minio_client.put_object(
            MINIO_BUCKET_PARSED,
            parsed_object_key,
            io.BytesIO(extracted_text.encode("utf-8")),
            length=len(extracted_text.encode("utf-8")),
            content_type="text/plain; charset=utf-8",
        )
        insert_document(
            document_id=document_id,
            project_id=project_id,
            filename=filename,
            content_type=file.content_type,
            size_bytes=len(content),
            raw_object_key=raw_object_key,
            parsed_object_key=parsed_object_key,
            extracted_text=extracted_text,
        )
        publish_event(document_id, project_id, raw_object_key, parsed_object_key)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Document persistence failed: {exc}") from exc

    return JSONResponse(
        {
            "document_id": document_id,
            "project_id": project_id,
            "filename": filename,
            "raw_object_key": raw_object_key,
            "parsed_object_key": parsed_object_key,
            "extracted_text_chars": len(extracted_text),
            "status": "extracted",
            "service": "document-service",
            "runtime": "document-pipeline",
            "port": DOCUMENT_SERVICE_PORT,
        }
    )
