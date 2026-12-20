-- Populate the two SF1 heaps used by Q17 in the same DB as TPC-C.
-- Run with psql --single-transaction from dbgen's output directory.
\getenv role UFS_ROLE

CREATE TABLE public.part (
    p_partkey integer NOT NULL,
    p_name varchar(55) NOT NULL,
    p_mfgr char(25) NOT NULL,
    p_brand char(10) NOT NULL,
    p_type varchar(25) NOT NULL,
    p_size integer NOT NULL,
    p_container char(10) NOT NULL,
    p_retailprice numeric(15,2) NOT NULL,
    p_comment varchar(23) NOT NULL
);
CREATE TABLE public.lineitem (
    l_orderkey integer NOT NULL,
    l_partkey integer NOT NULL,
    l_suppkey integer NOT NULL,
    l_linenumber integer NOT NULL,
    l_quantity numeric(15,2) NOT NULL,
    l_extendedprice numeric(15,2) NOT NULL,
    l_discount numeric(15,2) NOT NULL,
    l_tax numeric(15,2) NOT NULL,
    l_returnflag char(1) NOT NULL,
    l_linestatus char(1) NOT NULL,
    l_shipdate date NOT NULL,
    l_commitdate date NOT NULL,
    l_receiptdate date NOT NULL,
    l_shipinstruct char(25) NOT NULL,
    l_shipmode char(10) NOT NULL,
    l_comment varchar(44) NOT NULL
);

-- dbgen ends every record with a delimiter, including after its last field.
\copy public.part FROM PROGRAM 'sed ''s/|$//'' part.tbl' WITH (DELIMITER '|')
\copy public.lineitem FROM PROGRAM 'sed ''s/|$//'' lineitem.tbl' WITH (DELIMITER '|')
DO $$
BEGIN
    IF (SELECT count(*) FROM public.part) <> 200000
       OR (SELECT count(*) FROM public.lineitem) <> 6001215 THEN
        RAISE EXCEPTION 'Unexpected SF1 cardinalities, refusing incomplete Q17 data';
    END IF;
END $$;

ALTER TABLE public.part ADD PRIMARY KEY (p_partkey);
ALTER TABLE public.lineitem ADD PRIMARY KEY (l_orderkey, l_linenumber);
CREATE INDEX p_pk ON public.part (p_partkey);
CREATE INDEX l_pk ON public.lineitem (l_partkey);
CREATE INDEX l_ok ON public.lineitem (l_orderkey);
CREATE INDEX l_sk ON public.lineitem (l_suppkey);
CREATE INDEX l_pk_sk ON public.lineitem (l_partkey, l_suppkey);
CREATE INDEX l_sk_pk ON public.lineitem (l_suppkey, l_partkey);
CREATE INDEX l_sd ON public.lineitem (l_shipdate);
CREATE INDEX l_cd ON public.lineitem (l_commitdate);
CREATE INDEX l_rd ON public.lineitem (l_receiptdate);
ANALYZE public.part;
ANALYZE public.lineitem;

CREATE UNLOGGED TABLE public.udf_runs (
    worker_id text PRIMARY KEY,
    completed_runs bigint NOT NULL DEFAULT 0,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    last_completed timestamptz
);

-- Invoke via a top-level CALL so every batch of completions is committed
-- independently and can be observed while the worker is still running.
CREATE PROCEDURE public.tpch_q17_worker(p_worker_id text, p_flush_every integer DEFAULT 1)
LANGUAGE plpgsql AS $$
DECLARE
    revenue numeric;
    pending bigint := 0;
BEGIN
    INSERT INTO public.udf_runs (worker_id) VALUES (p_worker_id)
        ON CONFLICT (worker_id) DO NOTHING;
    COMMIT;

    LOOP
        SELECT sum(l_extendedprice) / 7.0 INTO revenue
        FROM public.lineitem JOIN public.part ON p_partkey = l_partkey
        WHERE p_brand = 'Brand#23' AND p_container = 'MED BOX'
          AND l_quantity < (SELECT 0.2 * avg(l_quantity)
                            FROM public.lineitem WHERE l_partkey = p_partkey);
        pending := pending + 1;
        IF pending >= p_flush_every THEN
            UPDATE public.udf_runs
            SET completed_runs = completed_runs + pending, last_completed = clock_timestamp()
            WHERE worker_id = p_worker_id;
            COMMIT;
            pending := 0;
        END IF;
    END LOOP;
END $$;
GRANT SELECT ON public.lineitem, public.part TO :"role";
GRANT SELECT, INSERT, UPDATE, DELETE ON public.udf_runs TO :"role";
REVOKE EXECUTE ON PROCEDURE public.tpch_q17_worker(text, integer) FROM PUBLIC;
GRANT EXECUTE ON PROCEDURE public.tpch_q17_worker(text, integer) TO :"role";
