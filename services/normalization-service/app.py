import io
import json
import os
import re
import csv
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

import psycopg
from docling.datamodel.base_models import DocumentStream
from docling.document_converter import DocumentConverter
from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from minio import Minio
from psycopg.rows import dict_row
from pydantic import BaseModel, Field


NORMALIZATION_SERVICE_PORT = int(os.environ.get("NORMALIZATION_SERVICE_PORT", "8091"))
POSTGRES_HOST = os.environ.get("POSTGRES_HOST", "postgres")
POSTGRES_PORT = int(os.environ.get("POSTGRES_PORT", "5432"))
POSTGRES_DB = os.environ["POSTGRES_DB"]
POSTGRES_USER = os.environ["POSTGRES_USER"]
POSTGRES_PASSWORD = os.environ["POSTGRES_PASSWORD"]
MINIO_ENDPOINT = os.environ.get("MINIO_ENDPOINT", "minio:9000")
MINIO_ACCESS_KEY = os.environ["MINIO_ACCESS_KEY"]
MINIO_SECRET_KEY = os.environ["MINIO_SECRET_KEY"]
MINIO_BUCKET_RAW = os.environ.get("MINIO_BUCKET_RAW", "raw")
MINIO_BUCKET_NORMALIZED = os.environ.get("MINIO_BUCKET_NORMALIZED", "normalized")
NORMALIZATION_PROVIDER = os.environ.get("NORMALIZATION_PROVIDER", "docling")

converter: DocumentConverter | None = None
minio_client: Minio | None = None
MULTISPACE_PATTERN = re.compile(r"[ \t]{2,}")
HEADING_REF_PATTERN = re.compile(r"^([A-Z]{1,3}\.\d+(?:\.\d+)*\.?)\s*(.*)$")
SECTION_PATTERN = re.compile(r"^(SECTION\s+[A-Z0-9IVX.\-]+)\s*[-.:]?\s*(.*)$", re.IGNORECASE)
REQUIREMENT_SENTENCE_SPLIT_PATTERN = re.compile(r"(?<=[.!?])\s+(?=[A-Z(])")
DOC_REF_PATTERN = re.compile(r"^#/([a-z_]+)/(\d+)$")
REQUIREMENT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("submission", re.compile(r"\b(shall submit|must submit|proposal shall|offeror(?:'s)? proposal shall|shall include|required to submit)\b", re.IGNORECASE)),
    ("instruction", re.compile(r"\b(shall|must|required|are expected to|is responsible for|will provide)\b", re.IGNORECASE)),
    ("evaluation", re.compile(r"\b(will evaluate|evaluation factor|evaluation criteria|best value|rated as|pass/fail)\b", re.IGNORECASE)),
    ("security", re.compile(r"\b(clearance|classified|security|SCI|SAP|personnel security)\b", re.IGNORECASE)),
    ("deliverable", re.compile(r"\b(deliverable|CDRL|milestone|schedule|roadmap)\b", re.IGNORECASE)),
]
EXPORT_KEYWORD_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("shall", re.compile(r"\bshall\b", re.IGNORECASE)),
    ("must", re.compile(r"\bmust\b", re.IGNORECASE)),
    ("required", re.compile(r"\b(required|required to|is required to)\b", re.IGNORECASE)),
    ("submit", re.compile(r"\b(submit|submission|submitted)\b", re.IGNORECASE)),
    ("provide", re.compile(r"\b(provide|provided|providing)\b", re.IGNORECASE)),
    ("deliver", re.compile(r"\b(deliver|delivery|deliverable)\b", re.IGNORECASE)),
    ("maintain", re.compile(r"\bmaintain\b", re.IGNORECASE)),
    ("comply", re.compile(r"\b(comply|compliance)\b", re.IGNORECASE)),
    ("will", re.compile(r"\bwill\b", re.IGNORECASE)),
]
LINE_SPLIT_PATTERN = re.compile(r"\n+")
FILENAME_SLUG_PATTERN = re.compile(r"[^a-z0-9]+")
MARKDOWN_HEADING_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"^#+\s+(.+)$"),
    re.compile(r"^(\d+(?:\.\d+)*)\s+(.+)$"),
    re.compile(r"^\*\*(.+?)\*\*$"),
    re.compile(r"^([A-Z][A-Z0-9 /(),.&:-]{6,120})$"),
]
SUBMISSION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("due_date", re.compile(r"\b(due|deadline|no later than|submit(?:ted)? by|proposal submission schedule)\b", re.IGNORECASE)),
    ("format", re.compile(r"\b(format|electronic|volume|page limit|font|microsoft office|pdf|excel)\b", re.IGNORECASE)),
    ("attachment", re.compile(r"\b(attach(?:ment)?|annex|appendix|template|form|resume|questionnaire|pricing)\b", re.IGNORECASE)),
    ("content", re.compile(r"\b(shall submit|must submit|proposal shall|offeror(?:'s)? proposal shall|shall include|required to submit|provide a draft|submit a)\b", re.IGNORECASE)),
    ("security", re.compile(r"\b(unclassified|classified|clearance|scif|sci)\b", re.IGNORECASE)),
]


def postgres_dsn() -> str:
    return (
        f"host={POSTGRES_HOST} port={POSTGRES_PORT} dbname={POSTGRES_DB} "
        f"user={POSTGRES_USER} password={POSTGRES_PASSWORD}"
    )


def get_converter() -> DocumentConverter:
    global converter
    if converter is None:
        converter = DocumentConverter()
    return converter


