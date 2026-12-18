-- Indexing upserts the complete new parse, then deletes stale chunks for the
-- same PDF filename. This permission is used only by the Colab indexer.
grant delete on public.policy_chunks to service_role;
