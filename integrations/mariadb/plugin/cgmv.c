#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif

#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <linux/magic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <sys/vfs.h>
#include <unistd.h>

#include "cgroups.h"

/* Setuid helper for the MariaDB process that spawned it. The caller
 * selects hw or lw, or requests a server move to a configured root. */
enum cgroup_type
{
    CGROUP_TYPE_OTHER = 0,
    CGROUP_TYPE_THREADED,
    CGROUP_TYPE_DOMAIN_THREADED
};

static int make_control_path(char *destination,
                             size_t destination_size,
                             const char *cgroup,
                             const char *control_file)
{
    int length = snprintf(destination,
                          destination_size,
                          "%s/%s",
                          cgroup,
                          control_file);

    if (length < 0 || (size_t) length >= destination_size) {
        fprintf(stderr,
                "path too long: %s/%s\n",
                cgroup,
                control_file);
        return 1;
    }

    return 0;
}

static int write_str(const char *path, const char *value)
{
    int fd = open(path, O_WRONLY | O_CLOEXEC | O_NOFOLLOW);

    if (fd < 0) {
        perror(path);
        return 1;
    }

    size_t length = strlen(value);
    ssize_t written;

    do {
        written = write(fd, value, length);
    } while (written < 0 && errno == EINTR);

    if (written != (ssize_t) length) {
        if (written < 0)
            perror(path);
        else
            fprintf(stderr, "short write to %s\n", path);

        close(fd);
        return 1;
    }

    close(fd);
    return 0;
}

static int read_small_file(const char *path,
                           char *buffer,
                           size_t buffer_size)
{
    int fd = open(path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW);

    if (fd < 0)
        return 1;

    ssize_t count;

    do {
        count = read(fd, buffer, buffer_size - 1);
    } while (count < 0 && errno == EINTR);

    int saved_errno = errno;

    close(fd);

    if (count < 0) {
        errno = saved_errno;
        return 1;
    }

    buffer[count] = '\0';
    return 0;
}

static enum cgroup_type read_cgroup_type(const char *cgroup)
{
    char path[PATH_MAX];
    char type[64];

    if (make_control_path(path,
                          sizeof(path),
                          cgroup,
                          "cgroup.type"))
        return CGROUP_TYPE_OTHER;

    if (read_small_file(path, type, sizeof(type))) {
        perror(path);
        return CGROUP_TYPE_OTHER;
    }

    type[strcspn(type, "\r\n")] = '\0';

    if (strcmp(type, "threaded") == 0)
        return CGROUP_TYPE_THREADED;

    if (strcmp(type, "domain threaded") == 0)
        return CGROUP_TYPE_DOMAIN_THREADED;

    return CGROUP_TYPE_OTHER;
}

/*
 * Only convert a new leaf. Reuse an existing one for weight changes
 * after checking that it is already threaded.
 */
static int prepare_leaf(const char *leaf, const char *parent)
{
    enum cgroup_type parent_type = read_cgroup_type(parent);
    if (parent_type != CGROUP_TYPE_THREADED &&
        parent_type != CGROUP_TYPE_DOMAIN_THREADED) {
        fprintf(stderr, "expected a threaded subtree at %s\n", parent);
        return 1;
    }

    if (mkdir(leaf, 0755) == 0) {
        char type_path[PATH_MAX];
        if (make_control_path(type_path, sizeof(type_path), leaf, "cgroup.type") ||
            write_str(type_path, "threaded")) {
            rmdir(leaf);
            return 1;
        }
    } else if (errno != EEXIST) {
        perror(leaf);
        return 1;
    }

    if (read_cgroup_type(leaf) != CGROUP_TYPE_THREADED) {
        fprintf(stderr, "expected a threaded cgroup at %s\n", leaf);
        return 1;
    }

    return 0;
}

/* The server's main thread stays at the service root when a connection
 * thread moves between classes. The helper inherits the latter's cgroup. */