def get_minio_client() -> Minio:
    global minio_client
    if minio_client is None:
        minio_client = Minio(
            MINIO_ENDPOINT,
            access_key=MINIO_ACCESS_KEY,
            secret_key=MINIO_SECRET_KEY,
            secure=False,
        )
    return minio_client


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def export_structured_payload(document: Any) -> str | None:
    if hasattr(document, "export_to_dict"):
        return json.dumps(document.export_to_dict())
    if hasattr(document, "model_dump"):
        return json.dumps(document.model_dump())
    if hasattr(document, "export_to_json"):
        payload = document.export_to_json()
        return payload if isinstance(payload, str) else json.dumps(payload)
    return None


def normalize_inline_text(text: str) -> str:
    return MULTISPACE_PATTERN.sub(" ", text.replace("\n", " ")).strip()


def heading_level(reference: str) -> int:
    normalized = reference.rstrip(".")
    if normalized.startswith("SECTION "):
        return 0
    prefix, _, suffix = normalized.partition(".")
    if not suffix:
        return 1
    return 1 + suffix.count(".") + 1


def is_upper_heading(line: str) -> bool:
    letters = [char for char in line if char.isalpha()]
    if len(letters) < 6 or len(line) > 140:
        return False
    uppercase_ratio = sum(1 for char in letters if char.isupper()) / len(letters)
    return uppercase_ratio > 0.85


def parse_heading(paragraph: str) -> tuple[str, str, str] | None:
    first_line, *_ = paragraph.split("\n", 1)
    section_match = SECTION_PATTERN.match(first_line)
    if section_match:
        reference = section_match.group(1).upper()
        title = section_match.group(2).strip() or reference
        return reference, title, paragraph

    ref_match = HEADING_REF_PATTERN.match(first_line)
    if ref_match:
        reference = ref_match.group(1).rstrip(".")
        title = ref_match.group(2).strip() or reference
        return reference, title, paragraph

    if is_upper_heading(first_line):
        reference = first_line.upper()
        title = first_line
        return reference, title, paragraph

    return None


def parse_docling_ref(ref: str) -> tuple[str, int] | None:
    match = DOC_REF_PATTERN.match(ref)
    if match is None:
        return None
    return match.group(1), int(match.group(2))


def docling_table_to_text(table_node: dict[str, Any]) -> str:
    grid = table_node.get("data", {}).get("grid", [])
    lines: list[str] = []
    for row in grid:
        cells = [normalize_inline_text(cell.get("text", "")) for cell in row]
        non_empty = [cell for cell in cells if cell]
        if non_empty:
            lines.append(" | ".join(non_empty))
    return "\n".join(lines).strip()


def resolve_docling_node(structured_document: dict[str, Any], ref: str) -> tuple[str, dict[str, Any]] | None:
    parsed = parse_docling_ref(ref)
    if parsed is None:
        return None
    collection_name, index = parsed
    collection = structured_document.get(collection_name)
    if not isinstance(collection, list) or index >= len(collection):
        return None
    node = collection[index]
    if not isinstance(node, dict):
        return None
    singular = collection_name[:-1] if collection_name.endswith("s") else collection_name
    return singular, node


def extract_docling_items(structured_document: dict[str, Any]) -> list[dict[str, Any]]:
    body = structured_document.get("body", {})
    body_children = body.get("children", [])
    items: list[dict[str, Any]] = []

    def visit_ref(ref: str) -> None:
        resolved = resolve_docling_node(structured_document, ref)
        if resolved is None:
            return
        node_type, node = resolved
        if node_type == "group":
            for child in node.get("children", []):
                child_ref = child.get("$ref")
                if child_ref:
                    visit_ref(child_ref)
            return
        if node_type == "text":
            text = normalize_inline_text(node.get("text", ""))
            if not text:
                return
            formatting = node.get("formatting") or {}
            items.append(
                {
                    "kind": "text",
                    "text": text,
                    "label": node.get("label", "text"),
                    "bold": bool(formatting.get("bold")),
                }
            )
            return
        if node_type == "table":
            table_text = docling_table_to_text(node)
            if table_text:
                items.append({"kind": "table", "text": table_text})

    for child in body_children:
        child_ref = child.get("$ref")
        if child_ref:
            visit_ref(child_ref)
    return items


def is_docling_heading(item: dict[str, Any]) -> bool:
    if item.get("kind") != "text":
        return False
    normalized = item.get("text", "").strip()
    if not normalized or all(char in ".-_:*|/\\()[]{}" for char in normalized):
        return False
    word_count = len(normalized.split())
    parsed_heading = parse_heading(normalized)
    if parsed_heading is not None:
        _, title, _ = parsed_heading
        clean_title = title.strip(" .:-")
        if not clean_title:
            return False
        return len(normalized) <= 120 and word_count <= 18
    if word_count > 18 or len(normalized) > 120:
        return False
    return bool(item.get("bold"))


def split_requirement_sentences(text: str) -> list[str]:
    normalized = normalize_inline_text(text)
    if not normalized:
        return []
    return [sentence.strip() for sentence in REQUIREMENT_SENTENCE_SPLIT_PATTERN.split(normalized) if sentence.strip()]


def classify_requirement(sentence: str) -> str | None:
    for label, pattern in REQUIREMENT_PATTERNS:
        if pattern.search(sentence):
            return label
    return None


def extract_requirement_records(section: dict[str, str]) -> list[dict[str, str]]:
    requirements: list[dict[str, str]] = []
    for sentence_index, sentence in enumerate(split_requirement_sentences(section["body"])):
        requirement_type = classify_requirement(sentence)
        if requirement_type is None:
            continue
        requirements.append(
            {
                "requirement_index": str(sentence_index),
                "requirement_type": requirement_type,
                "requirement_text": sentence,
                "section_path": section["section_path"],
                "section_heading": section["section_heading"],
            }
        )
    return requirements


def classify_export_keyword(text: str) -> str | None:
    for label, pattern in EXPORT_KEYWORD_PATTERNS:
        if pattern.search(text):
            return label
    return None


