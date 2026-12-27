#include <stdio.h>
#include <signal.h>
#include <assert.h>
#include <unistd.h>
#include <libgen.h>
#include <limits.h>
#include <inttypes.h>
#include <fcntl.h>
#include <time.h>
#include <numa.h>
#include <bpf/bpf.h>
#include <scx/common.h>
#include "scx_weightedcg.h"
#include "scx_weightedcg.bpf.skel.h"
#include <stddef.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>
#include <dirent.h>
#include <sys/stat.h>


#ifndef FILEID_KERNFS
#define FILEID_KERNFS		0xfe
#endif

const char help_fmt[] =
"A flattened cgroup hierarchy sched_ext scheduler.\n"
"\n"
"See the top-level comment in .bpf.c for more details.\n"
"\n"
"Usage: %s [-G GUARD_MS] [-r LIST] [-v]\n"
"\n"
"  -G GUARD_MS   Starvation guard: touch a background task that has been runnable for\n"
"                GUARD_MS (default 10000, max 20000, 0 = off)\n"
"  -r LIST       The cgroups of the time-sensitive tier, separated by commas. NAME: the cgroup NAME\n"
"                and everything below it. NAME*: the same for every name that starts\n"
"                with NAME. -TEXT: not if a name contains TEXT. Default:\n"
"                " SENS_NAMES_DEFAULT "\n"
"  -v            Print libbpf debug messages\n"
"  -h            Display this help and exit\n";

static bool verbose;
static volatile int exit_req;

static int libbpf_print_fn(enum libbpf_print_level level, const char *format, va_list args)
{
	if (level == LIBBPF_DEBUG && !verbose)
		return 0;
	return vfprintf(stderr, format, args);
}

static void sigint_handler(int dummy)
{
	exit_req = 1;
}

/* Parse the list of -r into the program's constants. */
static int set_names(struct scx_weightedcg_bpf *skel, const char *list)
{
	unsigned int n = 0;

	while (*list) {
		size_t len = strcspn(list, ",");
		struct cg_name *e = (struct cg_name *)&skel->rodata->sens_names[n];
		bool exclude = *list == '-';
		bool prefix = !exclude && len && list[len - 1] == '*';
		size_t n_chars = len - exclude - prefix;

		if (n == NAMES_MAX || len <= exclude + prefix || n_chars >= sizeof(e->name)) {
			fprintf(stderr, "-r: expected at most %d names of 1..%zu characters\n",
				NAMES_MAX, sizeof(e->name) - 1);
			return -1;
		}
		memcpy(e->name, list + exclude, n_chars);
		e->match = exclude ? MATCH_EXCLUDE : prefix ? MATCH_PREFIX : MATCH_WHOLE;
		n++;
		list += len + (list[len] == ',');
	}
	return 0;
}

/* The rule of cgroup_named() in the BPF program: 1 time-sensitive, -1 excluded, 0 neither */
static int cgroup_named(const struct cg_name *e, const char *name)
{
	int cls = 0;

	for (int i = 0; i < NAMES_MAX && e[i].name[0]; i++) {
		if (e[i].match == MATCH_EXCLUDE && strstr(name, e[i].name))
			return -1;
		if ((e[i].match == MATCH_WHOLE && !strcmp(name, e[i].name)) ||
		    (e[i].match == MATCH_PREFIX && !strncmp(name, e[i].name, strlen(e[i].name))))
			cls = 1;
	}
	return cls;
}

static bool has_tasks(const char *cgroup)
{
	char path[PATH_MAX], line[64];
	bool ret = false;
	FILE *f;

	snprintf(path, sizeof(path), "%s/cgroup.events", cgroup);
	f = fopen(path, "r");
	while (f && !ret && fgets(line, sizeof(line), f))
		ret = !strcmp(line, "populated 1\n");
	if (f)
		fclose(f);
	return ret;
}

/*
 * The kernel shows the scheduler only cgroups with the cpu controller. Without it, the
 * tasks of a time-sensitive cgroup run in the background, so warn once about each.
 */
