-- Default public site/brand name is Quantflow (codebase/project remains Ostium).
-- Only replaces the old default 'Ostium' (or empty) so explicit custom names are preserved.

UPDATE settings
SET value = 'Quantflow', updated_at = CAST(strftime('%s','now') AS INTEGER)
WHERE key = 'site_name' AND (value = 'Ostium' OR value = '');
