#include "postgres.h"

#include <errno.h>
#include <spawn.h>
#include <sys/wait.h>
#include <unistd.h>

#include "fmgr.h"
#include "miscadmin.h"
#include "utils/guc.h"
#include "cgroups.h"

PG_MODULE_MAGIC;

typedef enum
{
    CLASS_NONE = 0,
    CLASS_RT,
    CLASS_BG
} TaskClass;

static const struct config_enum_entry task_class_options[] = {
    {"none", CLASS_NONE, false},
    {CGROUP_RT, CLASS_RT, false},
    {CGROUP_BG, CLASS_BG, false},
    {NULL, 0, false}
};

static int task_class = CLASS_NONE;
static int task_weight = 100;
static char cgmv_path[MAXPGPATH];

extern char **environ;
PGDLLEXPORT void _PG_init(void);

/* Assignment hooks also run when PostgreSQL restores a previous setting.
 * Report placement failures without throwing an error during rollback. */
static void
apply_cgroup_move(int selected_class, int weight)
{
    const char *cls = selected_class == CLASS_RT ? CGROUP_RT : CGROUP_BG;
    char wbuf[16];
    char *argv[] = {cgmv_path, (char *) cls, wbuf, NULL};
    pid_t child;
    int rc;
    int status;

    if (selected_class == CLASS_NONE)
        return;

    snprintf(wbuf, sizeof(wbuf), "%d", weight);
    rc = posix_spawn(&child, cgmv_path, NULL, NULL, argv, environ);
    if (rc != 0)
    {
        errno = rc;
        elog(WARNING, "pg_sched: cannot start %s: %m", cgmv_path);
        return;
    }

    do
        rc = waitpid(child, &status, 0);
    while (rc < 0 && errno == EINTR);

    if (rc < 0)
        elog(WARNING, "pg_sched: waitpid failed: %m");
    else if (!WIFEXITED(status) || WEXITSTATUS(status) != 0)
        elog(WARNING, "pg_sched: helper failed to apply class %s and weight %d", cls, weight);
}

static void
assign_task_class(int newval, void *extra)
{
    apply_cgroup_move(newval, task_weight);
}

static void
assign_task_weight(int newval, void *extra)
{
    apply_cgroup_move(task_class, newval);
}

void
_PG_init(void)
{
    /* PGXS installs the helper alongside the server. Avoid searching PATH. */
    strlcpy(cgmv_path, my_exec_path, sizeof(cgmv_path));
    get_parent_directory(cgmv_path);
    join_path_components(cgmv_path, cgmv_path, "pg_sched-cgmv");

    /* Resolve any preconfigured weight before applying a startup class. */
    DefineCustomIntVariable("pg_sched.task_weight",
                            "CPU weight for this backend.",
                            NULL, &task_weight, 100, 1, 10000,
                            PGC_USERSET, 0, NULL, assign_task_weight, NULL);

    DefineCustomEnumVariable("pg_sched.task_class",
                             "Scheduling class for this backend.",
                             NULL, &task_class, CLASS_NONE, task_class_options,
                             PGC_USERSET, 0, NULL, assign_task_class, NULL);
}
