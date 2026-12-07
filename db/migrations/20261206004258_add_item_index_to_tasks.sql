-- migrate:up
-- Which dataset item a task evaluates (its 0-based line in the dataset). item_position is only the
-- item's shuffled place in the claim order, so it can't identify the item.
-- `not null` without a default is safe here because tasks is still empty everywhere; on a table
-- with rows this would need expand/contract (add nullable, backfill, then set not null).
alter table tasks add column item_index integer not null;

alter table tasks add constraint tasks_item_index_non_negative check (item_index >= 0);

-- A task's identity is the item it evaluates, not its place in the queue.
alter table tasks drop constraint tasks_identity_unique;
alter table tasks add constraint tasks_identity_unique
    unique (run_id, item_index, variant, sample_index);

-- migrate:down
alter table tasks drop constraint tasks_identity_unique;
alter table tasks add constraint tasks_identity_unique
    unique (run_id, item_position, variant, sample_index);
alter table tasks drop constraint tasks_item_index_non_negative;
alter table tasks drop column item_index;
