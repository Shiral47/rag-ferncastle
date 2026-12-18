"""Dynamic policy retrieval through the Supabase pgvector RPC."""

from __future__ import annotations

import logging
from pathlib import Path
import re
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
    return_question = bool(
        re.search(r"\b(return|returning|refund|restocking|pickup fee|last return day)\b", question, re.I)
    )
    price_match_question = bool(
        re.search(
            r"\b(price[- ]match|cheaper|price difference|difference back|price went down)\b",
            question,
            re.I,
        )
    )
    cancellation_question = bool(
        re.search(r"\b(cancel|cancellation|cancelling|canceled|cancelled)\b", question, re.I)
    )
    supplemental_queries: dict[str, str] = {}
    supplemental_fallbacks: dict[str, str] = {}
    if return_question:
        supplemental_queries = {
            "5.1": "Section 5.1 Return windows for furniture items",
            "5.2": "Section 5.2 final sale items: clearance and made-to-order items cannot be returned for change of mind",
            "5.4": "Section 5.4 Fees and refunds for returned items",
            "1.3": "Section 1.3 How we count days for a date-based return deadline",
        }
        supplemental_fallbacks = {
            "5.1": "furniture return window duration and restocking rate by item category",
            "5.2": "clearance and made-to-order items final sale cannot be returned or exchanged for a change of mind",
            "5.4": "furniture return pickup fee original delivery fee refund and Club-member restocking waiver",
            "1.3": "policy day-counting convention for date-based deadlines",
        }
    if price_match_question:
        supplemental_queries.update({
            "2.2": "Section 2.2 Price match for an item bought at a lower current price",
            "1.3": "Section 1.3 How we count days for a date-based price-match deadline",
        })
        supplemental_fallbacks.update({
            "2.2": "price match request period for each item and excluded items",
            "1.3": "policy day-counting convention for date-based deadlines",
        })
    if cancellation_question:
        supplemental_queries.update({
            "8.2": "Section 8.2 cancellation terms for made-to-order items and cancellation deposit",
        })
        supplemental_fallbacks.update({
            "8.2": "made-to-order cancellation free period deposit retained after cancellation",
        })
    query_texts = [question, *supplemental_queries.values()]
    embeddings = openai.embeddings.create(
        model=EMBEDDING_MODEL, input=query_texts
    ).data
    active_client = supabase or _policy_client()
    source_sha256 = sha256_file(pdf_path)
    result = active_client.rpc(
        "match_policy_chunks",
        {
            "p_query_embedding": embeddings[0].embedding,
            "p_source_sha256": source_sha256,
            "p_match_count": top_k,
        },
    ).execute()
    chunks = result.data or []
    known_ids = {str(chunk.get("id")) for chunk in chunks if chunk.get("id") is not None}
    for target_section, embedding in zip(supplemental_queries, embeddings[1:]):
        targeted_result = active_client.rpc(
            "match_policy_chunks",
            {
                "p_query_embedding": embedding.embedding,
                "p_source_sha256": source_sha256,
                "p_match_count": top_k,
            },
        ).execute()
        targeted_chunks = [
            chunk for chunk in (targeted_result.data or [])
            if str(chunk.get("section")) == target_section
        ]
        if not targeted_chunks:
            fallback_embedding = openai.embeddings.create(
                model=EMBEDDING_MODEL,
                input=supplemental_fallbacks[target_section],
            ).data[0].embedding
            targeted_result = active_client.rpc(
                "match_policy_chunks",
                {
                    "p_query_embedding": fallback_embedding,
                    "p_source_sha256": source_sha256,
                    "p_match_count": top_k,
                },
            ).execute()
            targeted_chunks = [
                chunk for chunk in (targeted_result.data or [])
                if str(chunk.get("section")) == target_section
            ]
        for chunk in targeted_chunks:
            chunk_id = str(chunk.get("id"))
            if chunk_id not in known_ids:
                chunks.append(chunk)
                known_ids.add(chunk_id)

    # Evidence for notebook review; do not print policy text or credentials here.
    logger.info(
        "policy_retrieval source=%s source_sha256=%s top_k=%d supplemental_sections=%s returned=%d chunk_refs=%s",
        POLICY_SOURCE_NAME,
        source_sha256,
        top_k,
        list(supplemental_queries),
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
