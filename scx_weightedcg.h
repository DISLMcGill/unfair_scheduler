#ifndef __SCX_WEIGHTEDCG_H
#define __SCX_WEIGHTEDCG_H

/*
 * Opt-in PostgreSQL lock hints. We keep this disabled by default so builds
 * without -DLOCK_HINTING=1 retain the scheduler's existing behavior.
 */
#ifndef LOCK_HINTING
#define LOCK_HINTING 0
#endif

enum {
	HWEIGHT_ONE		= 1LLU << 16,
};

/*
 * -r: the cgroups of the time-sensitive tier, each with everything below it.
 * The first name[0] == 0 ends the list.
 */
#define NAMES_MAX	16	/* a power of two */
/* users create cgroups with any name below user.slice */
#define SENS_NAMES_DEFAULT "hw,hw_*,sensitive,sensitive_*,-user.slice"

enum name_match {
	MATCH_WHOLE,
	MATCH_PREFIX,		/* NAME* */
	MATCH_EXCLUDE,		/* -NAME: any part of the name */
};

struct cg_name {
	char name[64];		/* CGROUP_NAME_LEN */
	__u32 match;
};

enum stat_idx {
	STAT_ACT,
	STAT_DEACT,
	STAT_LOCAL,
	STAT_GLOBAL,

	STAT_HWT_UPDATES,
	STAT_HWT_CACHE,
	STAT_HWT_SKIP,
	STAT_HWT_RACE,

	STAT_ENQ_SKIP,
	STAT_ENQ_RACE,
	STAT_ENQ_IRQ,
	STAT_ENQ_KSOFTIRQD,
	STAT_ENQ_NAPI,
	STAT_ENQ_WQ_WORKER,
	STAT_ENQ_KTHREAD,

	STAT_CNS_KEEP,
	STAT_CNS_EXPIRE,
	STAT_CNS_EMPTY,
	STAT_CNS_GONE,

	STAT_PNC_NO_CGRP,
	STAT_PNC_NEXT,
	STAT_PNC_EMPTY,
	STAT_PNC_GONE,
	STAT_PNC_RACE,
	STAT_PNC_FAIL,
	STAT_PNC_AFFINITY,

	STAT_BAD_REMOVAL,
	STAT_DIRECT_SENS,
	STAT_WQ_HINT,
	STAT_WQ_REUSE,
	STAT_PARTITION,
	STAT_STARVE_GUARD,		/* starved background tasks moved by the guard timer */
	STAT_STARVE_TOUCH,		/* starved background tasks switched in and preempted at once */
	STAT_SELF_DEMOTE_HOLD,		/* time-sensitive tasks that moved themselves to background, held for a moment */
	STAT_SELF_DEMOTE_RELEASE,	/* ... and demoted after their cgroup write */

#if LOCK_HINTING
	STAT_LOCK_HINT_DRAIN,
	STAT_LOCK_HINT_DRAIN_FAIL,
	STAT_LOCK_HINT_MSG,
	STAT_LOCK_HINT_CONFLICT,
	STAT_LOCK_HINT_BOOST,
	STAT_LOCK_HINT_DISPATCH_BOOST,
#endif

	STAT_NR,
};

#define MAX_CPUS      1024
#define NUMA_NO_NODE  (-1)
#define CPU_MASK_BITS MAX_CPUS
#define MASK_WORDS    ((CPU_MASK_BITS + 63) / 64)

struct cgrp_stats {
	char  name[8];

	__u64 first_enq_ts;   	// 0 ==> not armed

	__u64 lat_sum_ns;     	// accumulated activation latency
    __u64 lat_cnt;        	// number of dispatches
	__u64 lat_max;			// max latency encountered

	__u64 enq_idle_sum_ns;
    __u64 enq_idle_cnt;
	__u64 enq_idle_max;

	__u64 enq_bg_sum_ns;
    __u64 enq_bg_cnt;
	__u64 enq_bg_max;

	__u64 enq_sens_sum_ns;
    __u64 enq_sens_cnt;
	__u64 enq_sens_max;

	__u64 enq_cnt;

	__u64 move_lat_sum_ns;
	__u64 move_lat_cnt;

	u8  sens_class;    		// 1 = time-sensitive, 0 = background
	u32			weight;
};

#ifndef DIR_ENQ
#define DIR_ENQ 1
#endif

#ifndef DEBUG
#define DEBUG 0
#endif

#ifndef SENS_VTIME
#define SENS_VTIME 1
#endif

#ifndef SENS_ACTIVE_CHECK
#define SENS_ACTIVE_CHECK 1
#endif

#ifndef WEIGHTED_FALLBACK_DSQ
#define WEIGHTED_FALLBACK_DSQ 1
#endif

#ifndef PIN_TASKS
#define PIN_TASKS 1
#endif

#ifndef CGROUP_NAME_LEN
#define CGROUP_NAME_LEN 64
#endif

#ifndef DUMP_TRACES
#define DUMP_TRACES 0
#endif

#if DEBUG
#define log(fmt, sens_class, ...) if ( sens_class == 2 ) bpf_printk(fmt, ##__VA_ARGS__)
#else
#define log(fmt, sens_class, ...)
#endif

#endif
