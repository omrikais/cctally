-- The stats.db that v1.79.2 creates: its dumped schema and migration stamps.
-- None of its unique keys names an account (#1270). Tests add their own rows.
BEGIN TRANSACTION;
CREATE TABLE budget_milestones (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            vendor          TEXT    NOT NULL,
            period_start_at TEXT    NOT NULL,
            period          TEXT,
            threshold       INTEGER NOT NULL,
            budget_usd      REAL    NOT NULL,
            spent_usd       REAL    NOT NULL,
            consumption_pct REAL    NOT NULL,
            crossed_at_utc  TEXT    NOT NULL,
            alerted_at      TEXT,
            UNIQUE(vendor, period_start_at, period, threshold)
        );
CREATE TABLE five_hour_block_models (
            id                          INTEGER PRIMARY KEY AUTOINCREMENT,
            block_id                    INTEGER NOT NULL,
            five_hour_window_key        INTEGER NOT NULL,
            model                       TEXT    NOT NULL,
            input_tokens                INTEGER NOT NULL DEFAULT 0,
            output_tokens               INTEGER NOT NULL DEFAULT 0,
            cache_create_tokens         INTEGER NOT NULL DEFAULT 0,
            cache_read_tokens           INTEGER NOT NULL DEFAULT 0,
            cost_usd                    REAL    NOT NULL DEFAULT 0,
            entry_count                 INTEGER NOT NULL DEFAULT 0,
            UNIQUE(five_hour_window_key, model),
            FOREIGN KEY (block_id) REFERENCES five_hour_blocks(id)
        );
CREATE TABLE five_hour_block_projects (
            id                          INTEGER PRIMARY KEY AUTOINCREMENT,
            block_id                    INTEGER NOT NULL,
            five_hour_window_key        INTEGER NOT NULL,
            project_path                TEXT    NOT NULL,
            input_tokens                INTEGER NOT NULL DEFAULT 0,
            output_tokens               INTEGER NOT NULL DEFAULT 0,
            cache_create_tokens         INTEGER NOT NULL DEFAULT 0,
            cache_read_tokens           INTEGER NOT NULL DEFAULT 0,
            cost_usd                    REAL    NOT NULL DEFAULT 0,
            entry_count                 INTEGER NOT NULL DEFAULT 0,
            UNIQUE(five_hour_window_key, project_path),
            FOREIGN KEY (block_id) REFERENCES five_hour_blocks(id)
        );
CREATE TABLE five_hour_blocks (
            id                            INTEGER PRIMARY KEY AUTOINCREMENT,
            five_hour_window_key          INTEGER NOT NULL UNIQUE,
            five_hour_resets_at           TEXT    NOT NULL,
            block_start_at                TEXT    NOT NULL,
            first_observed_at_utc         TEXT    NOT NULL,
            last_observed_at_utc          TEXT    NOT NULL,
            final_five_hour_percent       REAL    NOT NULL,
            seven_day_pct_at_block_start  REAL,
            seven_day_pct_at_block_end    REAL,
            crossed_seven_day_reset       INTEGER NOT NULL DEFAULT 0,
            total_input_tokens            INTEGER NOT NULL DEFAULT 0,
            total_output_tokens           INTEGER NOT NULL DEFAULT 0,
            total_cache_create_tokens     INTEGER NOT NULL DEFAULT 0,
            total_cache_read_tokens       INTEGER NOT NULL DEFAULT 0,
            total_cost_usd                REAL    NOT NULL DEFAULT 0,
            is_closed                     INTEGER NOT NULL DEFAULT 0,
            created_at_utc                TEXT    NOT NULL,
            last_updated_at_utc           TEXT    NOT NULL
        );
CREATE TABLE five_hour_milestones (
            id                          INTEGER PRIMARY KEY AUTOINCREMENT,
            block_id                    INTEGER NOT NULL,
            five_hour_window_key        INTEGER NOT NULL,
            percent_threshold           INTEGER NOT NULL,
            captured_at_utc             TEXT    NOT NULL,
            usage_snapshot_id           INTEGER NOT NULL,
            block_input_tokens          INTEGER NOT NULL DEFAULT 0,
            block_output_tokens         INTEGER NOT NULL DEFAULT 0,
            block_cache_create_tokens   INTEGER NOT NULL DEFAULT 0,
            block_cache_read_tokens     INTEGER NOT NULL DEFAULT 0,
            block_cost_usd              REAL    NOT NULL DEFAULT 0,
            marginal_cost_usd           REAL,
            seven_day_pct_at_crossing   REAL,
            reset_event_id              INTEGER NOT NULL DEFAULT 0, alerted_at TEXT,
            UNIQUE(five_hour_window_key, percent_threshold, reset_event_id),
            FOREIGN KEY (block_id) REFERENCES five_hour_blocks(id)
        );
CREATE TABLE five_hour_reset_events (
            id                     INTEGER PRIMARY KEY AUTOINCREMENT,
            detected_at_utc        TEXT NOT NULL,
            five_hour_window_key   INTEGER NOT NULL,
            prior_percent          REAL NOT NULL,
            post_percent           REAL NOT NULL,
            effective_reset_at_utc TEXT NOT NULL,
            UNIQUE(five_hour_window_key, effective_reset_at_utc)
        );
CREATE TABLE percent_milestones (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            captured_at_utc TEXT NOT NULL,
            week_start_date TEXT NOT NULL,
            week_end_date TEXT NOT NULL,
            week_start_at TEXT,
            week_end_at TEXT,
            percent_threshold INTEGER NOT NULL,
            cumulative_cost_usd REAL NOT NULL,
            marginal_cost_usd REAL,
            usage_snapshot_id INTEGER NOT NULL,
            cost_snapshot_id INTEGER NOT NULL,
            reset_event_id INTEGER NOT NULL DEFAULT 0, five_hour_percent_at_crossing REAL, alerted_at TEXT,
            UNIQUE(week_start_date, percent_threshold, reset_event_id)
        );
CREATE TABLE project_budget_milestones (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            week_start_at   TEXT    NOT NULL,
            project_key     TEXT    NOT NULL,   -- canonical git-root (bucket_path)
            threshold       INTEGER NOT NULL,
            budget_usd      REAL    NOT NULL,   -- project's target snapshotted AT crossing
            spent_usd       REAL    NOT NULL,
            consumption_pct REAL    NOT NULL,
            crossed_at_utc  TEXT    NOT NULL,
            alerted_at      TEXT,
            UNIQUE(week_start_at, project_key, threshold)
        );
CREATE TABLE projected_milestones (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            week_start_at   TEXT    NOT NULL,   -- period-start instant (subscription-week OR calendar period-start; back-compat name)
            period          TEXT,               -- configured period at crossing; NULL = pre-011 unknown (migration 011)
            metric          TEXT    NOT NULL,   -- 'weekly_pct' | 'budget_usd' | 'codex_budget_usd'
            threshold       INTEGER NOT NULL,   -- 90 | 100
            projected_value REAL    NOT NULL,
            denominator     REAL    NOT NULL,   -- target_usd (budget / codex_budget) | 100.0 (weekly)
            crossed_at_utc  TEXT    NOT NULL,
            alerted_at      TEXT,
            UNIQUE(week_start_at, period, metric, threshold)
        );
CREATE TABLE quota_alert_arming (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            source            TEXT NOT NULL,
            source_root_key   TEXT NOT NULL,
            logical_limit_key TEXT NOT NULL,
            observed_slot     TEXT NOT NULL,
            window_minutes    INTEGER NOT NULL CHECK(window_minutes > 0),
            rule_fingerprint  TEXT NOT NULL,
            activated_at_utc  TEXT NOT NULL,
            UNIQUE(source, source_root_key, logical_limit_key, observed_slot,
                   window_minutes)
        );
CREATE TABLE quota_percent_milestones (
            id                    INTEGER PRIMARY KEY AUTOINCREMENT,
            source                TEXT    NOT NULL,
            source_root_key       TEXT    NOT NULL,
            logical_limit_key     TEXT    NOT NULL,
            observed_slot         TEXT    NOT NULL,
            window_minutes        INTEGER NOT NULL CHECK(window_minutes > 0),
            resets_at_utc         TEXT    NOT NULL,
            percent_threshold     INTEGER NOT NULL CHECK(percent_threshold BETWEEN 1 AND 100),
            captured_at_utc       TEXT    NOT NULL,
            source_path           TEXT    NOT NULL,
            line_offset           INTEGER NOT NULL,
            high_water_percent    INTEGER NOT NULL CHECK(high_water_percent BETWEEN 1 AND 100),
            generation            TEXT    NOT NULL,
            orphaned_at           TEXT,
            UNIQUE(source, source_root_key, logical_limit_key, observed_slot,
                   window_minutes, resets_at_utc, percent_threshold)
        );
CREATE TABLE quota_projection_state (
            source_root_key    TEXT PRIMARY KEY,
            generation         TEXT NOT NULL,
            physical_signature TEXT NOT NULL,
            completed_at_utc   TEXT NOT NULL
        );
CREATE TABLE quota_threshold_events (
            id                    INTEGER PRIMARY KEY AUTOINCREMENT,
            source                TEXT    NOT NULL,
            source_root_key       TEXT    NOT NULL,
            logical_limit_key     TEXT    NOT NULL,
            observed_slot         TEXT    NOT NULL,
            window_minutes        INTEGER NOT NULL CHECK(window_minutes > 0),
            resets_at_utc         TEXT    NOT NULL,
            threshold             INTEGER NOT NULL CHECK(threshold BETWEEN 1 AND 100),
            qualifying_kind       TEXT    NOT NULL CHECK(qualifying_kind IN ('actual','projected')),
            qualifying_percent    REAL,
            projected_percent     REAL,
            severity              TEXT    NOT NULL,
            created_at_utc        TEXT    NOT NULL,
            disposition           TEXT    NOT NULL CHECK(disposition IN ('alerted','suppressed_backfill')),
            alerted_at             TEXT,
            suppressed_at          TEXT,
            orphaned_at            TEXT,
            CHECK((disposition = 'alerted' AND alerted_at IS NOT NULL AND suppressed_at IS NULL)
               OR (disposition = 'suppressed_backfill' AND suppressed_at IS NOT NULL AND alerted_at IS NULL)),
            UNIQUE(source, source_root_key, logical_limit_key, observed_slot,
                   window_minutes, resets_at_utc, threshold)
        );
CREATE TABLE quota_window_blocks (
            id                    INTEGER PRIMARY KEY AUTOINCREMENT,
            source                TEXT    NOT NULL,
            source_root_key       TEXT    NOT NULL,
            logical_limit_key     TEXT    NOT NULL,
            observed_slot         TEXT    NOT NULL,
            window_minutes        INTEGER NOT NULL CHECK(window_minutes > 0),
            limit_id              TEXT,
            limit_name            TEXT,
            resets_at_utc         TEXT    NOT NULL,
            nominal_start_at_utc  TEXT    NOT NULL,
            first_observed_at_utc TEXT    NOT NULL,
            last_observed_at_utc  TEXT    NOT NULL,
            first_percent         REAL    NOT NULL,
            current_percent       REAL    NOT NULL,
            last_source_path      TEXT    NOT NULL,
            last_line_offset      INTEGER NOT NULL,
            generation            TEXT    NOT NULL,
            orphaned_at           TEXT,
            UNIQUE(source, source_root_key, logical_limit_key, observed_slot,
                   window_minutes, resets_at_utc)
        );
CREATE TABLE schema_migrations (
            name           TEXT PRIMARY KEY,
            applied_at_utc TEXT NOT NULL
        );
INSERT INTO schema_migrations VALUES('001_five_hour_block_models_backfill_v1','2026-01-01T00:00:00Z');
INSERT INTO schema_migrations VALUES('002_five_hour_block_projects_backfill_v1','2026-01-01T00:00:00Z');
INSERT INTO schema_migrations VALUES('003_merge_5h_block_duplicates_v1','2026-01-01T00:00:00Z');
INSERT INTO schema_migrations VALUES('004_heal_forked_week_start_date_buckets','2026-01-01T00:00:00Z');
INSERT INTO schema_migrations VALUES('005_percent_milestones_reset_event_id','2026-01-01T00:00:00Z');
INSERT INTO schema_migrations VALUES('006_five_hour_milestones_reset_event_id','2026-01-01T00:00:00Z');
INSERT INTO schema_migrations VALUES('007_observed_pre_credit_pct','2026-01-01T00:00:00Z');
INSERT INTO schema_migrations VALUES('008_recompute_weekly_cost_snapshots_dedup_fix','2026-01-01T00:00:00Z');
INSERT INTO schema_migrations VALUES('009_recompute_five_hour_blocks_dedup_fix','2026-01-01T00:00:00Z');
INSERT INTO schema_migrations VALUES('010_recompute_percent_milestones_dedup_fix','2026-01-01T00:00:00Z');
INSERT INTO schema_migrations VALUES('011_budget_milestone_period_keys','2026-01-01T00:00:00Z');
INSERT INTO schema_migrations VALUES('012_unify_budget_milestones_vendor','2026-01-01T00:00:00Z');
INSERT INTO schema_migrations VALUES('013_codex_quota_projection_state','2026-01-01T00:00:00Z');
CREATE TABLE schema_migrations_skipped (
            name           TEXT PRIMARY KEY,
            skipped_at_utc TEXT NOT NULL,
            reason         TEXT
        );
CREATE TABLE week_reset_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            detected_at_utc        TEXT NOT NULL,
            old_week_end_at        TEXT NOT NULL,
            new_week_end_at        TEXT NOT NULL,
            effective_reset_at_utc TEXT NOT NULL,
            observed_pre_credit_pct REAL,
            UNIQUE(old_week_end_at, new_week_end_at)
        );
