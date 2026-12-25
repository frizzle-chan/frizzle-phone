-- Written by ghcr.io/frizzle-chan/frizzle-phone:20261126023203-9da32dd after three
-- calls to a fake Discord; dumped with sqlite3's iterdump. No production data:
-- the 10.89.x.x are addresses of containers.
BEGIN TRANSACTION;
CREATE TABLE audio_extensions (
    extension TEXT PRIMARY KEY,
    audio_name TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
INSERT INTO "audio_extensions" VALUES('9001','techno','2026-12-25 04:05:54','2026-12-25 04:05:54');
INSERT INTO "audio_extensions" VALUES('9000','beeps','2026-12-25 04:05:54','2026-12-25 04:05:54');
CREATE TABLE calls (
    id TEXT PRIMARY KEY,
    sip_call_id TEXT NOT NULL,
    extension TEXT NOT NULL,
    caller_addr TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ringing',
    started_at TEXT NOT NULL DEFAULT (datetime('now')),
    answered_at TEXT,
    ended_at TEXT,
    guild_id INTEGER,
    channel_id INTEGER
);
INSERT INTO "calls" VALUES('57751885-62e6-46de-ac71-8fc38d13db0e','e2e-bc6efa4b9d4530a3','9000','10.89.3.4:39117','completed','2026-12-25 04:05:54','2026-12-25 04:05:54','2026-12-25 04:05:55',NULL,NULL);
INSERT INTO "calls" VALUES('49404ac5-2660-433b-808d-ab478e4a927b','e2e-6f529017ab97c61a','777','10.89.3.4:39117','completed','2026-12-25 04:05:55','2026-12-25 04:05:55','2026-12-25 04:05:55',1234567890,1585871133557653507);
INSERT INTO "calls" VALUES('b7788c4a-42a0-482c-86f9-e2251ebea96f','e2e-18dd6913e14cab0b','404404','10.89.3.4:39117','failed','2026-12-25 04:05:55',NULL,NULL,NULL,NULL);
CREATE TABLE discord_extensions (
    extension TEXT PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
INSERT INTO "discord_extensions" VALUES('777',1234567890,1585871133557653507,'2026-12-25 04:05:54','2026-12-25 04:05:54');
CREATE TABLE schema_migrations (
            version     INTEGER PRIMARY KEY,
            applied_at  TEXT NOT NULL DEFAULT (datetime('now')),
            filename    TEXT NOT NULL
        );
INSERT INTO "schema_migrations" VALUES(1,'2026-12-25 04:05:52','0001_schema.sql');
CREATE UNIQUE INDEX idx_one_active_discord_call_per_phone
    ON calls (caller_addr)
    WHERE status IN ('ringing', 'active') AND guild_id IS NOT NULL;
COMMIT;