static void warn_no_cpu_controller(const struct cg_name *names, const char *cgroup)
{
	static ino_t warned[16];
	static unsigned int nr_warned;
	char path[PATH_MAX];
	struct dirent *d;
	struct stat st;
	DIR *dir = opendir(cgroup);

	usleep(1000);	/* the loader is time-sensitive: let others run in between */
	while (dir && nr_warned < 16 && (d = readdir(dir))) {
		bool known = false;
		int cls;

		if (d->d_type != DT_DIR || d->d_name[0] == '.' ||
		    snprintf(path, sizeof(path), "%s/%s/cpu.weight", cgroup, d->d_name) >= (int)sizeof(path))
			continue;
		cls = cgroup_named(names, d->d_name);
		if (cls > 0 && access(path, F_OK)) {
			*strrchr(path, '/') = '\0';
			for (unsigned int i = 0; i < nr_warned; i++)
				known |= warned[i] == d->d_ino;
			if (!known && has_tasks(path)) {
				warned[nr_warned++] = d->d_ino;
				fprintf(stderr, "WARNING: %s has no cpu controller, so its tasks run in the background: "
					"echo +cpu > %s/cgroup.subtree_control\n", path, cgroup);
			}
		} else if (!cls) {
			*strrchr(path, '/') = '\0';
			if (!stat(path, &st) && st.st_nlink > 2)	/* it has children */
				warn_no_cpu_controller(names, path);
		}
	}
	if (dir)
		closedir(dir);
}

static inline double ns_to_s(uint64_t ns) { return (double)ns / 1e9; }

static inline double avg_ms(uint64_t sum, uint64_t cnt) { return cnt ? ( (double)sum / cnt / 1e6 ) : 0; }

static inline double ns_to_ms(uint64_t ns) { return ns ? ( (double)ns / 1e6 ) : 0; }

static void init_cpu_numa_nodes(struct scx_weightedcg_bpf *skel)
{
	int cpu;

	for (cpu = 0; cpu < MAX_CPUS; cpu++)
		skel->rodata->cpu_numa_node[cpu] = NUMA_NO_NODE;

	if (numa_available() < 0) {
		fprintf(stderr, "NUMA topology unavailable; using global CPU selection\n");
		return;
	}

	for (cpu = 0; cpu < skel->rodata->nr_cpus; cpu++)
		skel->rodata->cpu_numa_node[cpu] = numa_node_of_cpu(cpu);
}

static void read_cgrp_stats(struct scx_weightedcg_bpf *skel) 
{
	int fd = bpf_map__fd(skel->maps.cgrp_stats);
	struct cgrp_stats val;
	__u64 key = 0, next;

	for (;;) {
		if (bpf_map_get_next_key(fd, &key, &next) != 0) break;
		if (bpf_map_lookup_elem(fd, &next, &val) == 0) 
		{
			if ( strcmp(val.name, "session") != 0 )
			{
				if ( val.sens_class )
				{
					printf("CGRP LAT   name:%6s   sens:%6u weight:%6u idle cnt:%4lluk idle avg:%6.4f idle max:%6.2f bg cnt:%4lluk bg avg:%6.4f bg max:%6.2f sens cnt:%4lluk sens avg:%6.2f sens max:%6.2f\n",
						val.name,
						val.sens_class,
						val.weight,
						(unsigned long long)(val.enq_idle_cnt / 1000),
						avg_ms(val.enq_idle_sum_ns, val.enq_idle_cnt),
						ns_to_ms(val.enq_idle_max),
						(unsigned long long)(val.enq_bg_cnt / 1000),
						avg_ms(val.enq_bg_sum_ns, val.enq_bg_cnt),
						ns_to_ms(val.enq_bg_max),
						(unsigned long long)(val.enq_sens_cnt / 1000),
						avg_ms(val.enq_sens_sum_ns, val.enq_sens_cnt),
						ns_to_ms(val.enq_sens_max)
					);
				}
				else 
				{
					printf("CGRP LAT   name:%6s   sens:%6u weight:%6u  enq: %6llu  dp:%6llu dp avg:%6.4f  dp max:%6.2f move cnt:%6llu\n",
						val.name,
						val.sens_class,
						val.weight,
						(unsigned long long)val.enq_cnt,
						(unsigned long long)val.lat_cnt,
						avg_ms(val.lat_sum_ns, val.lat_cnt),
						ns_to_ms(val.lat_max),
						val.move_lat_cnt
					);
				}
			}
		}
		key = next;
	}
}


