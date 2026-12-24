/* Setuid helper. Only the calling backend can be moved. */
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif

#include <errno.h>
#include <fcntl.h>
#include <linux/magic.h>
#include <sched.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/vfs.h>
#include <unistd.h>

#include "cgroups.h"

#ifndef SCHED_EXT
#define SCHED_EXT 7
#endif

static int
write_control(int dir, const char *name, const char *value)
{
    int fd = openat(dir, name, O_WRONLY | O_CLOEXEC | O_NOFOLLOW);
    size_t length = strlen(value);
    ssize_t written;

    if (fd < 0) {
        perror(name);
        return 1;
    }
    do {
        written = write(fd, value, length);
    } while (written < 0 && errno == EINTR);
    if (written < 0)
        perror(name);
    else if ((size_t) written != length)
        fprintf(stderr, "short write to %s\n", name);
    close(fd);
    return written != (ssize_t) length;
}

int
main(int argc, char **argv)
{
    struct sched_param param = { .sched_priority = 0 };
    struct statfs fs;
    struct stat owner;
    pid_t pid = getppid();
    char proc[64];
    char leaf[32];
    char pid_string[32];
    char *end;
    long weight;
    int parent;
    int dir;

    if (argc != 3 || (strcmp(argv[1], CGROUP_RT) && strcmp(argv[1], CGROUP_BG))) {
        fprintf(stderr, "usage: pg_sched-cgmv <hw|lw> <weight>\n");
        return 2;
    }
    weight = strtol(argv[2], &end, 10);
    if (argv[2][0] < '1' || argv[2][0] > '9' || *end || weight < 1 || weight > 10000) {
        fprintf(stderr, "invalid weight, expected 1 through 10000\n");
        return 2;
    }

    if (geteuid() != 0) {
        fprintf(stderr, "pg_sched-cgmv needs setuid root\n");
        return 1;
    }
    snprintf(proc, sizeof(proc), "/proc/%ld", (long) pid);
    if (pid <= 1 || stat(proc, &owner) || owner.st_uid != getuid()) {
        fprintf(stderr, "invalid parent process\n");
        return 2;
    }

    parent = open(strcmp(argv[1], CGROUP_RT) == 0 ? CGROUP_ROOT "/" CGROUP_RT
                                                  : CGROUP_ROOT "/" CGROUP_BG,
                  O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW);
    if (parent < 0) {
        perror("open class cgroup");
        return 1;
    }
    if (fstatfs(parent, &fs) < 0 || fs.f_type != CGROUP2_SUPER_MAGIC) {
        fprintf(stderr, "expected a cgroup-v2 directory\n");
        return 1;
    }
    snprintf(pid_string, sizeof(pid_string), "%ld", (long) pid);
    snprintf(leaf, sizeof(leaf), "p%ld", (long) pid);
    if (mkdirat(parent, leaf, 0755) < 0 && errno != EEXIST) {
        perror("mkdir backend cgroup");
        return 1;
    }
    dir = openat(parent, leaf, O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW);
    close(parent);
    if (dir < 0) {
        perror("open backend cgroup");
        return 1;
    }
    if (write_control(dir, "cpu.weight", argv[2]) ||
        write_control(dir, "cgroup.procs", pid_string))
        return 1;
    close(dir);

    if (sched_setscheduler(pid, SCHED_EXT, &param) < 0) {
        perror("sched_setscheduler(SCHED_EXT)");
        return 1;
    }
    return 0;
}