def normalize_pws_area(section_path: str, section_heading: str) -> str:
    if section_path and section_path != "DOCUMENT":
        return section_path
    if section_heading and section_heading != "Document Body":
        return section_heading
    return "DOCUMENT"


def build_sentence_export_rows(
    *,
    project_id: str,
    filename: str,
    provider: str,
    source_kind: str,
    section_path: str,
    section_heading: str,
    text: str,
    content_sha256: str | None,
) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    pws_area = normalize_pws_area(section_path, section_heading)
    for sentence in split_requirement_sentences(text):
        keyword = classify_export_keyword(sentence)
        if keyword is None:
            continue
        rows.append(
            {
                "project_id": project_id,
                "source_document": filename,
                "pws_area": pws_area,
                "section_path": section_path,
                "section_heading": section_heading,
                "source_kind": source_kind,
                "requirement_type": classify_requirement(sentence) or "requirement_statement",
                "trigger_keyword": keyword,
                "requirement_text": sentence,
                "content_sha256": content_sha256 or "",
                "provider": provider,
            }
        )
    return rows


def build_table_export_rows(
    *,
    project_id: str,
    filename: str,
    provider: str,
    section_path: str,
    section_heading: str,
    text: str,
    content_sha256: str | None,
) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    pws_area = normalize_pws_area(section_path, section_heading)
    for raw_line in LINE_SPLIT_PATTERN.split(text):
        line = normalize_inline_text(raw_line)
        if not line:
            continue
        keyword = classify_export_keyword(line)
        if keyword is None:
            continue
        rows.append(
            {
                "project_id": project_id,
                "source_document": filename,
                "pws_area": pws_area,
                "section_path": section_path,
                "section_heading": section_heading,
                "source_kind": "table",
                "requirement_type": classify_requirement(line) or "table_requirement",
                "trigger_keyword": keyword,
                "requirement_text": line,
                "content_sha256": content_sha256 or "",
                "provider": provider,
            }
        )
    return rows


def dedupe_export_rows(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    deduped: list[dict[str, str]] = []
    seen: set[tuple[str, ...]] = set()
    for row in rows:
        key = (
            row["source_document"],
            row["pws_area"],
            row["source_kind"],
            row["trigger_keyword"],
            row["requirement_text"],
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(row)
    deduped.sort(key=lambda row: (row["source_document"], row["pws_area"], row["source_kind"], row["requirement_text"]))
    return deduped


def parse_markdown_heading(line: str) -> str | None:
    for pattern in MARKDOWN_HEADING_PATTERNS:
        match = pattern.match(line)
        if not match:
            continue
        if match.lastindex:
            return " ".join(group for group in match.groups() if group).strip("* ").strip()
        return line.strip("* ").strip()
    return None


def build_markdown_export_rows(
    *,
    project_id: str,
    filename: str,
    provider: str,
    normalized_markdown: str,
    content_sha256: str | None,
) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    current_area = "DOCUMENT"
    pending: list[str] = []

    for raw_line in normalized_markdown.splitlines():
        line = normalize_inline_text(raw_line)
        if not line:
            pending.clear()
            continue

        heading = parse_markdown_heading(line)
        if heading:
            current_area = heading
            pending.clear()
            continue

        pending.append(line)
        buffer = " ".join(pending)
        parts = re.split(r"(?<=[.!?])\s+", buffer)
        keep: list[str] = []
        for part in parts:
            sentence = part.strip()
            if not sentence:
                continue
            keyword = classify_export_keyword(sentence)
            if keyword is not None:
                rows.append(
                    {
                        "project_id": project_id,
                        "source_document": filename,
                        "pws_area": current_area,
                        "section_path": current_area,
                        "section_heading": current_area,
                        "source_kind": "markdown_sentence",
                        "requirement_type": classify_requirement(sentence) or "requirement_statement",
                        "trigger_keyword": keyword,
                        "requirement_text": sentence,
                        "content_sha256": content_sha256 or "",
                        "provider": provider,
                    }
                )
            elif sentence.endswith((".", "!", "?")):
                continue
            else:
                keep.append(sentence)
        pending = keep[-1:] if keep else []

    return rows


def collect_project_requirement_export_rows(project_id: str, filename_pattern: str | None = None) -> list[dict[str, str]]:
    clauses: list[str] = ["project_id = %(project_id)s"]
    params: dict[str, Any] = {"project_id": project_id}
    if filename_pattern:
        clauses.append("filename ILIKE %(filename_pattern)s")
        params["filename_pattern"] = filename_pattern
    where_clause = " AND ".join(clauses)

    sections_sql = f"""
    SELECT project_id, filename, provider, content_sha256, section_path, section_heading, body_text
    FROM document_sections
    WHERE {where_clause}
    ORDER BY filename, section_index
    """
    tables_sql = f"""
    SELECT project_id, filename, provider, content_sha256, section_path, section_heading, body_text
    FROM document_tables
    WHERE {where_clause}
    ORDER BY filename, table_index
    """
    requirements_sql = f"""
    SELECT project_id, filename, provider, content_sha256, section_path, section_heading, requirement_type, requirement_text
    FROM document_requirements
    WHERE {where_clause}
    ORDER BY filename, section_index, requirement_index
    """
    markdown_sql = f"""
    SELECT project_id, filename, provider, content_sha256, normalized_markdown
    FROM document_normalizations
    WHERE {where_clause}
      AND normalization_status = 'normalized'
      AND normalized_markdown IS NOT NULL
    ORDER BY filename, updated_at DESC
    """

    rows: list[dict[str, str]] = []
    with psycopg.connect(postgres_dsn(), row_factory=dict_row) as conn:
        section_records = conn.execute(sections_sql, params).fetchall()
        table_records = conn.execute(tables_sql, params).fetchall()
        requirement_records = conn.execute(requirements_sql, params).fetchall()
        markdown_records = conn.execute(markdown_sql, params).fetchall()

    for record in section_records:
        rows.extend(
            build_sentence_export_rows(
                project_id=record["project_id"],
                filename=record["filename"],
                provider=record["provider"],
                source_kind="section",
                section_path=record["section_path"],
                section_heading=record["section_heading"],
                text=record["body_text"],
                content_sha256=record["content_sha256"],
            )
        )

    for record in table_records:
        rows.extend(
            build_table_export_rows(
                project_id=record["project_id"],
                filename=record["filename"],
                provider=record["provider"],
                section_path=record["section_path"],
                section_heading=record["section_heading"],
                text=record["body_text"],
                content_sha256=record["content_sha256"],
            )
        )

    for record in requirement_records:
        keyword = classify_export_keyword(record["requirement_text"]) or "classified"
        rows.append(
            {
                "project_id": record["project_id"],
                "source_document": record["filename"],
                "pws_area": normalize_pws_area(record["section_path"], record["section_heading"]),
                "section_path": record["section_path"],
                "section_heading": record["section_heading"],
                "source_kind": "requirement_record",
                "requirement_type": record["requirement_type"],
                "trigger_keyword": keyword,
                "requirement_text": record["requirement_text"],
                "content_sha256": record["content_sha256"] or "",
                "provider": record["provider"],
            }
        )

    for record in markdown_records:
        rows.extend(
            build_markdown_export_rows(
                project_id=record["project_id"],
                filename=record["filename"],
                provider=record["provider"],
                normalized_markdown=record["normalized_markdown"],
                content_sha256=record["content_sha256"],
            )
        )

    return dedupe_export_rows(rows)


def export_rows_to_csv(rows: list[dict[str, str]]) -> str:
    output = io.StringIO()
    writer = csv.DictWriter(
        output,
        fieldnames=[
            "project_id",
            "source_document",
            "pws_area",
            "section_path",
            "section_heading",
            "source_kind",
            "requirement_type",
            "trigger_keyword",
            "requirement_text",
            "provider",
            "content_sha256",
        ],
    )
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue()


class RequirementExportRequest(BaseModel):
    project_id: str = Field(min_length=1)
    filename_pattern: str | None = Field(default=None, description="Optional SQL ILIKE pattern, e.g. %PWS%")


class SubmissionRequirementRequest(BaseModel):
    project_id: str = Field(min_length=1)
    filename_pattern: str | None = Field(default=None, description="Optional SQL ILIKE pattern, e.g. %Section L%")


def build_structured_records_from_docling(structured_json: str) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    structured_document = json.loads(structured_json)
    items = extract_docling_items(structured_document)
    if not items:
        return [], []

    sections: list[dict[str, str]] = []
    tables: list[dict[str, str]] = []
    heading_stack: list[tuple[int, str, str]] = []
    current_body: list[str] = []

    def current_section_context() -> tuple[str, str]:
        section_path = " > ".join(item[1] for item in heading_stack)
        section_heading = " > ".join(item[2] for item in heading_stack)
        return section_path or "DOCUMENT", section_heading or "Document Body"

    def flush_current() -> None:
        if not current_body:
            return
        section_path, section_heading = current_section_context()
        sections.append(
            {
                "section_path": section_path,
                "section_heading": section_heading,
                "body": "\n\n".join(current_body).strip(),
            }
        )
        current_body.clear()

    for item in items:
        if item["kind"] == "table":
            section_path, section_heading = current_section_context()
            tables.append(
                {
                    "section_path": section_path,
                    "section_heading": section_heading,
                    "body": item["text"],
                }
            )
            current_body.append(item["text"])
            continue

        if not is_docling_heading(item):
            current_body.append(item["text"])
            continue

        flush_current()
        parsed_heading = parse_heading(item["text"])
        if parsed_heading is not None:
            reference, title, _ = parsed_heading
        else:
            reference = item["text"].upper()
            title = item["text"]
        level = heading_level(reference)
        while heading_stack and heading_stack[-1][0] >= level:
            heading_stack.pop()
        heading_stack.append((level, reference, title))

    flush_current()
    if not sections:
        section_path, section_heading = current_section_context()
        sections.append(
            {
                "section_path": section_path,
                "section_heading": section_heading,
                "body": "\n\n".join(item["text"] for item in items).strip(),
            }
        )
    return sections, tables


def classify_submission_category(text: str) -> str | None:
    for label, pattern in SUBMISSION_PATTERNS:
        if pattern.search(text):
            return label
    return None


def collect_submission_requirement_rows(project_id: str, filename_pattern: str | None = None) -> list[dict[str, str]]:
    export_rows = collect_project_requirement_export_rows(
        project_id=project_id,
        filename_pattern=filename_pattern,
    )
    filtered: list[dict[str, str]] = []
    for row in export_rows:
        text = row["requirement_text"]
        category = classify_submission_category(text)
        if row["requirement_type"] == "submission" and category is None:
            category = "content"
        if category is None:
            continue
        enriched = dict(row)
        enriched["submission_category"] = category
        filtered.append(enriched)

    filtered.sort(
        key=lambda row: (
            row["source_document"],
            row["pws_area"],
            row["submission_category"],
            row["requirement_text"],
        )
    )
    return filtered


def export_submission_rows_to_csv(rows: list[dict[str, str]]) -> str:
    output = io.StringIO()
    writer = csv.DictWriter(
        output,
        fieldnames=[
            "project_id",
            "source_document",
            "pws_area",
            "section_path",
            "section_heading",
            "submission_category",
            "source_kind",
            "requirement_type",
            "trigger_keyword",
            "requirement_text",
            "provider",
            "content_sha256",
        ],
    )
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue()


def ensure_schema() -> None:
    ddl = """
    CREATE TABLE IF NOT EXISTS document_normalizations (
      id TEXT PRIMARY KEY,
      document_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      filename TEXT NOT NULL,
      content_sha256 TEXT,
      provider TEXT NOT NULL,
      normalization_status TEXT NOT NULL,
      normalized_markdown TEXT,
      structured_json TEXT,
      normalized_markdown_object_key TEXT,
      structured_json_object_key TEXT,
      error_message TEXT,
      created_at TIMESTAMPTZ NOT NULL,
      updated_at TIMESTAMPTZ NOT NULL
    );

    CREATE UNIQUE INDEX IF NOT EXISTS idx_document_normalizations_document_provider
      ON document_normalizations (document_id, provider);

    CREATE TABLE IF NOT EXISTS document_sections (
      id TEXT PRIMARY KEY,
      document_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      filename TEXT NOT NULL,
      provider TEXT NOT NULL,
      content_sha256 TEXT,
      section_index INTEGER NOT NULL,
      section_path TEXT NOT NULL,
      section_heading TEXT NOT NULL,
      body_text TEXT NOT NULL,
      created_at TIMESTAMPTZ NOT NULL,
      updated_at TIMESTAMPTZ NOT NULL
    );

    CREATE UNIQUE INDEX IF NOT EXISTS idx_document_sections_document_provider_section
      ON document_sections (document_id, provider, section_index);
    CREATE INDEX IF NOT EXISTS idx_document_sections_project
      ON document_sections (project_id, filename, section_index);

    CREATE TABLE IF NOT EXISTS document_requirements (
      id TEXT PRIMARY KEY,
      document_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      filename TEXT NOT NULL,
      provider TEXT NOT NULL,
      content_sha256 TEXT,
      section_record_id TEXT NOT NULL,
      section_index INTEGER NOT NULL,
      requirement_index INTEGER NOT NULL,
      requirement_type TEXT NOT NULL,
      section_path TEXT NOT NULL,
      section_heading TEXT NOT NULL,
      requirement_text TEXT NOT NULL,
      created_at TIMESTAMPTZ NOT NULL,
      updated_at TIMESTAMPTZ NOT NULL
    );

    CREATE UNIQUE INDEX IF NOT EXISTS idx_document_requirements_document_provider_requirement
      ON document_requirements (document_id, provider, section_index, requirement_index);
    CREATE INDEX IF NOT EXISTS idx_document_requirements_project
      ON document_requirements (project_id, filename, section_index, requirement_index);

    CREATE TABLE IF NOT EXISTS document_tables (
      id TEXT PRIMARY KEY,
      document_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      filename TEXT NOT NULL,
      provider TEXT NOT NULL,
      content_sha256 TEXT,
      table_index INTEGER NOT NULL,
      section_path TEXT NOT NULL,
      section_heading TEXT NOT NULL,
      body_text TEXT NOT NULL,
      created_at TIMESTAMPTZ NOT NULL,
      updated_at TIMESTAMPTZ NOT NULL
    );

    CREATE UNIQUE INDEX IF NOT EXISTS idx_document_tables_document_provider_table
      ON document_tables (document_id, provider, table_index);
    CREATE INDEX IF NOT EXISTS idx_document_tables_project
      ON document_tables (project_id, filename, table_index);
    """
    with psycopg.connect(postgres_dsn()) as conn:
        with conn.cursor() as cur:
            cur.execute(ddl)
        conn.commit()


def latest_documents(project_id: str) -> list[dict[str, Any]]:
    sql = """
    SELECT DISTINCT ON (filename)
      id,
      project_id,
      filename,
      content_type,
      content_sha256,
      raw_object_key,
      parsed_object_key,
      extraction_status,
      created_at
    FROM documents
    WHERE project_id = %(project_id)s
      AND extraction_status = 'extracted'
    ORDER BY filename, created_at DESC
    """
    with psycopg.connect(postgres_dsn(), row_factory=dict_row) as conn:
        rows = conn.execute(sql, {"project_id": project_id}).fetchall()
    return [dict(row) for row in rows]


def latest_normalization(document_id: str) -> dict[str, Any] | None:
    sql = """
    SELECT document_id, content_sha256, normalization_status
    FROM document_normalizations
    WHERE document_id = %(document_id)s
      AND provider = %(provider)s
    ORDER BY updated_at DESC
    LIMIT 1
    """
    with psycopg.connect(postgres_dsn(), row_factory=dict_row) as conn:
        row = conn.execute(
            sql,
            {"document_id": document_id, "provider": NORMALIZATION_PROVIDER},
        ).fetchone()
    return dict(row) if row else None


def load_raw_bytes(raw_object_key: str) -> bytes:
    client = get_minio_client()
    response = client.get_object(MINIO_BUCKET_RAW, raw_object_key)
    try:
        return response.read()
    finally:
        response.close()
        response.release_conn()


def put_normalized_object(object_key: str, content: bytes, content_type: str) -> None:
    client = get_minio_client()
    client.put_object(
        MINIO_BUCKET_NORMALIZED,
        object_key,
        io.BytesIO(content),
        length=len(content),
        content_type=content_type,
    )


def normalize_with_docling(filename: str, content: bytes) -> tuple[str, str | None]:
    source = DocumentStream(name=filename, stream=io.BytesIO(content))
    result = get_converter().convert(source)
    markdown = result.document.export_to_markdown()
    structured_json = export_structured_payload(result.document)
    return markdown, structured_json


def upsert_normalization_record(
    *,
    document_id: str,
    project_id: str,
    filename: str,
    content_sha256: str | None,
    status: str,
    normalized_markdown: str | None,
    structured_json: str | None,
    normalized_markdown_object_key: str | None,
    structured_json_object_key: str | None,
    error_message: str | None,
) -> None:
    sql = """
    INSERT INTO document_normalizations (
      id,
      document_id,
      project_id,
      filename,
      content_sha256,
      provider,
      normalization_status,
      normalized_markdown,
      structured_json,
      normalized_markdown_object_key,
      structured_json_object_key,
      error_message,
      created_at,
      updated_at
    ) VALUES (
      %(id)s,
      %(document_id)s,
      %(project_id)s,
      %(filename)s,
      %(content_sha256)s,
      %(provider)s,
      %(normalization_status)s,
      %(normalized_markdown)s,
      %(structured_json)s,
      %(normalized_markdown_object_key)s,
      %(structured_json_object_key)s,
      %(error_message)s,
      %(created_at)s,
      %(updated_at)s
    )
    ON CONFLICT (document_id, provider)
    DO UPDATE SET
      project_id = EXCLUDED.project_id,
      filename = EXCLUDED.filename,
      content_sha256 = EXCLUDED.content_sha256,
      normalization_status = EXCLUDED.normalization_status,
      normalized_markdown = EXCLUDED.normalized_markdown,
      structured_json = EXCLUDED.structured_json,
      normalized_markdown_object_key = EXCLUDED.normalized_markdown_object_key,
      structured_json_object_key = EXCLUDED.structured_json_object_key,
      error_message = EXCLUDED.error_message,
      updated_at = EXCLUDED.updated_at
    """
    timestamp = now_utc()
    with psycopg.connect(postgres_dsn()) as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql,
                {
                    "id": f"{document_id}:{NORMALIZATION_PROVIDER}",
                    "document_id": document_id,
                    "project_id": project_id,
                    "filename": filename,
                    "content_sha256": content_sha256,
                    "provider": NORMALIZATION_PROVIDER,
                    "normalization_status": status,
                    "normalized_markdown": normalized_markdown,
                    "structured_json": structured_json,
                    "normalized_markdown_object_key": normalized_markdown_object_key,
                    "structured_json_object_key": structured_json_object_key,
                    "error_message": error_message,
                    "created_at": timestamp,
                    "updated_at": timestamp,
                },
            )
        conn.commit()


def replace_document_artifacts(
    *,
    document_id: str,
    project_id: str,
    filename: str,
    content_sha256: str | None,
    sections: list[dict[str, str]],
    tables: list[dict[str, str]],
) -> None:
    timestamp = now_utc()
    section_rows: list[dict[str, Any]] = []
    requirement_rows: list[dict[str, Any]] = []
    table_rows: list[dict[str, Any]] = []

    for section_index, section in enumerate(sections):
        section_id = f"{document_id}:{NORMALIZATION_PROVIDER}:section:{section_index}"
        section_rows.append(
            {
                "id": section_id,
                "document_id": document_id,
                "project_id": project_id,
                "filename": filename,
                "provider": NORMALIZATION_PROVIDER,
                "content_sha256": content_sha256,
                "section_index": section_index,
                "section_path": section["section_path"],
                "section_heading": section["section_heading"],
                "body_text": section["body"],
                "created_at": timestamp,
                "updated_at": timestamp,
            }
        )
        for requirement in extract_requirement_records(section):
            requirement_index = int(requirement["requirement_index"])
            requirement_rows.append(
                {
                    "id": f"{document_id}:{NORMALIZATION_PROVIDER}:requirement:{section_index}:{requirement_index}",
                    "document_id": document_id,
                    "project_id": project_id,
                    "filename": filename,
                    "provider": NORMALIZATION_PROVIDER,
                    "content_sha256": content_sha256,
                    "section_record_id": section_id,
                    "section_index": section_index,
                    "requirement_index": requirement_index,
                    "requirement_type": requirement["requirement_type"],
                    "section_path": requirement["section_path"],
                    "section_heading": requirement["section_heading"],
                    "requirement_text": requirement["requirement_text"],
                    "created_at": timestamp,
                    "updated_at": timestamp,
                }
            )

    for table_index, table in enumerate(tables):
        table_rows.append(
            {
                "id": f"{document_id}:{NORMALIZATION_PROVIDER}:table:{table_index}",
                "document_id": document_id,
                "project_id": project_id,
                "filename": filename,
                "provider": NORMALIZATION_PROVIDER,
                "content_sha256": content_sha256,
                "table_index": table_index,
                "section_path": table["section_path"],
                "section_heading": table["section_heading"],
                "body_text": table["body"],
                "created_at": timestamp,
                "updated_at": timestamp,
            }
        )

    with psycopg.connect(postgres_dsn()) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM document_requirements WHERE document_id = %(document_id)s AND provider = %(provider)s",
                {"document_id": document_id, "provider": NORMALIZATION_PROVIDER},
            )
            cur.execute(
                "DELETE FROM document_tables WHERE document_id = %(document_id)s AND provider = %(provider)s",
                {"document_id": document_id, "provider": NORMALIZATION_PROVIDER},
            )
            cur.execute(
                "DELETE FROM document_sections WHERE document_id = %(document_id)s AND provider = %(provider)s",
                {"document_id": document_id, "provider": NORMALIZATION_PROVIDER},
            )

            if section_rows:
                cur.executemany(
                    """
                    INSERT INTO document_sections (
                      id, document_id, project_id, filename, provider, content_sha256,
                      section_index, section_path, section_heading, body_text, created_at, updated_at
                    ) VALUES (
                      %(id)s, %(document_id)s, %(project_id)s, %(filename)s, %(provider)s, %(content_sha256)s,
                      %(section_index)s, %(section_path)s, %(section_heading)s, %(body_text)s, %(created_at)s, %(updated_at)s
                    )
                    """,
                    section_rows,
                )
            if requirement_rows:
                cur.executemany(
                    """
                    INSERT INTO document_requirements (
                      id, document_id, project_id, filename, provider, content_sha256,
                      section_record_id, section_index, requirement_index, requirement_type,
                      section_path, section_heading, requirement_text, created_at, updated_at
                    ) VALUES (
                      %(id)s, %(document_id)s, %(project_id)s, %(filename)s, %(provider)s, %(content_sha256)s,
                      %(section_record_id)s, %(section_index)s, %(requirement_index)s, %(requirement_type)s,
                      %(section_path)s, %(section_heading)s, %(requirement_text)s, %(created_at)s, %(updated_at)s
                    )
                    """,
                    requirement_rows,
                )
            if table_rows:
                cur.executemany(
                    """
                    INSERT INTO document_tables (
                      id, document_id, project_id, filename, provider, content_sha256,
                      table_index, section_path, section_heading, body_text, created_at, updated_at
                    ) VALUES (
                      %(id)s, %(document_id)s, %(project_id)s, %(filename)s, %(provider)s, %(content_sha256)s,
                      %(table_index)s, %(section_path)s, %(section_heading)s, %(body_text)s, %(created_at)s, %(updated_at)s
                    )
                    """,
                    table_rows,
                )
        conn.commit()


def normalize_document_record(document: dict[str, Any], skip_existing: bool) -> dict[str, Any]:
    existing = latest_normalization(document["id"])
    if (
        skip_existing
        and existing
        and existing.get("content_sha256")
        and existing["content_sha256"] == document.get("content_sha256")
        and existing.get("normalization_status") == "normalized"
    ):
        return {
            "document_id": document["id"],
            "filename": document["filename"],
            "status": "skipped",
            "provider": NORMALIZATION_PROVIDER,
        }

    try:
        content = load_raw_bytes(document["raw_object_key"])
        markdown, structured_json = normalize_with_docling(document["filename"], content)
        sections: list[dict[str, str]] = []
        tables: list[dict[str, str]] = []
        if structured_json:
            sections, tables = build_structured_records_from_docling(structured_json)
        markdown_key = f"{document['project_id']}/{document['id']}/{NORMALIZATION_PROVIDER}/normalized.md"
        json_key = f"{document['project_id']}/{document['id']}/{NORMALIZATION_PROVIDER}/normalized.json"
        put_normalized_object(markdown_key, markdown.encode("utf-8"), "text/markdown; charset=utf-8")
        if structured_json is not None:
            put_normalized_object(json_key, structured_json.encode("utf-8"), "application/json")
        else:
            json_key = None

        upsert_normalization_record(
            document_id=document["id"],
            project_id=document["project_id"],
            filename=document["filename"],
            content_sha256=document.get("content_sha256"),
            status="normalized",
            normalized_markdown=markdown,
            structured_json=structured_json,
            normalized_markdown_object_key=markdown_key,
            structured_json_object_key=json_key,
            error_message=None,
        )
        replace_document_artifacts(
            document_id=document["id"],
            project_id=document["project_id"],
            filename=document["filename"],
            content_sha256=document.get("content_sha256"),
            sections=sections,
            tables=tables,
        )
        requirement_count = sum(len(extract_requirement_records(section)) for section in sections)
        return {
            "document_id": document["id"],
            "filename": document["filename"],
            "status": "normalized",
            "provider": NORMALIZATION_PROVIDER,
            "normalized_markdown_object_key": markdown_key,
            "structured_json_object_key": json_key,
            "section_count": len(sections),
            "requirement_count": requirement_count,
            "table_count": len(tables),
        }
    except Exception as exc:
        upsert_normalization_record(
            document_id=document["id"],
            project_id=document["project_id"],
            filename=document["filename"],
            content_sha256=document.get("content_sha256"),
            status="failed",
            normalized_markdown=None,
            structured_json=None,
            normalized_markdown_object_key=None,
            structured_json_object_key=None,
            error_message=str(exc),
        )
        return {
            "document_id": document["id"],
            "filename": document["filename"],
            "status": "failed",
            "provider": NORMALIZATION_PROVIDER,
            "error": str(exc),
        }


class NormalizeProjectRequest(BaseModel):
    project_id: str = Field(min_length=1)
    skip_existing: bool = Field(default=True)


class NormalizeDocumentRequest(BaseModel):
    document_id: str = Field(min_length=1)
    skip_existing: bool = Field(default=True)


def fetch_project_sections(project_id: str) -> list[dict[str, Any]]:
    sql = """
    SELECT id, document_id, project_id, filename, provider, content_sha256,
           section_index, section_path, section_heading, body_text, updated_at
    FROM document_sections
    WHERE project_id = %(project_id)s
    ORDER BY filename, section_index
    """
    with psycopg.connect(postgres_dsn(), row_factory=dict_row) as conn:
        rows = conn.execute(sql, {"project_id": project_id}).fetchall()
    return [dict(row) for row in rows]


def fetch_project_requirements(project_id: str) -> list[dict[str, Any]]:
    sql = """
    SELECT id, document_id, project_id, filename, provider, content_sha256,
           section_record_id, section_index, requirement_index, requirement_type,
           section_path, section_heading, requirement_text, updated_at
    FROM document_requirements
    WHERE project_id = %(project_id)s
    ORDER BY filename, section_index, requirement_index
    """
    with psycopg.connect(postgres_dsn(), row_factory=dict_row) as conn:
        rows = conn.execute(sql, {"project_id": project_id}).fetchall()
    return [dict(row) for row in rows]


