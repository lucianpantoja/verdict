-- migrate:up
-- The ledger (SPEC §6.4): the only record of money. One row per call (with its attempt) and one per
-- cache hit ($0, with the tokens it saved). Append-only: corrections are new rows, never edits.
-- `runs.spent_usd` and `runs.calls` are derived from it, kept on the run for the reservation path.
create table ledger (
    id                bigint generated always as identity primary key,
    run_id            uuid not null references runs (id),     -- no cascade: money is never deleted
    task_id           bigint not null references tasks (id),
    attempt_id        bigint unique references attempts (id), -- null for a cache hit
    kind              text not null,
    model             text not null,
    prompt_tokens     integer,  -- null when the call gave no usage (timeout, cancel, error)
    completion_tokens integer,
    cost_usd          numeric not null,
    created_at        timestamptz not null default now(),
    constraint ledger_kind_check check (kind in ('call', 'cache_hit')),
    constraint ledger_call_iff_attempt check ((kind = 'call') = (attempt_id is not null)),
    constraint ledger_cache_hit_is_free check (kind = 'call' or cost_usd = 0),
    constraint ledger_cost_non_negative check (cost_usd >= 0),
    constraint ledger_tokens_non_negative check (prompt_tokens >= 0 and completion_tokens >= 0)
);

create index ledger_run_id_idx on ledger (run_id);

create function ledger_is_append_only() returns trigger
language plpgsql
as $$
begin
    raise exception 'ledger is append-only: % is not allowed', tg_op;
end;
$$;

-- Row-level, so it also catches deletes cascaded from other tables. TRUNCATE stays possible: it is
-- an administrative reset (tests), not an edit.
create trigger ledger_append_only
    before update or delete on ledger
    for each row execute function ledger_is_append_only();

-- Money moves from attempts to the ledger: one place for it, not two.
insert into ledger (run_id, task_id, attempt_id, kind, model, cost_usd, created_at)
select t.run_id, a.task_id, a.id, 'call', r.body ->> 'model', a.cost_usd, a.created_at
from attempts a
join tasks t on t.id = a.task_id
join requests r on r.run_id = t.run_id and r.item_index = t.item_index and r.variant = t.variant
order by a.id;

alter table attempts drop column cost_usd;

-- migrate:down
alter table attempts
    add column cost_usd numeric not null default 0,
    add constraint attempts_cost_non_negative check (cost_usd >= 0);
update attempts a set cost_usd = l.cost_usd from ledger l where l.attempt_id = a.id;
drop table ledger;
drop function ledger_is_append_only;
