import os

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse


TRTLLM_BASE_URL = os.environ.get("TRTLLM_BASE_URL", "http://127.0.0.1:8355").rstrip("/")
API_PORT = int(os.environ.get("API_PORT", "8360"))

app = FastAPI(title="Perfect RFP API", version="0.1.0")


def _copy_response_headers(response: httpx.Response) -> dict[str, str]:
    headers: dict[str, str] = {}
    for key in ("content-type", "cache-control"):
        if key in response.headers:
            headers[key] = response.headers[key]
    return headers


async def _proxy_json(method: str, path: str, request: Request) -> Response:
    body = await request.body()
    headers = {"content-type": request.headers.get("content-type", "application/json")}
    async with httpx.AsyncClient(timeout=300.0) as client:
        upstream = await client.request(method, f"{TRTLLM_BASE_URL}{path}", content=body, headers=headers)
    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        headers=_copy_response_headers(upstream),
    )


@app.get("/health")
async def health() -> Response:
    async with httpx.AsyncClient(timeout=10.0) as client:
        upstream = await client.get(f"{TRTLLM_BASE_URL}/health")
    return Response(status_code=upstream.status_code, headers=_copy_response_headers(upstream))


@app.get("/version")
async def version() -> JSONResponse:
    return JSONResponse(
        {
            "service": "perfect-rfp-api",
            "runtime": "TensorRT-LLM",
            "upstream": TRTLLM_BASE_URL,
            "port": API_PORT,
        }
    )


@app.get("/v1/models")
async def models() -> Response:
    async with httpx.AsyncClient(timeout=30.0) as client:
        upstream = await client.get(f"{TRTLLM_BASE_URL}/v1/models")
    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        headers=_copy_response_headers(upstream),
    )


@app.post("/v1/completions")
async def completions(request: Request) -> Response:
    return await _proxy_json("POST", "/v1/completions", request)


@app.post("/v1/chat/completions")
async def chat_completions(request: Request) -> Response:
    body = await request.body()
    payload = await request.json()
    headers = {"content-type": request.headers.get("content-type", "application/json")}
    if not payload.get("stream", False):
        return await _proxy_json("POST", "/v1/chat/completions", request)

    client = httpx.AsyncClient(timeout=None)
    upstream = await client.send(
        client.build_request(
            "POST",
            f"{TRTLLM_BASE_URL}/v1/chat/completions",
            content=body,
            headers=headers,
        ),
        stream=True,
    )
    if upstream.status_code >= 400:
        detail = await upstream.aread()
        await upstream.aclose()
        await client.aclose()
        return Response(
            content=detail,
            status_code=upstream.status_code,
            headers=_copy_response_headers(upstream),
        )

    async def stream():
        try:
            async for chunk in upstream.aiter_bytes():
                if chunk:
                    yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )
