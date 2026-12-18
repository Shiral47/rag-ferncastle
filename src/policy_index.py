"""Section-aware PDF chunking and idempotent Supabase vector indexing."""

from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path
from typing import Any

import pymupdf
from openai import OpenAI
from supabase import create_client

from src.ferncastle_config import (
    CHUNK_OVERLAP_CHARS,
    CHUNK_SIZE_CHARS,
    EMBEDDING_MODEL,
    get_secret,
)

logger = logging.getLogger(__name__)
SECTION_HEADING = re.compile(r"^(?P<section>\d+(?:\.\d+)*)(?:\.)?\s+(?P<title>.+?)\s*$")


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _split_text(text: str, size: int, overlap: int) -> list[str]:
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return []
    parts: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            boundary = text.rfind(" ", start + size // 2, end)
            if boundary > start:
                end = boundary
        piece = text[start:end].strip()
        if piece:
            parts.append(piece)
        if end >= len(text):
            break
        start = max(start + 1, end - overlap)
    return parts


def extract_policy_chunks(
    pdf_path: str | Path,
    chunk_size: int = CHUNK_SIZE_CHARS,
    overlap: int = CHUNK_OVERLAP_CHARS,
) -> tuple[str, list[dict[str, Any]]]:
    """Extract chunks without mixing section boundaries; preserve page metadata."""
    if chunk_size <= 0 or overlap < 0 or overlap >= chunk_size:
        raise ValueError("Chunk size must be positive and overlap smaller than size.")

    path = Path(pdf_path)
    source_sha256 = sha256_file(path)
    document = pymupdf.open(path)
    sections: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    in_policy_body = False

    for page_number, page in enumerate(document, start=1):
        for raw_line in page.get_text("text").splitlines():
            line = re.sub(r"\s+", " ", raw_line).strip()
            if not line:
                continue
            heading = SECTION_HEADING.fullmatch(line)
            if heading and heading.group("section") == "1.1":
                in_policy_body = True  # Skip the cover page and its table of contents.
            if not in_policy_body:
                continue
            if heading:
                current = {
                    "section": heading.group("section"),
                    "section_title": heading.group("title"),
                    "page_start": page_number,
                    "page_end": page_number,
                    "lines": [],
                }
                sections.append(current)
            elif current is not None:
                current["page_end"] = page_number
                current["lines"].append(line)

    document.close()
    chunks: list[dict[str, Any]] = []
    for section in sections:
        body = " ".join(section["lines"])
        section_text = f"Section {section['section']}: {section['section_title']}\n{body}"
        for index, content in enumerate(_split_text(section_text, chunk_size, overlap)):
            identity = "|".join(
                [source_sha256, section["section"], str(index), content]
            )
            chunks.append(
                {
                    "content": content,
                    "content_hash": hashlib.sha256(identity.encode("utf-8")).hexdigest(),
                    "source_sha256": source_sha256,
                    "source_name": path.name,
                    "section": section["section"],
                    "section_title": section["section_title"],
                    "page_start": section["page_start"],
                    "page_end": section["page_end"],
                    "chunk_index": index,
                    "metadata": {
                        "source_name": path.name,
                        "source_sha256": source_sha256,
                        "section": section["section"],
                        "section_title": section["section_title"],
                        "page_start": section["page_start"],
                        "page_end": section["page_end"],
                        "chunk_index": index,
                    },
                }
            )
    if not chunks:
        raise ValueError("No policy body text was extracted from the PDF.")
    return source_sha256, chunks


def index_policy(pdf_path: str | Path, batch_size: int = 64) -> dict[str, Any]:
    """Embed and upsert one PDF revision; retrieval filters to this revision."""
    if batch_size <= 0:
        raise ValueError("batch_size must be positive.")
    source_sha256, chunks = extract_policy_chunks(pdf_path)
    openai = OpenAI(api_key=get_secret("OPENAI_API_KEY"))
    supabase = create_client(
        get_secret("SUPABASE_URL"), get_secret("SUPABASE_INDEXING_KEY")
    )

    for offset in range(0, len(chunks), batch_size):
        batch = chunks[offset : offset + batch_size]
        response = openai.embeddings.create(
            model=EMBEDDING_MODEL, input=[chunk["content"] for chunk in batch]
        )
        embeddings = sorted(response.data, key=lambda item: item.index)
        rows = [
            {**chunk, "embedding": embeddings[i].embedding}
            for i, chunk in enumerate(batch)
        ]
        supabase.table("policy_chunks").upsert(
            rows, on_conflict="content_hash"
        ).execute()

    logger.info(
        "policy_index_complete source_sha256=%s chunk_count=%d",
        source_sha256,
        len(chunks),
    )
    return {"source_sha256": source_sha256, "chunk_count": len(chunks)}
