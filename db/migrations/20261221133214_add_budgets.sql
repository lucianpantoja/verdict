-- migrate:up
-- Budgets (SPEC §6): a versioned price table, the run's budget and spend, and the worst-case cost
-- each in-flight task holds while it calls. Money is `numeric` (exact decimal), never float.

create table prices (
    model               text not null,
    effective_from      timestamptz not null default now(),
    input_usd_per_mtok  numeric not null,  -- US$ per million prompt tokens
    output_usd_per_mtok numeric not null,  -- US$ per million completion tokens
    primary key (model, effective_from),
    constraint prices_non_negative check (input_usd_per_mtok >= 0 and output_usd_per_mtok >= 0)
);

alter table runs
    add column budget_usd numeric,          -- null: no money limit
    add column max_calls  integer,          -- null: no call limit
    add column spent_usd  numeric not null default 0,
    add column calls      integer not null default 0,
    add constraint runs_budget_positive check (budget_usd > 0 and max_calls > 0),
    add constraint runs_spend_non_negative check (spent_usd >= 0 and calls >= 0);

-- Held from the reservation until the task leaves `in_flight` (or its claim is replaced), so a
-- transition that forgets to release it violates the check.
alter table tasks
    add column reserved_usd numeric,
    add constraint tasks_reservation_in_flight
        check (reserved_usd is null or (status = 'in_flight' and reserved_usd >= 0));

alter table attempts
    add column cost_usd numeric not null default 0,
    add constraint attempts_cost_non_negative check (cost_usd >= 0);

-- Reserve the worst-case cost of one call against the run's budget (SPEC §6.2).
--
-- A function and not one statement: one statement reads every table with the snapshot taken when
-- it started, so after waiting for the run's lock it would still sum the reservations from before
-- the wait, and two workers could both take the last dollar. Here the first query locks the run and
-- each later query takes a new snapshot (READ COMMITTED), so it sees every reservation committed by
-- whoever held the lock before. The call is still a single statement: atomic, no open transaction.
create function reserve_budget(
    p_task_id       bigint,
    p_claim_count   integer,
    p_model         text,
    p_prompt_tokens integer,  -- an upper bound, not an estimate
    p_max_tokens    integer
) returns table (
    outcome             text,  -- reserved | deferred | exhausted | no_price | lost
    input_usd_per_mtok  numeric,
    output_usd_per_mtok numeric,
    reserved_usd        numeric
)
language plpgsql
volatile
as $$
declare
    v_run        runs%rowtype;
    v_price      prices%rowtype;
    v_cost       numeric;
    v_held_usd   numeric;
    v_held_calls bigint;
begin
    -- Every reservation of this run waits here, one at a time, until this statement ends.
    select r.* into v_run
    from runs r
    where r.id = (select t.run_id from tasks t where t.id = p_task_id)
    for update;
    if not found then
        return query select 'lost', null::numeric, null::numeric, null::numeric;
        return;
    end if;

    select p.* into v_price
    from prices p
    where p.model = p_model and p.effective_from <= now()
    order by p.effective_from desc
    limit 1;
    if not found then
        return query select 'no_price', null::numeric, null::numeric, null::numeric;
        return;
    end if;

    v_cost := (p_prompt_tokens * v_price.input_usd_per_mtok
               + p_max_tokens * v_price.output_usd_per_mtok) / 1000000;

    -- Spend only grows: a call that cannot fit now will never fit.
    if v_run.spent_usd + v_cost > v_run.budget_usd or v_run.calls + 1 > v_run.max_calls then
        return query select 'exhausted', v_price.input_usd_per_mtok,
            v_price.output_usd_per_mtok, null::numeric;
        return;
    end if;

    -- A new snapshot: the reservations held now. An expired lease holds nothing (released by
    -- expiry): its worker either crashed or already cancelled its call (local deadline).
    select coalesce(sum(t.reserved_usd), 0), count(t.reserved_usd)
    into v_held_usd, v_held_calls
    from tasks t
    where t.run_id = v_run.id
      and t.reserved_usd is not null
      and t.locked_until > now();

    -- It fits once calls in flight settle: try again later.
    if v_run.spent_usd + v_held_usd + v_cost > v_run.budget_usd
       or v_run.calls + v_held_calls + 1 > v_run.max_calls then
        return query select 'deferred', v_price.input_usd_per_mtok,
            v_price.output_usd_per_mtok, null::numeric;
        return;
    end if;

    update tasks t
    set reserved_usd = v_cost, updated_at = now()
    where t.id = p_task_id and t.status = 'in_flight' and t.claim_count = p_claim_count;
    if not found then
        return query select 'lost', null::numeric, null::numeric, null::numeric;
        return;
    end if;

    return query select 'reserved', v_price.input_usd_per_mtok, v_price.output_usd_per_mtok, v_cost;
end;
$$;

-- migrate:down
drop function reserve_budget;
alter table attempts drop column cost_usd;
alter table tasks drop column reserved_usd;
alter table runs
    drop column budget_usd,
    drop column max_calls,
    drop column spent_usd,
    drop column calls;
drop table prices;
