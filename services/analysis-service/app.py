import json
import os
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field


ANALYSIS_SERVICE_PORT = int(os.environ.get("ANALYSIS_SERVICE_PORT", "8092"))
NORMALIZATION_SERVICE_BASE_URL = os.environ.get(
    "ANALYSIS_NORMALIZATION_SERVICE_BASE_URL", "http://normalization-service:8091"
).rstrip("/")
RETRIEVAL_SERVICE_BASE_URL = os.environ.get(
    "ANALYSIS_RETRIEVAL_SERVICE_BASE_URL", "http://retrieval-service:8381"
).rstrip("/")
LLM_BASE_URL = os.environ.get("ANALYSIS_LLM_BASE_URL", "http://host.docker.internal:8360/v1").rstrip("/")
LLM_MODEL = os.environ.get("ANALYSIS_LLM_MODEL", "")
SUMMARY_TOP_K_PER_QUERY = int(os.environ.get("ANALYSIS_SUMMARY_TOP_K_PER_QUERY", "6"))
SUMMARY_MAX_MATCHES = int(os.environ.get("ANALYSIS_SUMMARY_MAX_MATCHES", "30"))
SUMMARY_TEMPERATURE = float(os.environ.get("ANALYSIS_SUMMARY_TEMPERATURE", "0.2"))
HTTP_TIMEOUT = 300.0
MAX_CONTEXT_CHARS_PER_MATCH = int(os.environ.get("ANALYSIS_MAX_CONTEXT_CHARS_PER_MATCH", "700"))

SUMMARY_QUERY_SPECS: list[tuple[str, str]] = [
    ("mission_scope", "Summarize the customer mission, scope of work, and what the package is trying to buy."),
    ("submission", "What are the main submission instructions, proposal organization, and formatting expectations?"),
    ("evaluation", "What are the main evaluation factors, discriminators, and selection considerations?"),
    ("deliverables", "What are the key deliverables, milestones, transition obligations, and management expectations?"),
    ("security", "What security, classification, clearance, SCIF, or data handling requirements are present?"),
]


class PackageAnalysisRequest(BaseModel):
    project_id: str = Field(min_length=1)
    filename_pattern: str | None = Field(default=None)
    top_k_per_query: int = Field(default=SUMMARY_TOP_K_PER_QUERY, ge=1, le=15)
    max_matches: int = Field(default=SUMMARY_MAX_MATCHES, ge=5, le=80)


