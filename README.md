# Perfect RFP TRT-LLM Service

This directory contains the minimal single-node TensorRT-LLM service for DGX Spark, a thin API boundary for future callers, and an Open WebUI container wired to that API boundary.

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
docker logs -f perfect-rfp-trtllm
docker logs -f perfect-rfp-api
docker logs -f perfect-rfp-open-webui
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

## Notes

- This stack includes Open WebUI as a separate UI container.
- This service does not include vLLM, Ollama, llama.cpp, TGI, or SGLang in the serving path.
- First boot can take several minutes while the model is prepared.