CREATE TABLE weekly_cost_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            captured_at_utc TEXT NOT NULL,
            week_start_date TEXT NOT NULL,
            week_end_date TEXT NOT NULL,
            week_start_at TEXT,
            week_end_at TEXT,
            range_start_iso TEXT,
            range_end_iso TEXT,
            cost_usd REAL NOT NULL,
            source TEXT NOT NULL DEFAULT 'cctally-range-cost',
            mode TEXT NOT NULL DEFAULT 'auto',
            project TEXT
        );
CREATE TABLE weekly_credit_floors (
            id                      INTEGER PRIMARY KEY AUTOINCREMENT,
            week_start_date         TEXT    NOT NULL,
            effective_at_utc        TEXT    NOT NULL,
            observed_pre_credit_pct REAL    NOT NULL,
            applied_at_utc          TEXT    NOT NULL,
            UNIQUE(week_start_date, effective_at_utc)
        );
CREATE TABLE weekly_usage_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            captured_at_utc TEXT NOT NULL,
            week_start_date TEXT NOT NULL,
            week_end_date TEXT NOT NULL,
            week_start_at TEXT,
            week_end_at TEXT,
            weekly_percent REAL NOT NULL,
            page_url TEXT,
            source TEXT NOT NULL DEFAULT 'userscript',
            payload_json TEXT NOT NULL
        , five_hour_percent REAL, five_hour_resets_at TEXT, five_hour_window_key INTEGER);
