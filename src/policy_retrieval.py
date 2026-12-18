"""Dynamic policy retrieval through the Supabase pgvector RPC."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from openai import OpenAI
from langsmith import traceable
from supabase import Client, create_client

from src.ferncastle_config import (
    EMBEDDING_MODEL,
    POLICY_SOURCE_NAME,
    TOP_K_CHUNKS,
    get_secret,
)
from src.policy_index import sha256_file

logger = logging.getLogger(__name__)


def _policy_client() -> Client:
    return create_client(
        get_secret("SUPABASE_URL"), get_secret("SUPABASE_KEY")
    )


@traceable(name="Supabase policy retrieval", run_type="retriever")
def retrieve_policy(
    question: str,
    pdf_path: str | Path,
    top_k: int = TOP_K_CHUNKS,
    supabase: Client | None = None,
) -> list[dict[str, Any]]:
    if not question.strip():
        raise ValueError("Question cannot be empty.")
    if not 1 <= top_k <= TOP_K_CHUNKS:
        raise ValueError(f"top_k must be between 1 and {TOP_K_CHUNKS}.")

    openai = OpenAI(api_key=get_secret("OPENAI_API_KEY"))
    query_embedding = openai.embeddings.create(
        model=EMBEDDING_MODEL, input=question
    ).data[0].embedding
    active_client = supabase or _policy_client()
    source_sha256 = sha256_file(pdf_path)
    result = active_client.rpc(
        "match_policy_chunks",
        {
            "p_query_embedding": query_embedding,
            "p_source_sha256": source_sha256,
            "p_match_count": top_k,
        },
    ).execute()
    chunks = result.data or []

    # Evidence for notebook review; do not print policy text or credentials here.
    logger.info(
        "policy_retrieval source=%s source_sha256=%s top_k=%d returned=%d chunk_refs=%s",
        POLICY_SOURCE_NAME,
        source_sha256,
        top_k,
        len(chunks),
        [
            {
                "id": chunk.get("id"),
                "section": chunk.get("section"),
                "page_start": chunk.get("page_start"),
                "similarity": round(float(chunk.get("similarity", 0)), 4),
            }
            for chunk in chunks
        ],
    )
    return chunks