def fetch_project_tables(project_id: str) -> list[dict[str, Any]]:
    sql = """
    SELECT id, document_id, project_id, filename, provider, content_sha256,
           table_index, section_path, section_heading, body_text, updated_at
    FROM document_tables
    WHERE project_id = %(project_id)s
    ORDER BY filename, table_index
    """
    with psycopg.connect(postgres_dsn(), row_factory=dict_row) as conn:
        rows = conn.execute(sql, {"project_id": project_id}).fetchall()
    return [dict(row) for row in rows]


@asynccontextmanager
async def lifespan(_: FastAPI):
    ensure_schema()
    get_minio_client()
    get_converter()
    yield


app = FastAPI(title="Perfect RFP Normalization Service", version="0.1.0", lifespan=lifespan)


@app.get("/healthz")
def healthz() -> dict[str, Any]:
    checks: dict[str, str] = {}

    try:
        with psycopg.connect(postgres_dsn()) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        checks["postgres"] = "ok"
    except Exception as exc:
        checks["postgres"] = f"error: {exc}"

    try:
        client = get_minio_client()
        client.bucket_exists(MINIO_BUCKET_NORMALIZED)
        checks["minio"] = "ok"
    except Exception as exc:
        checks["minio"] = f"error: {exc}"

    try:
        get_converter()
        checks["docling"] = "ok"
    except Exception as exc:
        checks["docling"] = f"error: {exc}"

    ok = all(value == "ok" for value in checks.values())
    return {"status": "ok" if ok else "degraded", "checks": checks, "provider": NORMALIZATION_PROVIDER}


