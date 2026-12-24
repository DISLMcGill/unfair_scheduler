CREATE EXTENSION pg_sched;
COPY (SELECT pid = pg_backend_pid(), task_class, task_weight
      FROM ufs.backend_settings) TO STDOUT;
SET pg_sched.task_weight = 10000;
BEGIN;
SET LOCAL pg_sched.task_weight = 1;
COPY (SELECT task_class, task_weight FROM ufs.backend_settings) TO STDOUT;
ROLLBACK;
COPY (SELECT task_class, task_weight FROM ufs.backend_settings) TO STDOUT;
DO $$
BEGIN
    BEGIN
        SET pg_sched.task_weight = 0;
        RAISE EXCEPTION 'accepted an invalid weight';
    EXCEPTION WHEN invalid_parameter_value THEN NULL;
    END;
    BEGIN
        SET pg_sched.task_class = 'unknown';
        RAISE EXCEPTION 'accepted an invalid class';
    EXCEPTION WHEN invalid_parameter_value THEN NULL;
    END;
END
$$;
DROP EXTENSION pg_sched;
