-- migrate:up
-- Baseline: store and display timestamps in UTC regardless of the server's locale.
-- Application tables (runs, tasks, cache, ledger) arrive in later migrations.
do $$
begin
  execute format('alter database %I set timezone to %L', current_database(), 'UTC');
end
$$;

-- migrate:down
do $$
begin
  execute format('alter database %I reset timezone', current_database());
end
$$;
