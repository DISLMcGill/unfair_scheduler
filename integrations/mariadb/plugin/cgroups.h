#pragma once

#ifndef CGROUP_MOUNT
#define CGROUP_MOUNT "/sys/fs/cgroup"
#endif
/* Set CGROUP_ROOT to "" to discover the server's service cgroup. */
#ifndef CGROUP_ROOT
#define CGROUP_ROOT CGROUP_MOUNT
#endif
#ifndef CGROUP_SUBTREE
#define CGROUP_SUBTREE "mysql"
#endif
#ifndef CGROUP_HW
#define CGROUP_HW "hw"
#endif
#ifndef CGROUP_LW
#define CGROUP_LW "lw"
#endif
