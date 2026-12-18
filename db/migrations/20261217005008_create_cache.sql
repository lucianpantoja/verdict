-- migrate:up
-- One row per cache key (SPEC 4). Shared by every run: it outlives the tasks that fill it.
-- in_progress: owner_* is the task reserving the key; it is live only while that task is in_flight
--              with that claim_count and an unexpired lease (no separate lease or heartbeat).
-- completed:   owner_* is the task that produced the response (provenance).
create table cache (
    key               text        primary key,
    status            text        not null,
    owner_task_id     bigint      not null,
    owner_claim_count integer     not null,
    response          jsonb,
    created_at        timestamptz not null default now(),
    updated_at        timestamptz not null default now(),
    constraint cache_key_is_sha256 check (key ~ '^[0-9a-f]{64}$'),
    constraint cache_status_check check (status in ('in_progress', 'completed')),
    constraint cache_response_iff_completed check ((status = 'completed') = (response is not null))
);

-- migrate:down
drop table cache;