static int service_root(char *root, size_t size, pid_t server)
{
    if (CGROUP_ROOT[0]) {
        int n = snprintf(root, size, "%s/%s", CGROUP_ROOT, CGROUP_SUBTREE);
        return n < 0 || (size_t) n >= size;
    }

    char path[64];
    char line[PATH_MAX];
    snprintf(path, sizeof(path), "/proc/%ld/cgroup", (long) server);
    FILE *file = fopen(path, "r");
    if (!file)
        return 1;

    int result = 1;
    while (fgets(line, sizeof(line), file)) {
        if (strncmp(line, "0::/", 4) != 0)
            continue;
        char *relative = line + 3;
        char *newline = strchr(relative, '\n');
        if (!newline)
            break;
        *newline = '\0';
        if (strstr(relative, "/../") || strcmp(relative, "/..") == 0)
            break;
        int n = snprintf(root, size, "%s%s/%s", CGROUP_MOUNT,
                         strcmp(relative, "/") == 0 ? "" : relative,
                         CGROUP_SUBTREE);
        result = n < 0 || (size_t) n >= size;
        break;
    }
    fclose(file);
    return result;
}

int main(int argc, char **argv)
{
    if (argc != 4) {
        fprintf(stderr,
                "usage: %s <hw|lw|server> "
                "<weight> <pid-or-tid>\n",
                argv[0]);
        return 2;
    }

    const char *placement = argv[1];
    const char *weight_string = argv[2];
    const char *id_string = argv[3];

    char *weight_end = NULL;
    char *id_end = NULL;

    errno = 0;

    long weight =
        strtol(weight_string, &weight_end, 10);

    if (errno != 0 ||
        weight_string[0] < '0' || weight_string[0] > '9' ||
        (weight_string[0] == '0' && weight_string[1]) ||
        *weight_end ||
        weight < 0 ||
        weight > 10000) {
        fprintf(stderr,
                "expected a decimal weight from 0 through 10000\n");
        return 2;
    }

    errno = 0;

    long id =
        strtol(id_string, &id_end, 10);

    if (errno != 0 ||
        id_string[0] < '1' || id_string[0] > '9' ||
        *id_end ||
        id <= 0 || id > INT_MAX) {
        fprintf(stderr, "invalid pid/tid\n");
        return 2;
    }

    if (geteuid() != 0) {
        fprintf(stderr, "mariadb-cgmv needs setuid root\n");
        return 1;
    }

    /* Only the calling server or one of its threads may be moved. */
    pid_t server = getppid();
    char path[PATH_MAX];
    struct stat owner;
    snprintf(path, sizeof(path), "/proc/%ld", (long) server);
    /* A container may run mariadbd as PID 1. */
    if (server <= 0 || stat(path, &owner) || owner.st_uid != getuid()) {
        fprintf(stderr, "invalid parent process\n");
        return 2;
    }
    if (weight == 0) {
        if (!CGROUP_ROOT[0] || strcmp(placement, "server") || id != server)
            return 2;
    } else if ((strcmp(placement, CGROUP_HW) && strcmp(placement, CGROUP_LW)) ||
               syscall(SYS_tgkill, server, id, 0) != 0) {
        fprintf(stderr, "expected a valid class and a thread of the parent\n");
        return 2;
    }

    char root[PATH_MAX];
    struct statfs fs;
    if (service_root(root, sizeof(root), server) || root[0] != '/' ||
        statfs(root, &fs) || fs.f_type != CGROUP2_SUPER_MAGIC) {
        fprintf(stderr, "cannot resolve the MariaDB cgroup-v2 root\n");
        return 1;
    }

    if (weight == 0) {
        if (make_control_path(path, sizeof(path), root, "cgroup.procs"))
            return 1;
        return write_str(path, id_string);
    }

    char parent[PATH_MAX];
    char leaf[PATH_MAX];
    if (make_control_path(parent, sizeof(parent), root, placement))
        return 1;
    int n = snprintf(leaf, sizeof(leaf), "%s/t%ld", parent, id);
    if (n < 0 || (size_t) n >= sizeof(leaf) || prepare_leaf(leaf, parent))
        return 1;
    if (make_control_path(path, sizeof(path), leaf, "cpu.weight") ||
        write_str(path, weight_string) ||
        make_control_path(path, sizeof(path), leaf, "cgroup.threads"))
        return 1;
    return write_str(path, id_string);
}
