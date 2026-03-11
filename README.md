# Perfect RFP TRT-LLM Service

This directory contains the local Perfect RFP foundation stack:

- TensorRT-LLM inference
- stable internal LLM API boundary
- Open WebUI
- reusable document infrastructure
- Apache Tika for document extraction

Serving runtime:
- TensorRT-LLM

Serving image:
- `nvcr.io/nvidia/tensorrt-llm/release:1.2.0rc6`

Serving command:
- `trtllm-serve`

## Files

- `compose.yaml`: single TRT-LLM service
- `.env.example`: required environment variables
- `scripts/serve.sh`: startup script that verifies model access and launches `trtllm-serve`
- `gateway/`: thin HTTP proxy that exposes one stable endpoint for future apps
- `docs/PLAN.md`: execution plan for the document and agent platform
- `services/`: scaffolding for the next application services
- `open-webui-data/`: persistent Open WebUI app data

## Setup

Create a runtime env file:

```bash
cd /home/admin/perfect-rfp-trt
cp .env.example .env
```

Edit `.env` and set:
- `HF_TOKEN`
- `MODEL_HANDLE` if you want a different NVIDIA Spark-supported TRT-LLM model

## Start

```bash
cd /home/admin/perfect-rfp-trt
docker compose --env-file .env -f compose.yaml up -d
```

## Stop

```bash
cd /home/admin/perfect-rfp-trt
docker compose --env-file .env -f compose.yaml down
```

## Validate

```bash
docker logs -f perfect-rfp-postgres
docker logs -f perfect-rfp-redis
docker logs -f perfect-rfp-minio
docker logs -f perfect-rfp-qdrant
docker logs -f perfect-rfp-tika
docker logs -f perfect-rfp-trtllm
docker logs -f perfect-rfp-api
docker logs -f perfect-rfp-open-webui
curl -sS http://127.0.0.1:9998/tika
curl -sS http://127.0.0.1:6333/healthz
curl -sS http://127.0.0.1:8355/health
curl -sS http://127.0.0.1:8360/health
curl -sS http://127.0.0.1:8355/v1/models
curl -sS http://127.0.0.1:8360/v1/models
```

## Stable API boundary

Future apps should call the proxy on port `8360`, not the raw TRT-LLM port.

- Stable endpoint: `http://127.0.0.1:8360`
- Internal TRT-LLM endpoint: `http://127.0.0.1:8355`

Exposed routes:
- `GET /health`
- `GET /version`
- `GET /v1/models`
- `POST /v1/completions`
- `POST /v1/chat/completions`

## Open WebUI

Open WebUI is exposed on `http://127.0.0.1:3000`.

It is configured to use the stable API boundary, not the raw TRT-LLM server:

- Open WebUI -> `http://host.docker.internal:8360/v1`
- Stable API -> `http://127.0.0.1:8360`
- TensorRT-LLM -> `http://127.0.0.1:8355`

## Document Infrastructure

Additional services in this stack:

- Postgres: `127.0.0.1:5432`
- Redis: `127.0.0.1:6379`
- Qdrant: `127.0.0.1:6333`
- MinIO S3: `127.0.0.1:9000`
- MinIO console: `127.0.0.1:9001`
- Tika: `127.0.0.1:9998`
- Document service: `127.0.0.1:8081`

## Document Service

The first application service is `document-service`.

Current responsibilities:

- accepts file uploads
- stores raw files in MinIO
- extracts text through Apache Tika
- writes document metadata and extracted text to Postgres
- emits a Redis event for downstream indexing work

Validation example:

```bash
curl -sS http://127.0.0.1:8081/healthz
curl -sS -X POST http://127.0.0.1:8081/v1/documents/upload \
  -F project_id=demo-project \
  -F file=@/path/to/file.pdf
```

## Notes

- This stack includes Open WebUI as a separate UI container.
- This service does not include vLLM, Ollama, llama.cpp, TGI, or SGLang in the serving path.
- First boot can take several minutes while the model is prepared.
