-- Security hardening defaults and integrity guards.

-- Billing defaults to live via startup initialization for fresh databases; shadow mode is an
-- explicit admin opt-in.

-- Prevent wallets from going negative at the database layer.
CREATE TRIGGER IF NOT EXISTS wallets_no_negative_insert
BEFORE INSERT ON wallets
WHEN NEW.available_nano < 0 OR NEW.reserved_nano < 0
BEGIN
  SELECT RAISE(ABORT, 'wallet balances cannot be negative');
END;

CREATE TRIGGER IF NOT EXISTS wallets_no_negative_update
BEFORE UPDATE OF available_nano, reserved_nano ON wallets
WHEN NEW.available_nano < 0 OR NEW.reserved_nano < 0
BEGIN
  SELECT RAISE(ABORT, 'wallet balances cannot be negative');
END;

-- Deduplicate crypto webhook delivery log and enforce event uniqueness where provider supplies IDs.
DELETE FROM crypto_webhook_events
WHERE event_id IS NOT NULL AND event_id != ''
  AND id NOT IN (
    SELECT MIN(id) FROM crypto_webhook_events
    WHERE event_id IS NOT NULL AND event_id != ''
    GROUP BY provider, event_id
  );

CREATE UNIQUE INDEX IF NOT EXISTS idx_crypto_webhook_events_provider_event
ON crypto_webhook_events(provider, event_id)
WHERE event_id IS NOT NULL AND event_id != '';