CREATE INDEX idx_usage_week_time
        ON weekly_usage_snapshots(week_start_date, captured_at_utc DESC, id DESC)
        ;
CREATE INDEX idx_cost_week_time
        ON weekly_cost_snapshots(week_start_date, captured_at_utc DESC, id DESC)
        ;
CREATE INDEX idx_weekly_usage_snapshots_5h_window_key ON weekly_usage_snapshots(five_hour_window_key);
CREATE INDEX idx_usage_week_start_at_time
        ON weekly_usage_snapshots(week_start_at, captured_at_utc DESC, id DESC)
        ;
CREATE INDEX idx_cost_week_start_at_time
        ON weekly_cost_snapshots(week_start_at, captured_at_utc DESC, id DESC)
        ;
CREATE INDEX idx_five_hour_blocks_block_start
        ON five_hour_blocks(block_start_at DESC)
        ;
CREATE INDEX idx_five_hour_milestones_block
        ON five_hour_milestones(block_id)
        ;
CREATE INDEX idx_five_hour_block_models_block
        ON five_hour_block_models(block_id)
        ;
CREATE INDEX idx_five_hour_block_models_window
        ON five_hour_block_models(five_hour_window_key)
        ;
CREATE INDEX idx_five_hour_block_projects_block
        ON five_hour_block_projects(block_id)
        ;
CREATE INDEX idx_five_hour_block_projects_window
        ON five_hour_block_projects(five_hour_window_key)
        ;
CREATE INDEX idx_quota_blocks_active
            ON quota_window_blocks(source, source_root_key, orphaned_at,
                                   logical_limit_key, observed_slot,
                                   window_minutes, resets_at_utc);
CREATE INDEX idx_quota_milestones_active
            ON quota_percent_milestones(source, source_root_key, orphaned_at,
                                        logical_limit_key, observed_slot,
                                        window_minutes, resets_at_utc,
                                        percent_threshold);
CREATE INDEX idx_quota_threshold_events_active
            ON quota_threshold_events(source, source_root_key, orphaned_at,
                                      logical_limit_key, observed_slot,
                                      window_minutes, resets_at_utc, threshold);
COMMIT;
PRAGMA user_version = 13;
