-- Ferncastle policy vectors. This migration is additive; it does not alter or
-- replace the ferncastle customer/order seed schema.
create schema if not exists extensions;
create extension if not exists vector with schema extensions;

create table if not exists public.policy_chunks (
    id bigint generated always as identity primary key,
    content text not null,
    content_hash text not null unique,
    source_sha256 text not null,
    source_name text not null,
    section text not null,
    section_title text not null,
    page_start integer not null,
    page_end integer not null,
    chunk_index integer not null,
    metadata jsonb not null default '{}'::jsonb,
    embedding extensions.vector(1536) not null,
    created_at timestamptz not null default now()
);

create index if not exists policy_chunks_embedding_hnsw_idx
    on public.policy_chunks using hnsw (embedding extensions.vector_cosine_ops);
create index if not exists policy_chunks_source_sha256_idx
    on public.policy_chunks (source_sha256);

alter table public.policy_chunks enable row level security;
revoke all on public.policy_chunks from anon, authenticated;
grant select, insert, update, delete on public.policy_chunks to service_role;
grant usage, select on sequence public.policy_chunks_id_seq to service_role;

create or replace function public.match_policy_chunks(
    p_query_embedding extensions.vector(1536),
    p_source_sha256 text,
    p_match_count integer default 5
)
returns table (
    id bigint,
    content text,
    section text,
    section_title text,
    page_start integer,
    page_end integer,
    similarity real
)
language sql
stable
security definer
set search_path = ''
as $$
    select
        pc.id,
        pc.content,
        pc.section,
        pc.section_title,
        pc.page_start,
        pc.page_end,
        (1 - (pc.embedding OPERATOR(extensions.<=>) p_query_embedding))::real as similarity
    from public.policy_chunks as pc
    where pc.source_sha256 = p_source_sha256
    order by pc.embedding OPERATOR(extensions.<=>) p_query_embedding
    limit least(greatest(coalesce(p_match_count, 5), 1), 5);
$$;

revoke all on function public.match_policy_chunks(extensions.vector, text, integer)
    from public;
grant execute on function public.match_policy_chunks(extensions.vector, text, integer)
    to anon, authenticated, service_role;
