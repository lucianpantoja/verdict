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
    CONSTRAINT runs_dataset_sha256_hex CHECK ((dataset_sha256 ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT runs_status_check CHECK ((status = ANY (ARRAY['running'::text, 'completed'::text, 'cancelled'::text])))
);
ALTER TABLE ONLY public.runs ALTER COLUMN id SET (pg_attver=27657960);
ALTER TABLE ONLY public.runs ALTER COLUMN name SET (pg_attver=27657960);
ALTER TABLE ONLY public.runs ALTER COLUMN status SET (pg_attver=27657960);
ALTER TABLE ONLY public.runs ALTER COLUMN seed SET (pg_attver=27657960);
ALTER TABLE ONLY public.runs ALTER COLUMN created_at SET (pg_attver=27657960);
ALTER TABLE ONLY public.runs ALTER COLUMN experiment SET (pg_attver=773451056);
ALTER TABLE ONLY public.runs ALTER COLUMN dataset_sha256 SET (pg_attver=773451568);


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
    CONSTRAINT tasks_counters_non_negative CHECK (((attempts >= 0) AND (claim_count >= 0) AND (item_position >= 0) AND (sample_index >= 0))),
    CONSTRAINT tasks_expired_leases_non_negative CHECK ((expired_leases >= 0)),
    CONSTRAINT tasks_failed_has_reason CHECK (((status <> 'failed'::text) OR (failure_reason IS NOT NULL))),
    CONSTRAINT tasks_item_index_non_negative CHECK ((item_index >= 0)),
    CONSTRAINT tasks_lease_iff_in_flight CHECK (((status = 'in_flight'::text) = ((locked_by IS NOT NULL) AND (locked_until IS NOT NULL)))),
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
-- Name: tasks_claimable_idx; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX tasks_claimable_idx ON public.tasks USING btree (item_position, variant, sample_index) WHERE (status = ANY (ARRAY['pending'::text, 'in_flight'::text]));


--
-- Name: attempts attempts_task_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.attempts
    ADD CONSTRAINT attempts_task_id_fkey FOREIGN KEY (task_id) REFERENCES public.tasks(id) ON DELETE CASCADE;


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
    ('20261221125048');
