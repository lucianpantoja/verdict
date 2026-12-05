-- migrate:up
create table runs (
    id         uuid        primary key default gen_random_uuid(),
    name       text        not null,
    status     text        not null default 'running'
                           check (status in ('running', 'completed', 'cancelled')),
    seed       bigint      not null,
    created_at timestamptz not null default now()
);

create table tasks (
    id             bigint      generated always as identity primary key,
    run_id         uuid        not null references runs (id) on delete cascade,
    item_position  integer     not null,
    variant        text        not null,
    sample_index   integer     not null,
    status         text        not null default 'pending'
                               check (status in ('pending', 'in_flight', 'succeeded', 'failed', 'cancelled')),
    attempts       integer     not null default 0,
    claim_count    integer     not null default 0,
    locked_by      text,
    locked_until   timestamptz,
    due_at         timestamptz not null default now(),
    failure_reason text,
    created_at     timestamptz not null default now(),
    updated_at     timestamptz not null default now(),

    -- One task per (item, variant, sample) in a run; also serves lookups and cascades by run_id.
    constraint tasks_identity_unique
        unique (run_id, item_position, variant, sample_index),
    constraint tasks_counters_non_negative
        check (attempts >= 0 and claim_count >= 0 and item_position >= 0 and sample_index >= 0),
    -- A task holds a lease if and only if it is in flight.
    constraint tasks_lease_iff_in_flight
        check ((status = 'in_flight') = (locked_by is not null and locked_until is not null)),
    constraint tasks_failed_has_reason
        check (status <> 'failed' or failure_reason is not null)
);

-- Claim index: only non-terminal tasks, in claim order. The time conditions (due_at, locked_until)
-- stay in the query, because an index predicate cannot use now().
create index tasks_claimable_idx
    on tasks (item_position, variant, sample_index)
    where status in ('pending', 'in_flight');

-- migrate:down
drop table tasks;
drop table runs;