async def fetch_json(client: httpx.AsyncClient, url: str, *, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
    response = await client.request(method, url, json=payload, timeout=HTTP_TIMEOUT)
    response.raise_for_status()
    return response.json()


async def fetch_retrieval_matches(
    client: httpx.AsyncClient,
    *,
    project_id: str,
    query: str,
    top_k: int,
) -> list[dict[str, Any]]:
    payload = {"project_id": project_id, "query": query, "top_k": top_k}
    result = await fetch_json(client, f"{RETRIEVAL_SERVICE_BASE_URL}/v1/query", method="POST", payload=payload)
    return result.get("matches", [])


def filter_matches_by_filename_pattern(matches: list[dict[str, Any]], filename_pattern: str | None) -> list[dict[str, Any]]:
    if not filename_pattern:
        return matches
    needle = filename_pattern.replace("%", "").lower()
    if not needle:
        return matches
    return [match for match in matches if needle in (match.get("filename") or "").lower()]


def dedupe_matches(matches: list[dict[str, Any]], max_matches: int) -> list[dict[str, Any]]:
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for match in matches:
        key = (
            match.get("filename") or "",
            str(match.get("chunk_index") or ""),
            match.get("text") or "",
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(match)
        if len(deduped) >= max_matches:
            break
    return deduped


def compact_match_text(match: dict[str, Any]) -> str:
    text = (match.get("text") or match.get("body_text") or "").strip()
    if len(text) <= MAX_CONTEXT_CHARS_PER_MATCH:
        return text
    return text[: MAX_CONTEXT_CHARS_PER_MATCH - 3].rstrip() + "..."


def build_context_block(block_label: str, matches: list[dict[str, Any]]) -> str:
    lines = [f"[{block_label}]"]
    for index, match in enumerate(matches, start=1):
        lines.append(
            "\n".join(
                [
                    f"Match {index}",
                    f"Document: {match.get('filename')}",
                    f"Section Path: {match.get('section_path')}",
                    f"Section Heading: {match.get('section_heading')}",
                    f"Chunk Kind: {match.get('chunk_kind')}",
                    f"Requirement Type: {match.get('requirement_type')}",
                    f"Text: {compact_match_text(match)}",
                ]
            )
        )
    return "\n\n".join(lines)


def build_summary_prompt(project_id: str, sections_count: int, requirements_count: int, tables_count: int, context_block: str) -> list[dict[str, str]]:
    system_prompt = (
        "You are an RFP analyst. "
        "Given curated evidence from an RFP package, produce a concise human-readable summary for business users. "
        "Do not invent facts. "
        "Use only the supplied evidence. "
        "If something is uncertain, say so. "
        "Return plain JSON only with keys: executive_summary, scope_of_work, submission_overview, evaluation_overview, key_documents, risks_and_watchouts, notable_dates, security_notes."
    )
    user_prompt = (
        f"Project ID: {project_id}\n"
        f"Structured artifact counts: sections={sections_count}, requirements={requirements_count}, tables={tables_count}\n\n"
        "Evidence:\n\n"
        + context_block
    )
    return [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}]


def extract_json_object(text: str) -> dict[str, Any]:
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = stripped.strip("`")
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise RuntimeError("LLM response did not contain a JSON object")
    return json.loads(stripped[start : end + 1])


def fallback_summary_from_text(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    return {
        "executive_summary": cleaned,
        "scope_of_work": "",
        "submission_overview": "",
        "evaluation_overview": "",
        "key_documents": [],
        "risks_and_watchouts": [],
        "notable_dates": [],
        "security_notes": [],
    }


async def call_llm_summary(client: httpx.AsyncClient, messages: list[dict[str, str]]) -> dict[str, Any]:
    model_name = LLM_MODEL
    if not model_name:
        models_response = await client.get(f"{LLM_BASE_URL}/models", timeout=HTTP_TIMEOUT)
        models_response.raise_for_status()
        models_payload = models_response.json()
        model_items = models_payload.get("data", [])
        if not model_items:
            raise RuntimeError("LLM /models endpoint returned no models")
        model_name = model_items[0].get("id")
        if not model_name:
            raise RuntimeError("LLM /models endpoint returned a model without an id")

    payload: dict[str, Any] = {
        "model": model_name,
        "messages": messages,
        "temperature": SUMMARY_TEMPERATURE,
        "stream": False,
    }

    response = await client.post(f"{LLM_BASE_URL}/chat/completions", json=payload, timeout=HTTP_TIMEOUT)
    response.raise_for_status()
    result = response.json()
    choices = result.get("choices", [])
    if not choices:
        raise RuntimeError("LLM response contained no choices")
    content = choices[0].get("message", {}).get("content", "")
    if not content:
        raise RuntimeError("LLM response contained no content")
    try:
        return extract_json_object(content)
    except Exception:
        return fallback_summary_from_text(content)


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield


app = FastAPI(title="Perfect RFP Analysis Service", version="0.1.0", lifespan=lifespan)


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    checks: dict[str, str] = {}
    async with httpx.AsyncClient(timeout=30.0) as client:
        for key, url in (
            ("normalization_service", f"{NORMALIZATION_SERVICE_BASE_URL}/healthz"),
            ("retrieval_service", f"{RETRIEVAL_SERVICE_BASE_URL}/healthz"),
        ):
            try:
                response = await client.get(url)
                response.raise_for_status()
                checks[key] = "ok"
            except Exception as exc:  # pragma: no cover - operational path
                checks[key] = f"error: {exc}"

        try:
            response = await client.get(f"{LLM_BASE_URL}/models")
            response.raise_for_status()
            checks["llm_service"] = "ok"
        except Exception as exc:  # pragma: no cover - operational path
            checks["llm_service"] = f"error: {exc}"

    ok = all(value == "ok" for value in checks.values())
    return {"status": "ok" if ok else "degraded", "checks": checks}


@app.post("/v1/analyze/rfp-package")
async def analyze_rfp_package(request: PackageAnalysisRequest) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        sections_payload = await fetch_json(
            client,
            f"{NORMALIZATION_SERVICE_BASE_URL}/v1/projects/{request.project_id}/sections",
        )
        requirements_payload = await fetch_json(
            client,
            f"{NORMALIZATION_SERVICE_BASE_URL}/v1/projects/{request.project_id}/requirements",
        )
        tables_payload = await fetch_json(
            client,
            f"{NORMALIZATION_SERVICE_BASE_URL}/v1/projects/{request.project_id}/tables",
        )

        if sections_payload.get("count", 0) == 0:
            raise HTTPException(
                status_code=404,
                detail=f"No normalized sections found for project_id={request.project_id}. Normalize the package first.",
            )

        all_matches: list[dict[str, Any]] = []
        for query_label, query_text in SUMMARY_QUERY_SPECS:
            matches = await fetch_retrieval_matches(
                client,
                project_id=request.project_id,
                query=query_text,
                top_k=request.top_k_per_query,
            )
            matches = filter_matches_by_filename_pattern(matches, request.filename_pattern)
            all_matches.extend(matches)

        curated_matches = dedupe_matches(all_matches, request.max_matches)
        if not curated_matches:
            raise HTTPException(
                status_code=404,
                detail=f"No retrieval matches found for project_id={request.project_id}. Index the package first.",
            )

        doc_names = sorted({match.get("filename") for match in curated_matches if match.get("filename")})
        context_block = build_context_block("curated_package_evidence", curated_matches)
        summary_messages = build_summary_prompt(
            project_id=request.project_id,
            sections_count=sections_payload.get("count", 0),
            requirements_count=requirements_payload.get("count", 0),
            tables_count=tables_payload.get("count", 0),
            context_block=context_block,
        )
        summary = await call_llm_summary(client, summary_messages)

    citations = [
        {
            "filename": match.get("filename"),
            "section_path": match.get("section_path"),
            "section_heading": match.get("section_heading"),
            "chunk_kind": match.get("chunk_kind"),
            "requirement_type": match.get("requirement_type"),
            "chunk_index": match.get("chunk_index"),
        }
        for match in curated_matches
    ]

    return {
        "project_id": request.project_id,
        "filename_pattern": request.filename_pattern,
        "artifact_counts": {
            "sections": sections_payload.get("count", 0),
            "requirements": requirements_payload.get("count", 0),
            "tables": tables_payload.get("count", 0),
        },
        "documents_considered": doc_names,
        "summary": summary,
        "citations": citations,
    }
