-- migrate:up
-- How many times a claim of this task ended with its lease expiring, i.e. its worker died or hung
-- without writing back. Counted apart from claim_count, which also grows on ordinary retries (a 429
-- storm), so a crash loop is never confused with a slow provider. Capped by max_lease_expiries (T9).
-- A default makes this safe on a table with rows: existing tasks start at 0.
alter table tasks add column expired_leases integer not null default 0;

alter table tasks add constraint tasks_expired_leases_non_negative check (expired_leases >= 0);

-- migrate:down
alter table tasks drop constraint tasks_expired_leases_non_negative;
alter table tasks drop column expired_leases;
