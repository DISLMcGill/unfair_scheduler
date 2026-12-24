-- Load the GUCs in the session that creates the extension.
LOAD 'MODULE_PATHNAME';

CREATE VIEW backend_settings AS
SELECT
    pg_backend_pid() AS pid,
    current_setting('pg_sched.task_class', true) AS task_class,
    current_setting('pg_sched.task_weight', true)::integer AS task_weight;

COMMENT ON VIEW backend_settings IS
    'Requested scheduling settings of the current session.';