@app.post("/v1/normalize/project")
def normalize_project(request: NormalizeProjectRequest) -> dict[str, Any]:
    documents = latest_documents(request.project_id)
    if not documents:
        raise HTTPException(status_code=404, detail=f"No extracted documents found for project_id={request.project_id}")

    results = [normalize_document_record(document, request.skip_existing) for document in documents]
    return {
        "project_id": request.project_id,
        "provider": NORMALIZATION_PROVIDER,
        "documents_total": len(documents),
        "normalized_count": sum(1 for item in results if item["status"] == "normalized"),
        "skipped_count": sum(1 for item in results if item["status"] == "skipped"),
        "failed_count": sum(1 for item in results if item["status"] == "failed"),
        "results": results,
    }


@app.post("/v1/normalize/document")
def normalize_document(request: NormalizeDocumentRequest) -> dict[str, Any]:
    sql = """
    SELECT id, project_id, filename, content_type, content_sha256, raw_object_key, parsed_object_key, extraction_status
    FROM documents
    WHERE id = %(document_id)s
    LIMIT 1
    """
    with psycopg.connect(postgres_dsn(), row_factory=dict_row) as conn:
        row = conn.execute(sql, {"document_id": request.document_id}).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"Document not found: {request.document_id}")
    document = dict(row)
    if document["extraction_status"] != "extracted":
        raise HTTPException(status_code=409, detail=f"Document is not ready for normalization: {request.document_id}")
    return normalize_document_record(document, request.skip_existing)


@app.get("/v1/projects/{project_id}/sections")
def project_sections(project_id: str) -> dict[str, Any]:
    sections = fetch_project_sections(project_id)
    return {"project_id": project_id, "count": len(sections), "sections": sections}


@app.get("/v1/projects/{project_id}/requirements")
def project_requirements(project_id: str) -> dict[str, Any]:
    requirements = fetch_project_requirements(project_id)
    return {"project_id": project_id, "count": len(requirements), "requirements": requirements}


@app.get("/v1/projects/{project_id}/tables")
def project_tables(project_id: str) -> dict[str, Any]:
    tables = fetch_project_tables(project_id)
    return {"project_id": project_id, "count": len(tables), "tables": tables}


@app.post("/v1/exports/requirements")
def export_requirements(request: RequirementExportRequest) -> dict[str, Any]:
    rows = collect_project_requirement_export_rows(
        project_id=request.project_id,
        filename_pattern=request.filename_pattern,
    )
    return {
        "project_id": request.project_id,
        "filename_pattern": request.filename_pattern,
        "count": len(rows),
        "requirements": rows,
    }


@app.get("/v1/projects/{project_id}/exports/requirements.csv")
def export_requirements_csv(project_id: str, filename_pattern: str | None = None) -> Response:
    rows = collect_project_requirement_export_rows(
        project_id=project_id,
        filename_pattern=filename_pattern,
    )
    if not rows:
        raise HTTPException(status_code=404, detail=f"No requirement export rows found for project_id={project_id}")

    csv_text = export_rows_to_csv(rows)
    pattern_suffix = ""
    if filename_pattern:
        slug = FILENAME_SLUG_PATTERN.sub("-", filename_pattern.lower()).strip("-")
        if slug:
            pattern_suffix = f"-{slug}"
    filename = f"{project_id}{pattern_suffix}-requirements-export.csv"
    return Response(
        content="\ufeff" + csv_text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/v1/analyses/submission-requirements")
def analyze_submission_requirements(request: SubmissionRequirementRequest) -> dict[str, Any]:
    rows = collect_submission_requirement_rows(
        project_id=request.project_id,
        filename_pattern=request.filename_pattern,
    )
    return {
        "project_id": request.project_id,
        "filename_pattern": request.filename_pattern,
        "count": len(rows),
        "submission_requirements": rows,
    }


@app.get("/v1/projects/{project_id}/analyses/submission-requirements.csv")
def analyze_submission_requirements_csv(project_id: str, filename_pattern: str | None = None) -> Response:
    rows = collect_submission_requirement_rows(
        project_id=project_id,
        filename_pattern=filename_pattern,
    )
    if not rows:
        raise HTTPException(status_code=404, detail=f"No submission requirement rows found for project_id={project_id}")

    csv_text = export_submission_rows_to_csv(rows)
    pattern_suffix = ""
    if filename_pattern:
        slug = FILENAME_SLUG_PATTERN.sub("-", filename_pattern.lower()).strip("-")
        if slug:
            pattern_suffix = f"-{slug}"
    filename = f"{project_id}{pattern_suffix}-submission-requirements.csv"
    return Response(
        content="\ufeff" + csv_text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
