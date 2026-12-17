-- NULL means no permission history (channels connected before this release).
ALTER TABLE channels ADD COLUMN IF NOT EXISTS max_bot_admin_state BOOLEAN,
                     ADD COLUMN IF NOT EXISTS max_bot_event_ms BIGINT;
