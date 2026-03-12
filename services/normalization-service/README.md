# Normalization Service

`normalization-service` is the structured document conversion layer for the Perfect RFP stack.

Current responsibilities:

- reads extracted document records from Postgres
- loads raw originals from MinIO
- converts documents with Docling
- stores normalized Markdown and structured JSON in MinIO
- persists normalization status and artifacts in Postgres
- materializes first-class `document_sections`, `document_requirements`, and `document_tables` records

Dependencies:

- Postgres
- MinIO
- `document-service`
- Docling

Container:

- `perfect-rfp-normalization-service`

Port:

- `8091`

Endpoints:

- `GET /healthz`
- `POST /v1/normalize/project`
- `POST /v1/normalize/document`
- `GET /v1/projects/{project_id}/sections`
- `GET /v1/projects/{project_id}/requirements`
- `GET /v1/projects/{project_id}/tables`

Example:

```bash
curl -sS -X POST http://127.0.0.1:8091/v1/normalize/project \
  -H 'Content-Type: application/json' \
  -d '{
    "project_id": "starting-test-set",
    "skip_existing": true
  }'
```