static float read_cpu_util(__u64 *last_sum, __u64 *last_idle)
{
	FILE *fp;
	char buf[4096];
	char *line, *cur = NULL, *tok;
	__u64 sum = 0, idle = 0;
	__u64 delta_sum, delta_idle;
	int idx;

	fp = fopen("/proc/stat", "r");
	if (!fp) {
		perror("fopen(\"/proc/stat\")");
		return 0.0;
	}

	if (!fgets(buf, sizeof(buf), fp)) {
		perror("fgets(\"/proc/stat\")");
		fclose(fp);
		return 0.0;
	}
	fclose(fp);

	line = buf;
	for (idx = 0; (tok = strtok_r(line, " \n", &cur)); idx++) {
		char *endp = NULL;
		__u64 v;

		if (idx == 0) {
			line = NULL;
			continue;
		}
		v = strtoull(tok, &endp, 0);
		if (!endp || *endp != '\0') {
			fprintf(stderr, "failed to parse %dth field of /proc/stat (\"%s\")\n",
				idx, tok);
			continue;
		}
		sum += v;
		if (idx == 4)
			idle = v;
	}

	delta_sum = sum - *last_sum;
	delta_idle = idle - *last_idle;
	*last_sum = sum;
	*last_idle = idle;

	return delta_sum ? (float)(delta_sum - delta_idle) / delta_sum : 0.0;
}

static void read_stats(struct scx_weightedcg_bpf *skel, __u64 *stats)
{
	__u64 cnts[STAT_NR][skel->rodata->nr_cpus];
	__u32 idx;

	memset(stats, 0, sizeof(stats[0]) * STAT_NR);

	for (idx = 0; idx < STAT_NR; idx++) {
		int ret, cpu;

		ret = bpf_map_lookup_elem(bpf_map__fd(skel->maps.stats),
					  &idx, cnts[idx]);
		if (ret < 0)
			continue;
		for (cpu = 0; cpu < skel->rodata->nr_cpus; cpu++)
			stats[idx] += cnts[idx][cpu];
	}
}

#if LOCK_HINTING
#define POSTGRES_RB_PATH "/sys/fs/bpf/postgres_rb"

/*
 * Pin postgres_rb, replacing the pin of a previous run. Called only after
 * the scheduler is attached: a second loader, which the kernel refuses while
 * a scheduler runs, must not take the pin away from the running scheduler.
 */
static int pin_postgres_rb(struct scx_weightedcg_bpf *skel)
{
	const char *path = POSTGRES_RB_PATH;
	int err;

	if (unlink(path) != 0 && errno != ENOENT) {
		fprintf(stderr, "ERROR: unlink(%s) failed: %s\n",
			path, strerror(errno));
		return -errno;
	}

	err = bpf_map__pin(skel->maps.postgres_rb, path);
	if (err) {
		fprintf(stderr, "ERROR: bpf_map__pin(%s) failed: %d\n", path, err);
		return err;
	}

	if (chmod("/sys/fs/bpf", 0777) != 0) {
		fprintf(stderr, "ERROR: chmod(%s, 0777) failed: %s\n",
			"/sys/fs/bpf", strerror(errno));
		return errno;
	}

	if (chmod(path, 0777) != 0) {
		fprintf(stderr, "ERROR: chmod(%s, 0777) failed: %s\n",
			path, strerror(errno));
		return errno;
	}

	return 0;
}

static __u32 map_id(int fd)
{
	struct bpf_map_info info = {};
	__u32 len = sizeof(info);

	return bpf_obj_get_info_by_fd(fd, &info, &len) ? 0 : info.id;
}

/*
 * Remove the pin if it is still our map. The pin of another loader stays:
 * the pin always belongs to the scheduler that runs.
 */
static void unpin_postgres_rb(struct scx_weightedcg_bpf *skel)
{
	__u32 id = map_id(bpf_map__fd(skel->maps.postgres_rb));
	int fd = bpf_obj_get(POSTGRES_RB_PATH);

	if (fd < 0)
		return;
	if (id && map_id(fd) == id && unlink(POSTGRES_RB_PATH) != 0)
		fprintf(stderr, "WARNING: unlink(%s) failed: %s\n",
			POSTGRES_RB_PATH, strerror(errno));
	close(fd);
}
#endif

