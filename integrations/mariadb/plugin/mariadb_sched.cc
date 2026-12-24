/*
  mariadb_sched: per-session cgroup scheduling controls for MariaDB 10.6.
  The privileged helper resolves the destination from the class and the
  server's cgroup. Only a fixed root requests whole-server placement.
*/

#ifndef __linux__
#error "mariadb_sched is supported only on Linux"
#endif

#include "cgroups.h"

#include <mysql/plugin.h>
#include <mysql/service_my_print_error.h>
#include <mysqld_error.h>
#include <typelib.h>

#include <cerrno>
#include <cstdio>
#include <cstring>

#include <spawn.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

extern char **environ;

#ifndef CGMV_PATH
#define CGMV_PATH "/usr/local/libexec/ufs/mariadb-cgmv"
#endif
static_assert(CGMV_PATH[0] == '/', "CGMV_PATH must be absolute");

namespace
{

enum TaskClass : unsigned long
{
  CLASS_NONE = 0,
  CLASS_HW,
  CLASS_LW
};

constexpr unsigned int DEFAULT_WEIGHT = 100;

static const char *task_class_names[] =
{
  "none",
  CGROUP_HW,
  CGROUP_LW,
  nullptr
};

/*
  MariaDB 10.6 does not provide CREATE_TYPELIB_FOR, so initialize the
  TYPELIB explicitly.
*/
static TYPELIB task_class_typelib =
{
  3,
  "mariadb_sched_task_class",
  task_class_names,
  nullptr
};

static void update_task_class(
  MYSQL_THD thd,
  struct st_mysql_sys_var *var,
  void *var_ptr,
  const void *save);

static void update_task_weight(
  MYSQL_THD thd,
  struct st_mysql_sys_var *var,
  void *var_ptr,
  const void *save);

static MYSQL_THDVAR_ENUM(
  task_class,
  PLUGIN_VAR_NOCMDOPT,
  "Scheduling class: none, hw, or lw.",
  nullptr,
  update_task_class,
  CLASS_NONE,
  &task_class_typelib);

static MYSQL_THDVAR_UINT(
  task_weight,
  PLUGIN_VAR_NOCMDOPT,
  "CPU weight from 1 through 10000.",
  nullptr,
  update_task_weight,
  DEFAULT_WEIGHT,
  1,
  10000,
  1);

static struct st_mysql_sys_var *sched_variables[] =
{
  MYSQL_SYSVAR(task_class),
  MYSQL_SYSVAR(task_weight),
  nullptr
};

static bool report_errno(
  const char *operation,
  const char *path,
  int error)
{
  my_printf_error(
    ER_UNKNOWN_ERROR,
    "mariadb_sched: %s '%s' failed: %s",
    ME_ERROR_LOG | ME_WARNING,
    operation,
    path,
    std::strerror(error));

  return false;
}

static bool run_cgmv_spawn(
  const char *placement,
  unsigned int weight,
  pid_t id)
{
  char weight_buffer[16];
  char id_buffer[32];

  std::snprintf(
    weight_buffer,
    sizeof(weight_buffer),
    "%u",
    weight);

  std::snprintf(
    id_buffer,
    sizeof(id_buffer),
    "%ld",
    static_cast<long>(id));

  char *argv[] =
  {
    const_cast<char *>(CGMV_PATH),
    const_cast<char *>(placement),
    weight_buffer,
    id_buffer,
    nullptr
  };

  pid_t child = 0;

  const int spawn_error =
    posix_spawn(
      &child,
      CGMV_PATH,
      nullptr,
      nullptr,
      argv,
      environ);

  if (spawn_error != 0)
  {
    return report_errno(
      "posix_spawn",
      CGMV_PATH,
      spawn_error);
  }

  int status = 0;
  pid_t wait_result;

  do
  {
    wait_result =
      waitpid(child, &status, 0);
  }
  while (wait_result < 0 && errno == EINTR);

  if (wait_result < 0)
  {
    return report_errno(
      "waitpid",
      CGMV_PATH,
      errno);
  }

  if (!WIFEXITED(status))
  {
    my_printf_error(
      ER_UNKNOWN_ERROR,
      "mariadb_sched: cgmv terminated abnormally "
      "for PID/TID %ld",
      ME_ERROR_LOG | ME_WARNING,
      static_cast<long>(id));

    return false;
  }

  if (WEXITSTATUS(status) != 0)
  {
    my_printf_error(
      ER_UNKNOWN_ERROR,
      "mariadb_sched: cgmv exited with status %d "
      "for PID/TID %ld",
      ME_ERROR_LOG | ME_WARNING,
      WEXITSTATUS(status),
      static_cast<long>(id));

    return false;
  }

  return true;
}

static bool apply_cgroup_move(
  unsigned long selected_class,
  unsigned int weight)
{
  /*
    Match the original PostgreSQL behavior: selecting none does not move the
    thread back out of its current cgroup.
  */
  if (selected_class == CLASS_NONE)
    return true;

  const pid_t tid =
    static_cast<pid_t>(
      syscall(SYS_gettid));

  const char *class_name =
    selected_class == CLASS_HW
      ? CGROUP_HW
      : CGROUP_LW;

  return run_cgmv_spawn(class_name, weight, tid);
}

static void update_task_class(
  MYSQL_THD thd,
  struct st_mysql_sys_var *,
  void *var_ptr,
  const void *save)
{
  const auto new_class =
    *static_cast<const unsigned long *>(save);

  *static_cast<unsigned long *>(var_ptr) =
    new_class;

  /*
    Do not run cgmv for SET GLOBAL. Run it only when MariaDB is changing the
    current THD's session variable.
  */
  if (thd != nullptr &&
      var_ptr ==
        static_cast<void *>(
          &THDVAR(thd, task_class)))
  {
    apply_cgroup_move(
      new_class,
      THDVAR(thd, task_weight));
  }
}

static void update_task_weight(
  MYSQL_THD thd,
  struct st_mysql_sys_var *,
  void *var_ptr,
  const void *save)
{
  const auto new_weight =
    *static_cast<const unsigned int *>(save);

  *static_cast<unsigned int *>(var_ptr) =
    new_weight;

  if (thd != nullptr &&
      var_ptr ==
        static_cast<void *>(
          &THDVAR(thd, task_weight)) &&
      THDVAR(thd, task_class) != CLASS_NONE)
  {
    apply_cgroup_move(
      THDVAR(thd, task_class),
      new_weight);
  }
}

static int plugin_init(void *)
{
  if (CGROUP_ROOT[0] != '\0' && !run_cgmv_spawn("server", 0, getpid()))
    return 1;

  return 0;
}

static int plugin_deinit(void *)
{
  return 0;
}

static struct st_mysql_daemon sched_descriptor =
{
  MYSQL_DAEMON_INTERFACE_VERSION
};

} // namespace

maria_declare_plugin(mariadb_sched)
{
  MYSQL_DAEMON_PLUGIN,
  &sched_descriptor,
  "mariadb_sched",
  "Local",
  "Per-session cgroup scheduling controls through cgmv",
  PLUGIN_LICENSE_GPL,
  plugin_init,
  plugin_deinit,
  0x0100,
  nullptr,
  sched_variables,
  "1.0",
  MariaDB_PLUGIN_MATURITY_GAMMA
}
maria_declare_plugin_end;
