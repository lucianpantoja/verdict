-- migrate:up
-- What a run was started from: the validated experiment and the hash of its dataset file. Null for
-- runs created without an experiment file (tests). Prompts are rendered once, when the run is
-- created, so a run never depends on files that may change while it executes.
alter table runs
    add column experiment jsonb,
    add column dataset_sha256 text;

alter table runs add constraint runs_dataset_sha256_hex check (dataset_sha256 ~ '^[0-9a-f]{64}$');

-- The rendered request body of every (item, variant). Samples of the same item and variant share it;
-- the cache key (SPEC 4.1) adds the sample index.
create table requests (
    run_id     uuid    not null references runs (id) on delete cascade,
    item_index integer not null check (item_index >= 0),
    variant    text    not null,
    body       jsonb   not null,
    primary key (run_id, item_index, variant)
);

-- migrate:down
drop table requests;
alter table runs drop constraint runs_dataset_sha256_hex;
alter table runs drop column dataset_sha256, drop column experiment;
