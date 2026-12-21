\restrict dbmate

-- Dumped from database version 17.12
-- Dumped by pg_dump version 18.6

SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET transaction_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

--
-- Name: ledger_is_append_only(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.ledger_is_append_only() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
begin
    raise exception 'ledger is append-only: % is not allowed', tg_op;
end;
$$;


--
-- Name: reserve_budget(bigint, integer, text, integer, integer); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.reserve_budget(p_task_id bigint, p_claim_count integer, p_model text, p_prompt_tokens integer, p_max_tokens integer) RETURNS TABLE(outcome text, input_usd_per_mtok numeric, output_usd_per_mtok numeric, reserved_usd numeric)
    LANGUAGE plpgsql
    AS $$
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


SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: attempts; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.attempts (
    id bigint NOT NULL,
    task_id bigint NOT NULL,
    claim_count integer NOT NULL,
    worker_id text NOT NULL,
    outcome text NOT NULL,
    http_status integer,
    error text,
    latency_ms integer NOT NULL,
    accepted boolean NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT attempts_cancelled_not_accepted CHECK (((outcome <> 'cancelled'::text) OR (NOT accepted))),
    CONSTRAINT attempts_claim_count_positive CHECK ((claim_count > 0)),
    CONSTRAINT attempts_error_iff_failure CHECK (((outcome = ANY (ARRAY['retryable'::text, 'permanent'::text])) = (error IS NOT NULL))),
    CONSTRAINT attempts_http_status_range CHECK (((http_status >= 100) AND (http_status <= 599))),
    CONSTRAINT attempts_latency_non_negative CHECK ((latency_ms >= 0)),
    CONSTRAINT attempts_outcome_check CHECK ((outcome = ANY (ARRAY['succeeded'::text, 'retryable'::text, 'permanent'::text, 'cancelled'::text])))
);
ALTER TABLE ONLY public.attempts ALTER COLUMN id SET (pg_attver=1009769584);
ALTER TABLE ONLY public.attempts ALTER COLUMN task_id SET (pg_attver=1009769584);
ALTER TABLE ONLY public.attempts ALTER COLUMN claim_count SET (pg_attver=1009769584);
ALTER TABLE ONLY public.attempts ALTER COLUMN worker_id SET (pg_attver=1009769584);
ALTER TABLE ONLY public.attempts ALTER COLUMN outcome SET (pg_attver=1009769584);
ALTER TABLE ONLY public.attempts ALTER COLUMN http_status SET (pg_attver=1009769584);
ALTER TABLE ONLY public.attempts ALTER COLUMN error SET (pg_attver=1009769584);
ALTER TABLE ONLY public.attempts ALTER COLUMN latency_ms SET (pg_attver=1009769584);
ALTER TABLE ONLY public.attempts ALTER COLUMN accepted SET (pg_attver=1009769584);
ALTER TABLE ONLY public.attempts ALTER COLUMN created_at SET (pg_attver=1009769584);


--
-- Name: attempts_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.attempts ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.attempts_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: cache; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.cache (
    key text NOT NULL,
    status text NOT NULL,
    owner_task_id bigint NOT NULL,
    owner_claim_count integer NOT NULL,
    response jsonb,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT cache_key_is_sha256 CHECK ((key ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT cache_response_iff_completed CHECK (((status = 'completed'::text) = (response IS NOT NULL))),
    CONSTRAINT cache_status_check CHECK ((status = ANY (ARRAY['in_progress'::text, 'completed'::text])))
);
ALTER TABLE ONLY public.cache ALTER COLUMN key SET (pg_attver=831368256);
ALTER TABLE ONLY public.cache ALTER COLUMN status SET (pg_attver=831368256);
ALTER TABLE ONLY public.cache ALTER COLUMN owner_task_id SET (pg_attver=831368256);
ALTER TABLE ONLY public.cache ALTER COLUMN owner_claim_count SET (pg_attver=831368256);
ALTER TABLE ONLY public.cache ALTER COLUMN response SET (pg_attver=831368256);
ALTER TABLE ONLY public.cache ALTER COLUMN created_at SET (pg_attver=831368256);
ALTER TABLE ONLY public.cache ALTER COLUMN updated_at SET (pg_attver=831368256);


--
-- Name: ledger; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.ledger (
    id bigint NOT NULL,
    run_id uuid NOT NULL,
    task_id bigint NOT NULL,
    attempt_id bigint,
    kind text NOT NULL,
    model text NOT NULL,
    prompt_tokens integer,
    completion_tokens integer,
    cost_usd numeric NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ledger_cache_hit_is_free CHECK (((kind = 'call'::text) OR (cost_usd = (0)::numeric))),
    CONSTRAINT ledger_call_iff_attempt CHECK (((kind = 'call'::text) = (attempt_id IS NOT NULL))),
    CONSTRAINT ledger_cost_non_negative CHECK ((cost_usd >= (0)::numeric)),
    CONSTRAINT ledger_kind_check CHECK ((kind = ANY (ARRAY['call'::text, 'cache_hit'::text]))),
    CONSTRAINT ledger_tokens_non_negative CHECK (((prompt_tokens >= 0) AND (completion_tokens >= 0)))
);
ALTER TABLE ONLY public.ledger ALTER COLUMN id SET (pg_attver=1444488304);
ALTER TABLE ONLY public.ledger ALTER COLUMN run_id SET (pg_attver=1444488304);
ALTER TABLE ONLY public.ledger ALTER COLUMN task_id SET (pg_attver=1444488304);
ALTER TABLE ONLY public.ledger ALTER COLUMN attempt_id SET (pg_attver=1444488304);
ALTER TABLE ONLY public.ledger ALTER COLUMN kind SET (pg_attver=1444488304);
ALTER TABLE ONLY public.ledger ALTER COLUMN model SET (pg_attver=1444488304);
ALTER TABLE ONLY public.ledger ALTER COLUMN prompt_tokens SET (pg_attver=1444488304);
ALTER TABLE ONLY public.ledger ALTER COLUMN completion_tokens SET (pg_attver=1444488304);
ALTER TABLE ONLY public.ledger ALTER COLUMN cost_usd SET (pg_attver=1444488304);
ALTER TABLE ONLY public.ledger ALTER COLUMN created_at SET (pg_attver=1444488304);


--
-- Name: ledger_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.ledger ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.ledger_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: prices; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.prices (
    model text NOT NULL,
    effective_from timestamp with time zone DEFAULT now() NOT NULL,
    input_usd_per_mtok numeric NOT NULL,
    output_usd_per_mtok numeric NOT NULL,
    CONSTRAINT prices_non_negative CHECK (((input_usd_per_mtok >= (0)::numeric) AND (output_usd_per_mtok >= (0)::numeric)))
);
ALTER TABLE ONLY public.prices ALTER COLUMN model SET (pg_attver=1134153344);
ALTER TABLE ONLY public.prices ALTER COLUMN effective_from SET (pg_attver=1134153344);
ALTER TABLE ONLY public.prices ALTER COLUMN input_usd_per_mtok SET (pg_attver=1134153344);
ALTER TABLE ONLY public.prices ALTER COLUMN output_usd_per_mtok SET (pg_attver=1134153344);


--
-- Name: requests; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.requests (
    run_id uuid NOT NULL,
    item_index integer NOT NULL,
    variant text NOT NULL,
    body jsonb NOT NULL,
    CONSTRAINT requests_item_index_check CHECK ((item_index >= 0))
);
ALTER TABLE ONLY public.requests ALTER COLUMN run_id SET (pg_attver=773465880);
ALTER TABLE ONLY public.requests ALTER COLUMN item_index SET (pg_attver=773465880);
ALTER TABLE ONLY public.requests ALTER COLUMN variant SET (pg_attver=773465880);
ALTER TABLE ONLY public.requests ALTER COLUMN body SET (pg_attver=773465880);


--
-- Name: runs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.runs (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    name text NOT NULL,
    status text DEFAULT 'running'::text NOT NULL,
    seed bigint NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    experiment jsonb,
    dataset_sha256 text,
    budget_usd numeric,
    max_calls integer,
    spent_usd numeric DEFAULT 0 NOT NULL,
    calls integer DEFAULT 0 NOT NULL,
    CONSTRAINT runs_budget_positive CHECK (((budget_usd > (0)::numeric) AND (max_calls > 0))),
    CONSTRAINT runs_dataset_sha256_hex CHECK ((dataset_sha256 ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT runs_spend_non_negative CHECK (((spent_usd >= (0)::numeric) AND (calls >= 0))),
    CONSTRAINT runs_status_check CHECK ((status = ANY (ARRAY['running'::text, 'completed'::text, 'cancelled'::text])))
);
ALTER TABLE ONLY public.runs ALTER COLUMN id SET (pg_attver=27657960);
ALTER TABLE ONLY public.runs ALTER COLUMN name SET (pg_attver=27657960);
ALTER TABLE ONLY public.runs ALTER COLUMN status SET (pg_attver=27657960);
ALTER TABLE ONLY public.runs ALTER COLUMN seed SET (pg_attver=27657960);
ALTER TABLE ONLY public.runs ALTER COLUMN created_at SET (pg_attver=27657960);
ALTER TABLE ONLY public.runs ALTER COLUMN experiment SET (pg_attver=773451056);
ALTER TABLE ONLY public.runs ALTER COLUMN dataset_sha256 SET (pg_attver=773451568);
ALTER TABLE ONLY public.runs ALTER COLUMN budget_usd SET (pg_attver=1134230416);
ALTER TABLE ONLY public.runs ALTER COLUMN max_calls SET (pg_attver=1134231104);
ALTER TABLE ONLY public.runs ALTER COLUMN spent_usd SET (pg_attver=1134240160);
ALTER TABLE ONLY public.runs ALTER COLUMN calls SET (pg_attver=1134242416);


--
-- Name: schema_migrations; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.schema_migrations (
    version character varying NOT NULL
);
ALTER TABLE ONLY public.schema_migrations ALTER COLUMN version SET (pg_attver=26582280);


--
-- Name: tasks; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.tasks (
    id bigint NOT NULL,
    run_id uuid NOT NULL,
    item_position integer NOT NULL,
    variant text NOT NULL,
    sample_index integer NOT NULL,
    status text DEFAULT 'pending'::text NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    claim_count integer DEFAULT 0 NOT NULL,
    locked_by text,
    locked_until timestamp with time zone,
    due_at timestamp with time zone DEFAULT now() NOT NULL,
    failure_reason text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    item_index integer NOT NULL,
    expired_leases integer DEFAULT 0 NOT NULL,
    reserved_usd numeric,
    CONSTRAINT tasks_counters_non_negative CHECK (((attempts >= 0) AND (claim_count >= 0) AND (item_position >= 0) AND (sample_index >= 0))),
    CONSTRAINT tasks_expired_leases_non_negative CHECK ((expired_leases >= 0)),
    CONSTRAINT tasks_failed_has_reason CHECK (((status <> 'failed'::text) OR (failure_reason IS NOT NULL))),
    CONSTRAINT tasks_item_index_non_negative CHECK ((item_index >= 0)),
    CONSTRAINT tasks_lease_iff_in_flight CHECK (((status = 'in_flight'::text) = ((locked_by IS NOT NULL) AND (locked_until IS NOT NULL)))),
    CONSTRAINT tasks_reservation_in_flight CHECK (((reserved_usd IS NULL) OR ((status = 'in_flight'::text) AND (reserved_usd >= (0)::numeric)))),
    CONSTRAINT tasks_status_check CHECK ((status = ANY (ARRAY['pending'::text, 'in_flight'::text, 'succeeded'::text, 'failed'::text, 'cancelled'::text])))
);
ALTER TABLE ONLY public.tasks ALTER COLUMN id SET (pg_attver=27679704);
ALTER TABLE ONLY public.tasks ALTER COLUMN run_id SET (pg_attver=27679704);
ALTER TABLE ONLY public.tasks ALTER COLUMN item_position SET (pg_attver=27679704);
ALTER TABLE ONLY public.tasks ALTER COLUMN variant SET (pg_attver=27679704);
ALTER TABLE ONLY public.tasks ALTER COLUMN sample_index SET (pg_attver=27679704);
ALTER TABLE ONLY public.tasks ALTER COLUMN status SET (pg_attver=27679704);
ALTER TABLE ONLY public.tasks ALTER COLUMN attempts SET (pg_attver=27679704);
ALTER TABLE ONLY public.tasks ALTER COLUMN claim_count SET (pg_attver=27679704);
ALTER TABLE ONLY public.tasks ALTER COLUMN locked_by SET (pg_attver=27679704);
ALTER TABLE ONLY public.tasks ALTER COLUMN locked_until SET (pg_attver=27679704);
ALTER TABLE ONLY public.tasks ALTER COLUMN due_at SET (pg_attver=27679704);
ALTER TABLE ONLY public.tasks ALTER COLUMN failure_reason SET (pg_attver=27679704);
ALTER TABLE ONLY public.tasks ALTER COLUMN created_at SET (pg_attver=27679704);
ALTER TABLE ONLY public.tasks ALTER COLUMN updated_at SET (pg_attver=27679704);
ALTER TABLE ONLY public.tasks ALTER COLUMN item_index SET (pg_attver=39828344);
ALTER TABLE ONLY public.tasks ALTER COLUMN expired_leases SET (pg_attver=142769256);
ALTER TABLE ONLY public.tasks ALTER COLUMN reserved_usd SET (pg_attver=1134248840);


--
-- Name: tasks_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.tasks ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.tasks_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: attempts attempts_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.attempts
    ADD CONSTRAINT attempts_pkey PRIMARY KEY (id);


--
-- Name: cache cache_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.cache
    ADD CONSTRAINT cache_pkey PRIMARY KEY (key);


--
-- Name: ledger ledger_attempt_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ledger
    ADD CONSTRAINT ledger_attempt_id_key UNIQUE (attempt_id);


--
-- Name: ledger ledger_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ledger
    ADD CONSTRAINT ledger_pkey PRIMARY KEY (id);


--
-- Name: prices prices_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.prices
    ADD CONSTRAINT prices_pkey PRIMARY KEY (model, effective_from);


--
-- Name: requests requests_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.requests
    ADD CONSTRAINT requests_pkey PRIMARY KEY (run_id, item_index, variant);


--
-- Name: runs runs_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.runs
    ADD CONSTRAINT runs_pkey PRIMARY KEY (id);


--
-- Name: schema_migrations schema_migrations_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.schema_migrations
    ADD CONSTRAINT schema_migrations_pkey PRIMARY KEY (version);


--
-- Name: tasks tasks_identity_unique; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT tasks_identity_unique UNIQUE (run_id, item_index, variant, sample_index);


--
-- Name: tasks tasks_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT tasks_pkey PRIMARY KEY (id);


--
-- Name: attempts_one_accepted_per_claim; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX attempts_one_accepted_per_claim ON public.attempts USING btree (task_id, claim_count) WHERE accepted;


--
-- Name: ledger_run_id_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ledger_run_id_idx ON public.ledger USING btree (run_id);


--
-- Name: tasks_claimable_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX tasks_claimable_idx ON public.tasks USING btree (item_position, variant, sample_index) WHERE (status = ANY (ARRAY['pending'::text, 'in_flight'::text]));


--
-- Name: ledger ledger_append_only; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER ledger_append_only BEFORE DELETE OR UPDATE ON public.ledger FOR EACH ROW EXECUTE FUNCTION public.ledger_is_append_only();


--
-- Name: attempts attempts_task_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.attempts
    ADD CONSTRAINT attempts_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;


--
-- Name: ledger ledger_attempt_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ledger
    ADD CONSTRAINT ledger_attempt_id_fkey FOREIGN KEY (attempt_id) REFERENCES public.attempts(id);


--
-- Name: ledger ledger_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ledger
    ADD CONSTRAINT ledger_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.runs(id);


--
-- Name: ledger ledger_task_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ledger
    ADD CONSTRAINT ledger_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.tasks(id);


--
-- Name: requests requests_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.requests
    ADD CONSTRAINT requests_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.runs(id) ON DELETE CASCADE;


--
-- Name: tasks tasks_run_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tasks
    ADD CONSTRAINT tasks_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.runs(id) ON DELETE CASCADE;


--
-- PostgreSQL database dump complete
--

\unrestrict dbmate


--
-- Dbmate schema migrations
--

INSERT INTO public.schema_migrations (version) VALUES
    ('20261202180000'),
    ('20261204123239'),
    ('20261206004258'),
    ('20261209221741'),
    ('20261214200000'),
    ('20261217005008'),
    ('20261221125048'),
    ('20261221133214'),
    ('20261221142707');
