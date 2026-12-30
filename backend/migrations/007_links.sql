-- Web addresses behind clickable text are saved as regions of their own.
ALTER TABLE regions DROP CONSTRAINT regions_method_check;
ALTER TABLE regions ADD CONSTRAINT regions_method_check CHECK (method IN ('text_layer', 'ocr', 'vision', 'link'));

-- Links are now part of a page's content, so the API calculates the fingerprints again.
UPDATE pages SET content_hash = NULL;
UPDATE documents SET content_hash = NULL;