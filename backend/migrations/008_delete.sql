-- Deleting a document also deletes the cached AI replies about it. Older replies have no
-- list, so nobody knows what they contain: they go with the first deletion.
ALTER TABLE llm_cache ADD COLUMN document_ids uuid[];