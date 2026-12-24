MYSQL_ADD_PLUGIN(mariadb_sched mariadb_sched.cc MODULE_ONLY)

if(TARGET mariadb_sched)
  set(UFS_CGMV_PATH "/usr/local/libexec/ufs/mariadb-cgmv" CACHE STRING
      "Absolute path of the installed MariaDB cgroup helper")
  set(UFS_CGROUP_ROOT "/sys/fs/cgroup" CACHE STRING
      "Parent of the mysql cgroup, empty to use mariadbd's current cgroup")
  if(NOT IS_ABSOLUTE "${UFS_CGMV_PATH}")
    message(FATAL_ERROR "UFS_CGMV_PATH must be absolute")
  endif()
  if(NOT "${UFS_CGROUP_ROOT}" STREQUAL "" AND NOT IS_ABSOLUTE "${UFS_CGROUP_ROOT}")
    message(FATAL_ERROR "UFS_CGROUP_ROOT must be empty or absolute")
  endif()
  target_compile_definitions(mariadb_sched PRIVATE
    CGMV_PATH="${UFS_CGMV_PATH}" CGROUP_ROOT="${UFS_CGROUP_ROOT}")
  add_executable(mariadb-cgmv cgmv.c)
  target_compile_definitions(mariadb-cgmv PRIVATE CGROUP_ROOT="${UFS_CGROUP_ROOT}")
endif()