int main(int argc, char **argv)
{
	struct scx_weightedcg_bpf *skel;
	struct bpf_link *link;
	struct timespec intv_ts = { .tv_sec = 2, .tv_nsec = 0 };
	bool dump_cgrps = false;
	__u64 last_cpu_sum = 0, last_cpu_idle = 0;
	__u64 last_stats[STAT_NR] = {};
	unsigned long seq = 0;
	__s32 opt;
	__u64 ecode;
	unsigned long starve_guard_ms = 10000;
	const char *sens_names = SENS_NAMES_DEFAULT;

	while ((opt = getopt(argc, argv, "G:r:vh")) != -1) {
		char *end;

		switch (opt) {
		case 'G':
			errno = 0;
			starve_guard_ms = strtoul(optarg, &end, 0);
			/* the kernel ejects at 30 s; an empty value is no number, not 0 */
			if (errno || end == optarg || *end || starve_guard_ms > 20000) {
				fprintf(stderr, "-G: expected 0..20000 ms\n");
				return 1;
			}
			break;
		case 'r':
			sens_names = optarg;
			break;
		case 'v':
			verbose = true;
			break;
		default:
			fprintf(stderr, help_fmt, basename(argv[0]));
			return opt != 'h';
		}
	}

	assert( 0 == system("./clear_traces.sh") );

	libbpf_set_print(libbpf_print_fn);
	signal(SIGINT, sigint_handler);
	signal(SIGTERM, sigint_handler);
restart:
	skel = SCX_OPS_OPEN(weightedcg_ops, scx_weightedcg_bpf);

	skel->rodata->nr_cpus = libbpf_num_possible_cpus();
	assert(skel->rodata->nr_cpus > 0);
	assert(skel->rodata->nr_cpus <= MAX_CPUS);
	skel->rodata->loader_tgid = getpid();
	skel->rodata->starve_guard_ms = starve_guard_ms;
	if (set_names(skel, sens_names))
		return 1;
	init_cpu_numa_nodes(skel);
	skel->struct_ops.weightedcg_ops->flags |=
		__COMPAT_ENUM_OR_ZERO("scx_ops_flags", "SCX_OPS_BUILTIN_IDLE_PER_NODE");

	skel->rodata->cgrp_slice_ns = __COMPAT_ENUM_OR_ZERO("scx_public_consts", "SCX_SLICE_DFL");
    skel->rodata->task_slice_ns = __COMPAT_ENUM_OR_ZERO("scx_public_consts", "SCX_SLICE_DFL");


	printf("slice=%.1lfms intv=%.1lfs dump_cgrps=%d starve_guard=%lums",
	       (double)skel->rodata->task_slice_ns / 1000000.0,
	       (double)intv_ts.tv_sec + (double)intv_ts.tv_nsec / 1000000000.0,
	       dump_cgrps, starve_guard_ms);

	SCX_OPS_LOAD(skel, weightedcg_ops, scx_weightedcg_bpf, uei);
	link = SCX_OPS_ATTACH(skel, weightedcg_ops, scx_weightedcg_bpf);
	skel->bss->attached = true;
#if LOCK_HINTING
	if (pin_postgres_rb(skel)) {
		bpf_link__destroy(link);
		return 1;
	}
#endif

	while (!exit_req && !UEI_EXITED(skel, uei)) {
		__u64 acc_stats[STAT_NR];
		__u64 stats[STAT_NR];
		float cpu_util;
		int i;

		cpu_util = read_cpu_util(&last_cpu_sum, &last_cpu_idle);

		read_stats(skel, acc_stats);
		for (i = 0; i < STAT_NR; i++)
			stats[i] = acc_stats[i] - last_stats[i];

		memcpy(last_stats, acc_stats, sizeof(acc_stats));

		printf("\n[SEQ %6lu cpu=%5.1lf hweight_gen=%" PRIu64 "]\n",
		       seq++, cpu_util * 100.0, skel->data->hweight_gen);
		printf("RUNNING     act:%6llu  deact:%6llu global:%6llu local:%6llu\n",
		       stats[STAT_ACT],
		       stats[STAT_DEACT],
		       stats[STAT_GLOBAL],
		       stats[STAT_LOCAL]);
		printf("CGRP ENQ  cache:%6llu update:%6llu   skip:%6llu  race:%6llu\n",
		       stats[STAT_HWT_CACHE],
		       stats[STAT_HWT_UPDATES],
		       stats[STAT_HWT_SKIP],
		       stats[STAT_HWT_RACE]);
		printf("ENQUEUE    skip:%6llu   race:%6llu kworkr:%6llu  napi:%6llu  softirq:%6llu  wq worker:%6llu  kthread:%6llu\n",
		       stats[STAT_ENQ_SKIP],
		       stats[STAT_ENQ_RACE],
			   stats[STAT_ENQ_IRQ],
			   stats[STAT_ENQ_NAPI],
			   stats[STAT_ENQ_KSOFTIRQD],
			   stats[STAT_ENQ_WQ_WORKER],
			   stats[STAT_ENQ_KTHREAD]);
		printf("DISPATCH   keep:%6llu expire:%6llu  empty:%6llu  gone:%6llu\n",
		       stats[STAT_CNS_KEEP],
		       stats[STAT_CNS_EXPIRE],
		       stats[STAT_CNS_EMPTY],
		       stats[STAT_CNS_GONE]);
		printf("PICK NEXT  next:%6llu  empty:%6llu nocgrp:%6llu  gone:%6llu     race:%6llu       fail:%6llu aff-fail:%6llu\n",
		       stats[STAT_PNC_NEXT],
		       stats[STAT_PNC_EMPTY],
		       stats[STAT_PNC_NO_CGRP],
		       stats[STAT_PNC_GONE],
		       stats[STAT_PNC_RACE],
		       stats[STAT_PNC_FAIL],
			   stats[STAT_PNC_AFFINITY]);
		printf("BAD      remove:%6llu\n",
		       acc_stats[STAT_BAD_REMOVAL]);
		printf("SENS     direct:%6llu\n", stats[STAT_DIRECT_SENS]);
		printf("WQ         hint:%6llu  reuse:%6llu\n", stats[STAT_WQ_HINT], stats[STAT_WQ_REUSE]);
		printf("BG    partition:%6llu\n", stats[STAT_PARTITION]);
		printf("STARVE   guard:%6llu  touch:%6llu\n",
		       acc_stats[STAT_STARVE_GUARD],
		       acc_stats[STAT_STARVE_TOUCH]);
		printf("SELFMOVE  hold:%6llu release:%6llu\n",
		       acc_stats[STAT_SELF_DEMOTE_HOLD],
		       acc_stats[STAT_SELF_DEMOTE_RELEASE]);

#if LOCK_HINTING
		printf("LOCK HINT drain:%6llu fail:%6llu msg:%6llu conflict:%6llu boost:%6llu dispatch:%6llu\n",
		       acc_stats[STAT_LOCK_HINT_DRAIN],
		       acc_stats[STAT_LOCK_HINT_DRAIN_FAIL],
		       acc_stats[STAT_LOCK_HINT_MSG],
		       acc_stats[STAT_LOCK_HINT_CONFLICT],
		       acc_stats[STAT_LOCK_HINT_BOOST],
		       acc_stats[STAT_LOCK_HINT_DISPATCH_BOOST]);
#endif

		read_cgrp_stats( skel );
		
		fflush(stdout);
		if (seq % 5 == 1)
			warn_no_cpu_controller((const struct cg_name *)skel->rodata->sens_names, "/sys/fs/cgroup");

		nanosleep(&intv_ts, NULL);
	}

#if LOCK_HINTING
	unpin_postgres_rb(skel);
#endif
	bpf_link__destroy(link);
	ecode = UEI_REPORT(skel, uei);
	scx_weightedcg_bpf__destroy(skel);

	if (UEI_ECODE_RESTART(ecode))
		goto restart;

#if DUMP_TRACES
	assert( 0 == system("./dump_traces.sh") );
#endif

	return 0;
}