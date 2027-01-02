-- Default color theme is now "system" (follow OS/browser prefers-color-scheme).
-- Existing explicit "light" stays light; legacy default "dark"/empty becomes "system";

UPDATE settings
SET value = 'system', updated_at = CAST(strftime('%s','now') AS INTEGER)
WHERE key = 'site_default_theme' AND (value = '' OR value = 'dark');
