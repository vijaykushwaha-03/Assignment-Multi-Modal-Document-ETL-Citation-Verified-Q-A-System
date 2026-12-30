-- Same content in a different file: a hash of every page's text and picture.
-- '' means the page could not be fingerprinted. NULL means not calculated yet.
ALTER TABLE pages ADD COLUMN content_hash text;
CREATE INDEX ON pages (content_hash);

ALTER TABLE documents
    ADD COLUMN content_hash  text UNIQUE,  -- unique, so simultaneous uploads are safe too
    ADD COLUMN similar_to    uuid REFERENCES documents ON DELETE SET NULL,
    ADD COLUMN similar_pages int;

-- Finds an embedding that was already calculated for the same text.
CREATE INDEX ON chunks (md5(text)) WHERE embedding IS NOT NULL;