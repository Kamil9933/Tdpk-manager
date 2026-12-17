-- Prints logged from Bambu's history (core/print_log.py). Only adds columns;
-- hand-typed hours keep working and leave these empty.
alter table printer_usage_logs
  add column if not exists bambu_task_id text unique,
  add column if not exists started_at timestamptz,
  add column if not exists ended_at timestamptz,
  add column if not exists planned_minutes int,
  add column if not exists grams numeric,
  add column if not exists result text;   -- finished | stopped
