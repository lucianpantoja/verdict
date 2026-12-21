-- migrate:up
-- One row per call to the provider (SPEC §3.5, I4), written in the same statement as the task's
-- transition. Cache hits and deferrals (T7) call nothing and record nothing.
create table attempts (
    id          bigint generated always as identity primary key,
    task_id     bigint not null references tasks (id) on delete cascade,
    claim_count integer not null,  -- the lease that made the call
    worker_id   text not null,
    outcome     text not null,
    http_status integer,           -- null when no response came back (timeout, transport, cancel)
    error       text,
    latency_ms  integer not null,
    accepted    boolean not null,  -- false: fencing discarded the result (the lease was lost)
    created_at  timestamptz not null default now(),
    constraint attempts_outcome_check
        check (outcome in ('succeeded', 'retryable', 'permanent', 'cancelled')),
    constraint attempts_error_iff_failure
        check ((outcome in ('retryable', 'permanent')) = (error is not null)),
    constraint attempts_cancelled_not_accepted check (outcome <> 'cancelled' or not accepted),
    constraint attempts_http_status_range check (http_status between 100 and 599),
    constraint attempts_claim_count_positive check (claim_count > 0),
    constraint attempts_latency_non_negative check (latency_ms >= 0)
);

-- A claim makes one call and one fenced transition, so at most one accepted attempt per claim.
create unique index attempts_one_accepted_per_claim on attempts (task_id, claim_count)
    where accepted;

-- migrate:down
drop table attempts;
