#include <scx/common.bpf.h>
#include "scx_weightedcg.h"

/*
* Maximum amount of retries to find a valid cgroup.
*/
enum {
    FALLBACK_DSQ		= 0,
    CGROUP_MAX_RETRIES	= 8,
};

char _license[] SEC("license") = "GPL";

const volatile u32 nr_cpus;	/* !0 for veristat, set during init */
const volatile u64 cgrp_slice_ns;
const volatile u64 task_slice_ns;
const volatile s32 cpu_numa_node[MAX_CPUS];
const volatile u32 loader_tgid;	/* the loader process, time-sensitive */

const volatile u32 starve_guard_ms = 10000;	/* starvation guard threshold, 0 = off */
const volatile struct cg_name sens_names[NAMES_MAX];	/* which cgroups are time-sensitive */
u64 hz_jiffies0, hz_ms0;	/* kernel_hz(): jiffies and time at init */

#define GUARD_TICK_NS		(5000ULL * 1000 * 1000)	/* timer period; touch by threshold + 5 s */
#define GUARD_SCAN_MAX		4096	/* tasks inspected per DSQ and tick */
#define GUARD_MAX_TOUCH		1024	/* tasks touched per tick */
#define GUARD_RCU_SLICE_NS	(1000ULL * 1000)	/* ends at the next scheduler tick */
#define GUARD_RCU_TICK_NS	(20ULL * 1000 * 1000)	/* timer period while more tasks wait for such a run */
#define GUARD_MAX_CGROUPS	16384	/* cgroups inspected per tick */

/*
 * scx_bpf_dsq_move_to_local() gained @enq_flags in Linux 7.1 as the new kfunc
 * scx_bpf_dsq_move_to_local___v2(), and the compat macro of
 * tools/sched_ext/include changed from one to two arguments with it. Declare
 * both kfuncs under our own names, so that the scheduler builds against the
 * sched_ext headers before and after 7.1.
 * libbpf resolves a kfunc by its name up to the last "___".
 */
bool scx_bpf_dsq_move_to_local___ufs_v1(u64 dsq_id) __ksym __weak;
bool scx_bpf_dsq_move_to_local___v2___ufs_v2(u64 dsq_id, u64 enq_flags) __ksym __weak;

static __always_inline bool ufs_dsq_move_to_local(u64 dsq_id)
{
    if (bpf_ksym_exists(scx_bpf_dsq_move_to_local___v2___ufs_v2))
        return scx_bpf_dsq_move_to_local___v2___ufs_v2(dsq_id, 0);
    return scx_bpf_dsq_move_to_local___ufs_v1(dsq_id);
}

#if SENS_VTIME
/* time-sensitive tasks waiting for a CPU that runs time-sensitive tasks, in vtime order: one DSQ per CPU */
#define SENS_DSQ_BASE	(1ULL << 56)
#define SENS_STEAL_NS	(100ULL * 1000 * 1000)	/* longest wait for the CPU of a boosted holder */
#define SENS_CHARGE_MIN	4	/* weight factors are capped to 1/SENS_CHARGE_MIN..SENS_CHARGE_MAX: */
#define SENS_CHARGE_MAX	64	/* a ratio of 256 bounds the wait */

static __always_inline u64 sens_dsq(u32 cpu)
{
    return SENS_DSQ_BASE | cpu;
}

static __always_inline bool is_sens_dsq(u64 dsq_id)
{
    return (dsq_id & ~(u64)(MAX_CPUS - 1)) == SENS_DSQ_BASE;
}

/* not in older kernels */
void scx_bpf_dsq_reenq___ufs(u64 dsq_id, u64 reenq_flags) __ksym __weak;
#endif

const u32 NR_CPUS_LOG = 96;
#if SENS_ACTIVE_CHECK
const u64 BG_ACTIVE_SLICE_NS = 20000ULL;
#endif
u64 cvtime_now;
#if WEIGHTED_FALLBACK_DSQ
u64 fallback_vtime_now;
#endif

/* Assignment counts describe contention only in pinned mode. Preserve
 * the independent boost policy when lock hints are enabled. */
#define SHARED_FOREGROUND (PIN_TASKS && !LOCK_HINTING)
#define LOCAL_PARTITIONS (WEIGHTED_FALLBACK_DSQ && PIN_TASKS && SENS_ACTIVE_CHECK && !LOCK_HINTING && !DEBUG)

UEI_DEFINE(uei);

bool attached;	/* set by the loader once the scheduler is enabled */

/*
 * Report a failed init_task() or cgroup_init() with scx_bpf_error(), but only while loading.
 * While loading, the message names the failing step (the load fails either way). Once attached,
 * scx_bpf_error() would eject the scheduler; returning the error is enough: only the new task
 * or cgroup fails, and the scheduler stays loaded.
 */
#define init_error(fmt, args...) do { if (!attached) scx_bpf_error(fmt, ##args); } while (0)

struct {
    __uint(type, BPF_MAP_TYPE_PERCPU_ARRAY);
    __type(key, u32);
    __type(value, u64);
    __uint(max_entries, STAT_NR);
} stats SEC(".maps");

static void stat_inc(enum stat_idx idx)
{
    u32 idx_v = idx;

    u64 *cnt_p = bpf_map_lookup_elem(&stats, &idx_v);
    if (cnt_p)
        (*cnt_p)++;
}

struct cpu_ctx {
    u64			cur_bg_cgid;
    u64			cur_bg_at;

#if LOCAL_PARTITIONS
    u32         fallback_round;
#endif
    u64         sens_cnt;
    u32         sens_bound_pid; /* the last CPU-bound time-sensitive task enqueued again here, and when */
    u64         sens_bound_at;
#if LOCK_HINTING
    u64         pi_boost_cnt;
#endif
    u64         bg_cnt;
    u64         bg_cnt_pending;

    u64 sens_vtime_now; // vtime clock: vtime of the time-sensitive task that last started here
#if SENS_VTIME
    /* the running time-sensitive task, for wakeup preemption (sens_vtime_behind()); sens_run_t0 0: none */
    u64 sens_run_t0;    // when it started (bpf_ktime_get_ns())
    u64 sens_run_v0;    // its vtime then
    u32 sens_run_w;     // its weight and time-sensitive cgroup hweight (sens_charge())
    u32 sens_run_hw;
#endif

    u32 sens_claim_pid; // 0 = free, else pid that reserved this cpu for time-sensitive
    u64 sens_assigned_cnt; // stable time-sensitive task assignments targeting this CPU
    u32 released;       // a higher sched class has the CPU (cpu_release)
    u64 reenq_at;       // when cpu_release() last placed the tasks that wait here again

    /* starvation guard, local_waiting_goes_first(): tasks inserted into this CPU's local DSQ */
    u32 local_waiting_nr;    // tasks that wait in the local DSQ: background ones from select_cpu(), kernel threads
    u64 local_waiting_since; // since when the oldest of them waits (ns)
    u32 guard_no_head;  // time-sensitive tasks must not jump ahead of them (SCX_ENQ_HEAD)
    u64 guard_rcu_tick; // last guard_tick that let a task leave its RCU section here

#if DEBUG
    u64  first_move_ts;         // when we successfully moved that DSQ to local
#endif
};

struct {
    __uint(type, BPF_MAP_TYPE_ARRAY);
    __uint(max_entries, MAX_CPUS);
    __type(key, u32);
    __type(value, struct cpu_ctx);
} cpu_ctx SEC(".maps");

struct cgv_node {
    struct bpf_rb_node	rb_node;
    __u64			cvtime;
    __u64			cgid;
    __u32			gen;		// node_gen of the cgroup when it was created
};

enum named {
	NAMED_NO,
	NAMED_YES,
	NAMED_EXCLUDED,		// and everything below it
};

struct cgrp_ctx {
	u32			nr_active;
	u32			nr_runnable;
	u32			queued;
	u32			weight;
	u32			hweight;
	u32			nr_fallback;	// runnable tasks using weighted fallback
	u64			child_weight_sum;
	u64			sens_weight_sum;	// child_weight_sum of its time-sensitive cgroups only
	u32			sens_hweight;	// share among the time-sensitive cgroups, for the time-sensitive charge
	u64			hweight_gen;
	s64			cvtime_delta;
	u64			tvtime_now;

	u8  sens_class;    		// 1 = time-sensitive, 0 = background
	u8  sens;				// enum named, by the list of -r
	u64 enq_count;        	// monotonic, bumps on every enqueue intent

	/* NULL while the cgroup's node is on a cgv_tree. Freed with the cgroup. */
	struct cgv_node __kptr *node;
	u32 node_gen;		// bumped by cgroup_exit(), nodes of older generations are dropped
};

struct {
    __uint(type, BPF_MAP_TYPE_CGRP_STORAGE);
    __uint(map_flags, BPF_F_NO_PREALLOC);
    __type(key, int);
    __type(value, struct cgrp_ctx);
} cgrp_ctx SEC(".maps");

private(CGV_TREE) struct bpf_spin_lock cgv_tree_lock;
private(CGV_TREE) struct bpf_rb_root cgv_tree_bg __contains(cgv_node, rb_node);
private(CGV_TREE) struct bpf_rb_root cgv_tree_sens __contains(cgv_node, rb_node);


struct task_ctx {
    u64		bypassed_at;    // when the task bypassed the regular scheduling path
    u64     enq_cgid;       // cgroup we credited enq_count to
    
    u32     sel_cls;
    u32     sel_cpu;
    u32     sens_cpu;       // stable CPU assigned to this time-sensitive task

    /* which per-CPU counter (sens_cnt/bg_cnt of which CPU) this task added its 1 to; per task, as only
     * the task knows that. One word (cnt_pack() or CNT_NONE): the 1 is removed from that same counter,
     * and the lock-hint boost can switch it atomically */
    u32     cnt_at;

    u32     last_cpu;       // where it last ran
    u64     slept_exec_ns;  // its sum_exec_runtime when it last slept

#if LOCK_HINTING
    u32     pi_boosted_cpu; // CPU temporarily reserved for PI boost
    u32     pi_waiter_cnt;  // time-sensitive waiters currently boosting this task

    u64     current_cgid;
#endif

    u8      cgrp_sens_class; // base class from cgroup membership
    u8      sens_class;     // effective class, including PI promotion
    u8      orphan;         // counted in nr_orphans

    /* self-demotion: time-sensitive until the task's own cgroup write has returned */
    u8      cgmove_hold;    // CGMOVE_HELD or CGMOVE_RELEASED, 0 = none
    u64     cgmove_hold_at; // when the hold was taken

    /* starvation guard */
    u8      starve_touch;   // moved by the guard: preempt as soon as it runs
    u8      local_waiting;  // counted in local_waiting_nr
    u32     starve_cpu;     // CPU whose pending background slot the guard took
    u32     local_waiting_cpu; // CPU whose local DSQ holds the task

#if WEIGHTED_FALLBACK_DSQ
    /* Keep the fallback flags together before the aligned counters. */
#if LOCAL_PARTITIONS
    u8      in_fallback;    // stays set across slices until the task leaves
#endif
    u8      fallback_weighted; // task is resident in weighted fallback DSQ
    u64     fallback_slice_ns;
#endif

#if DEBUG || SHARED_FOREGROUND || WEIGHTED_FALLBACK_DSQ
    u64 run_start_exec_ns;
#endif

#if SENS_VTIME
    u32 sens_hweight;   // hweight of its time-sensitive cgroup at the last charge, 0 = none
    u32 sens_vtime_cpu; // CPU whose vtime clock dsq_vtime refers to, nr_cpus = none
#if LOCK_HINTING
    u64 sens_queued_at; // when sens_queue() queued it
#endif
#endif

#if DEBUG
    u64 first_enq_ts;     // armed timestamp for enqueue->dispatch latency
    u8  sens_enq_bucket;
#endif
};

struct cls_counters {
    u64 sens; // # time-sensitive cgroups with non-empty DSQ
    u64 bg;   // # background cgroups with non-empty DSQ
};

/* CLUSTER COUNTS START */

struct {
    __uint(type, BPF_MAP_TYPE_ARRAY);
    __uint(max_entries, 1);
    __type(key, u32);
    __type(value, struct cls_counters);
} cls_cnts SEC(".maps");

static __always_inline void cls_inc(u32 is_sens)
{
    u32 k = 0;
    struct cls_counters *c = bpf_map_lookup_elem(&cls_cnts, &k);
    if (!c) return;
    if (is_sens) 
        __sync_fetch_and_add(&c->sens, 1); // lowers to BPF_XADD
    else
        __sync_fetch_and_add(&c->bg, 1);
}

static __always_inline void cls_dec(u32 is_sens)
{
    u32 k = 0;
    struct cls_counters *c = bpf_map_lookup_elem(&cls_cnts, &k);
    if (!c) return;
    if (is_sens)
        __sync_fetch_and_sub(&c->sens, 1);
    else
        __sync_fetch_and_sub(&c->bg, 1);
}

static __always_inline u64 cls_get_sens(void)
{
    u32 k = 0;
    struct cls_counters *c = bpf_map_lookup_elem(&cls_cnts, &k);
    return c ? c->sens : 0;
}

static __always_inline u64 cls_get_bg(void)
{
    u32 k = 0;
    struct cls_counters *c = bpf_map_lookup_elem(&cls_cnts, &k);
    return c ? c->bg : 0;
}

static __always_inline bool increment_enq_count( struct task_ctx *taskc, struct cgrp_ctx *cgc, u64 cgid)
{
    if (!taskc || !cgc) return false;

    // Win once per residency: 0 -> cgid
    if (__sync_val_compare_and_swap(&taskc->enq_cgid, 0, cgid) == 0) 
    {
        u64 old = __sync_fetch_and_add(&cgc->enq_count, 1);
    
        if ( 0 == old )
        {
            cls_inc(cgc->sens_class);
        }

        return true;
    }

    return false;
}

static __always_inline void decrement_enq_count( struct task_ctx *taskc, struct cgrp_ctx *cgc, u64 cgid )
{
    if (!taskc || !cgc ) return;

    u64 task_cgid = taskc->enq_cgid;
    if (!task_cgid)
        return;

    // Win once per residency: cgid -> 0
    u64 enq_cgid = __sync_val_compare_and_swap(&taskc->enq_cgid, task_cgid, 0);

    if ( 0 != enq_cgid && enq_cgid == task_cgid ) 
    {
        // Make sure we decrement the actual cgc which had been incremented (and be move agnostic)
        if ( enq_cgid != cgid )
        {
            log("\tdecrement_enq_count: CGID (%llu) != taskc->enq_cgid (%llu) when decrementing enq_count!", 1, cgid, taskc->enq_cgid);
            struct cgroup *cg = bpf_cgroup_from_id(enq_cgid);
            if ( cg )
            {
                cgc = bpf_cgrp_storage_get(&cgrp_ctx, cg, 0, 0);
                bpf_cgroup_release(cg);
            }
        }

        if ( cgc )
        {
            u64 old = __sync_fetch_and_sub(&cgc->enq_count, 1);
            
            if ( 1 == old )
            {
                cls_dec(cgc->sens_class);
            }
        }
    }
}


/* CLUSTER COUNTS END */


/* PER-CPU ACCOUNTING START */

/* returns the count before the increment */
static __always_inline u64 cnt_inc(struct cpu_ctx *cpuc, u32 cpu, s32 pid, bool is_sens)
{
    u64 old;

    if (!cpuc) return 0;
    if (is_sens) {
        old = __sync_fetch_and_add(&cpuc->sens_cnt, 1);
    }
    else       old = __sync_fetch_and_add(&cpuc->bg_cnt, 1);
    return old;
}

static __always_inline void cnt_inc_pending(struct cpu_ctx *cpuc, u32 cpu)
{
    if (!cpuc) return;
    
    __sync_fetch_and_add(&cpuc->bg_cnt_pending, 1);
}

static __always_inline void cnt_dec_pending(struct cpu_ctx *cpuc, u32 cpu, s32 pid, u64 cgid)
{
    if (!cpuc) {
        scx_bpf_error("cnt_dec_pending: cpuc NULL for cpu %u", cpu);
        return;
    }

    // atomic decrement; returns previous value
    u64 old = __sync_fetch_and_sub(&cpuc->bg_cnt_pending, 1);

    if (old == 0) {
        log("\tcnt_dec_pending: ERROR, cnt PENDING underflow on cpu %u", 0, cpu);
        __sync_fetch_and_add(&cpuc->bg_cnt_pending, 1);
    }
}

static __always_inline void cnt_dec(struct cpu_ctx *cpuc, bool is_sens, u32 cpu, s32 pid, u64 cgid)
{
    if (!cpuc) {
        scx_bpf_error("cnt_dec: cpuc NULL for cpu %u (sens=%u)", cpu, (u32)is_sens);
        return;
    }

    u64 *cnt_ptr = is_sens ? &cpuc->sens_cnt : &cpuc->bg_cnt;

    // atomic decrement; returns previous value
    u64 old = __sync_fetch_and_sub(cnt_ptr, 1);

    if (old == 0) {
        log("\tcnt_dec: ERROR, cnt underflow on cpu %u for pid %d", is_sens, cpu, pid);

        scx_bpf_error("cnt underflow for cpu %u for pid %d (sens=%u)", cpu, pid, (u32)is_sens);
    }
}

enum cpu_runcls { CPU_IDLING = 0, CPU_BG, CPU_SENS };

static __attribute__((noinline)) enum cpu_runcls cpu_cls(u32 cpu, u32 pid)
{  
    struct cpu_ctx *cpuc = bpf_map_lookup_elem(&cpu_ctx, &cpu);
    if (!cpuc) return CPU_BG; // conservative

    if (__sync_fetch_and_add(&cpuc->sens_cnt, 0) )
        return CPU_SENS;

#if LOCK_HINTING
    if (__sync_fetch_and_add(&cpuc->pi_boost_cnt, 0))
        return CPU_SENS;
#endif

    u32 claim_pid = __sync_fetch_and_add(&cpuc->sens_claim_pid, 0);

    if ( claim_pid != 0 && claim_pid != pid )
        return CPU_SENS;

    if (__sync_fetch_and_add(&cpuc->bg_cnt, 0) || __sync_fetch_and_add(&cpuc->bg_cnt_pending, 0))
        return CPU_BG;
    return CPU_IDLING;
}

/* PER-CPU ACCOUNTING END */


/* CPU ASSIGNMENT OF TIME-SENSITIVE TASKS START */

struct cpuset_bits {
    __u64 mask[MASK_WORDS];
    __u32 init;
};

struct sens_task_assignment {
    __u32 cpu;
    __u64 cgid;
    struct cpuset_bits cpuset;  /* the task's mask when it was assigned */
};

struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 65536);
    __type(key, __u32); // pid
    __type(value, struct sens_task_assignment);
} sens_task_assignments SEC(".maps");

static __always_inline void mask_set_cpu(struct cpuset_bits *st, __u32 cpu) {
    __u32 w = cpu >> 6;  // cpu / 64
    __u32 bit = cpu & 63;   // cpu % 64
    if (w >= MASK_WORDS) return;

    st->mask[w] |= 1ull << bit;
}

static __always_inline bool mask_test_cpu(struct cpuset_bits *st, __u32 cpu)
{
    __u32 w = cpu >> 6;  // cpu / 64
    __u32 bit = cpu & 63;   // cpu % 64

    if (w >= MASK_WORDS)
        return false;

    __u64 word = st->mask[w];

    return (word >> bit) & 1ull;
}

/* sets p's CPUs in the zeroed st */
static __always_inline void snapshot_task_mask(const struct task_struct *p,
                                               struct cpuset_bits *st)
{
    u32 cpu;

    bpf_for(cpu, 0, nr_cpus)
        if (bpf_cpumask_test_cpu(cpu, p->cpus_ptr))
            mask_set_cpu(st, cpu);
    st->init = 1;
}

static __always_inline u64 sens_assigned_count(u32 cpu)
{
    struct cpu_ctx *cpuc;

    if (cpu >= nr_cpus)
        return ~0ULL;

    cpuc = bpf_map_lookup_elem(&cpu_ctx, &cpu);
    if (!cpuc)
        return ~0ULL;

    return __sync_fetch_and_add(&cpuc->sens_assigned_cnt, 0);
}

/* a time-sensitive task is assigned to this CPU */
static __always_inline bool cpu_sens_active(struct cpu_ctx *cpuc)
{
    return READ_ONCE(cpuc->sens_assigned_cnt);
}

static __always_inline void sens_assigned_count_inc(u32 cpu)
{
    struct cpu_ctx *cpuc;

    if (cpu >= nr_cpus)
        return;

    cpuc = bpf_map_lookup_elem(&cpu_ctx, &cpu);
    if (cpuc)
        __sync_fetch_and_add(&cpuc->sens_assigned_cnt, 1);
}

static __always_inline void sens_assigned_count_dec(u32 cpu)
{
    struct cpu_ctx *cpuc;
    u64 old;

    if (cpu >= nr_cpus)
        return;

    cpuc = bpf_map_lookup_elem(&cpu_ctx, &cpu);
    if (!cpuc)
        return;

    old = __sync_fetch_and_sub(&cpuc->sens_assigned_cnt, 1);
    if (!old) {
        __sync_fetch_and_add(&cpuc->sens_assigned_cnt, 1);
        log("\trt_assigned_count_dec: underflow on CPU %u", 1, cpu);
    }
}

static bool assignment_cpuset_allows(struct cpuset_bits *st, u32 cpu)
{
    if (!st || !st->init)
        return false;

    return mask_test_cpu(st, cpu);
}

static __always_inline u32 least_assigned_cpu_in_cpuset(struct cpuset_bits *st)
{
    u32 cpu, best_cpu = nr_cpus;
    u64 best_count = ~0ULL;

    bpf_for(cpu, 0, nr_cpus) {
        u64 count;

        if (!assignment_cpuset_allows(st, cpu))
            continue;

        count = sens_assigned_count(cpu);
        if (count < best_count) {
            best_count = count;
            best_cpu = cpu;
            if (!count)
                break;
        }
    }

    return best_cpu;
}

struct sens_balance_ctx {
    u32 moved;
};

static long balance_sens_assignment_cb(void *map, void *key, void *val, void *priv)
{
    u32 *pidp = key;
    struct sens_task_assignment *asn = val;
    struct sens_balance_ctx *ctx = priv;
    u32 src_cpu, dst_cpu;
    u64 src_count, dst_count;

    if (!pidp || !asn || !ctx)
        return 0;

#if DEBUG
    log("\tRT_ASSIGN pid=%u cpu=%u cgid=%llu", 1,
        *pidp, asn->cpu, asn->cgid);

    if (ctx->moved)
        return 0;
#endif

    src_cpu = asn->cpu;
    if (src_cpu >= nr_cpus)
        return 0;

    src_count = sens_assigned_count(src_cpu);
    if (src_count <= 1)
        return 0;

    dst_cpu = least_assigned_cpu_in_cpuset(&asn->cpuset);
    if (dst_cpu >= nr_cpus || dst_cpu == src_cpu)
        return 0;

    dst_count = sens_assigned_count(dst_cpu);
    if (src_count <= dst_count + 1)
        return 0;

    sens_assigned_count_dec(src_cpu);
    sens_assigned_count_inc(dst_cpu);
    asn->cpu = dst_cpu;
    ctx->moved++;

    log("\tbalance_sens_assignments: moved pid %u from CPU %u to CPU %u",
        1, *pidp, src_cpu, dst_cpu);

#if DEBUG
    return 0;
#else
    return 1;
#endif
}

/* A move needs a CPU with at least two assignments more than another one. */
static __noinline bool sens_assigned_unevenly(void)
{
    u64 min = ~0ULL, max = 0;
    u32 cpu;

    bpf_for(cpu, 0, nr_cpus) {
        u64 count = sens_assigned_count(cpu);

        if (count < min)
            min = count;
        if (count > max)
            max = count;
    }
    return max > min + 1;
}

#define SENS_BALANCE_MAX_MOVES 4

static __attribute__((noinline)) void balance_sens_assignments(void)
{
#if DEBUG
    log("\tRT_ASSIGN_DUMP_BEGIN", 1);
#endif

    #pragma clang loop unroll(disable)
    for (u32 move = 0; move < SENS_BALANCE_MAX_MOVES; move++) {
        struct sens_balance_ctx ctx = {};

        /* the walk visits every slot of the map */
        if (!sens_assigned_unevenly())
            break;
        bpf_for_each_map_elem(&sens_task_assignments, balance_sens_assignment_cb, &ctx, 0);
        if (!ctx.moved)
            break;
    }

#if DEBUG
    log("\tRT_ASSIGN_DUMP_END", 1);
#endif
}

/* CPU ASSIGNMENT OF TIME-SENSITIVE TASKS END */

// DUMPING UTILITIES START

#if DEBUG

struct task_vtime_info {
    __u64 cgid;   // cgroup ID (cgrp->kn->id)
    __u64 vtime;  // p->scx.dsq_vtime
};

struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 65536);   // adjust as needed
    __type(key, __u32);           // pid
    __type(value, struct task_vtime_info);
} task_vtime_map SEC(".maps");

struct dump_cgroup_tasks_ctx {
    __u64 target_cgid;
};

static long dump_cgroup_task_cb(void *map, void *key, void *val, void *priv)
{
    __u32 *pidp = key;
    struct task_vtime_info *info = val;
    struct dump_cgroup_tasks_ctx *ctx = priv;

    if (info->cgid != ctx->target_cgid)
        return 0;

    // Channel 0 or sens_class doesn’t matter here; use 0
    log("\tTASK_VTIME cgid=%llu pid=%u vtime=%llu",
        0,
        info->cgid,
        (__u32)*pidp,
        info->vtime);

    return 0;
}

static __always_inline void dump_cgroup_tasks( u32 pid, u64 cgid, u64 vtime )
{
    // 1. Update cur task
    struct task_vtime_info info = {
        .cgid  = cgid,
        .vtime = vtime,
    };
    bpf_map_update_elem(&task_vtime_map, &pid, &info, BPF_ANY);

    // 2. Dump all tasks and their vtime
    struct dump_cgroup_tasks_ctx ctx = {
        .target_cgid = cgid,
    };

    log("TASK_VTIME_DUMP_BEGIN cgid=%llu", 0, cgid);

    bpf_for_each_map_elem(&task_vtime_map, dump_cgroup_task_cb, &ctx, 0);

    log("TASK_VTIME_DUMP_END cgid=%llu", 0, cgid);
}

#endif /* DEBUG */

// DUMPING UTILITIES END

static __always_inline bool cg_name_matches(const volatile struct cg_name *e, const char *name)
{
    u32 last = e->match == MATCH_EXCLUDE ? CGROUP_NAME_LEN : 1;
    u32 i, j;

    bpf_for(i, 0, last) {
        bool match = true;

        /* a whole name also compares the final 0 */
        bpf_for(j, 0, CGROUP_NAME_LEN) {
            char c = e->name[j & (CGROUP_NAME_LEN - 1)];

            if (!c && e->match != MATCH_WHOLE)
                break;
            if (i + j >= CGROUP_NAME_LEN || name[(i + j) & (CGROUP_NAME_LEN - 1)] != c) {
                match = false;
                break;
            }
            if (!c)
                break;
        }
        if (match)
            return true;
        if (!name[i & (CGROUP_NAME_LEN - 1)])
            break;
    }
    return false;
}

/* A listed cgroup and all below it are time-sensitive, but nothing below an excluded one. */
static __noinline u32 cgroup_named(struct cgroup *cgrp)
{
    char name[CGROUP_NAME_LEN] = {};
    struct cgroup *parent;
    u32 cls = NAMED_NO, i;

    if (cgrp->level > 0) {
        parent = bpf_cgroup_ancestor(cgrp, cgrp->level - 1);
        if (parent) {
            struct cgrp_ctx *pcgc = bpf_cgrp_storage_get(&cgrp_ctx, parent, 0, 0);

            if (pcgc)
                cls = pcgc->sens;
            bpf_cgroup_release(parent);
        }
    }
    if (cls == NAMED_EXCLUDED)
        return cls;

    bpf_probe_read_kernel_str(name, sizeof(name), BPF_CORE_READ(cgrp, kn, name));
    bpf_for(i, 0, NAMES_MAX) {
        const volatile struct cg_name *e = &sens_names[i & (NAMES_MAX - 1)];

        if (!e->name[0])
            break;
        if (!cg_name_matches(e, name))
            continue;
        if (e->match == MATCH_EXCLUDE)
            return NAMED_EXCLUDED;
        cls = NAMED_YES;
    }
    return cls;
}

/* kernel threads are time-sensitive, or time-sensitive tasks starve the RCU and sched_ext watchdog kthreads */
static __always_inline bool is_kthread(const struct task_struct *p)
{
    return p->flags & PF_KTHREAD;
}

/* the class without PI promotion: time-sensitive cgroup, kernel thread, or the loader */
static __always_inline u8 task_base_sens_class(const struct task_struct *p,
                                             u8 cgrp_sens_class)
{
    if (cgrp_sens_class || is_kthread(p))
        return 1;
    return loader_tgid && (u32)p->tgid == loader_tgid;
}

// CGROUP STAT UTILS START

struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 16384);
    __type(key, __u64);             // cgid (cgrp->kn->id)
    __type(value, struct cgrp_stats);
} cgrp_stats SEC(".maps");

static void cgrp_enqueue_stat( struct cgroup *cgrp, struct cgrp_ctx* cgc, s32 pid )
{
#if DEBUG
    if ( !cgrp || !cgc ) return;

    u64 cgid = cgrp->kn->id;

    if ( cgid <= 1 ) return; // Ignore default cgroup

    struct cgrp_stats *cg_stat = bpf_map_lookup_elem(&cgrp_stats, &cgid );
    if (!cg_stat) {
        struct cgrp_stats zero = {};
        if (bpf_map_update_elem(&cgrp_stats, &cgid, &zero, BPF_NOEXIST))
        {
            return;
        }
        
        cg_stat = bpf_map_lookup_elem(&cgrp_stats, &cgid);
    
        if (!cg_stat) return;

        bpf_probe_read_kernel_str(cg_stat->name, sizeof(cg_stat->name), cgrp->kn->name);
        cg_stat->weight = cgc->weight;
        cg_stat->sens_class = cgc->sens_class;
    }

    __sync_fetch_and_add( &cg_stat->enq_cnt, 1 );

    // Read atomically
    if ( 0 == __sync_fetch_and_add( &cg_stat->first_enq_ts, 0) )
    {
        //__u64 ts = scx_bpf_now();
        __u64 ts = bpf_ktime_get_ns();

        __sync_val_compare_and_swap( &cg_stat->first_enq_ts, 0, ts );
        log("\tcgrp_enqueue_stat: setting first_enq_ts = %llu for pid %d", cgc->sens_class, ts, pid);
    }
#endif
}

static void cgrp_dispatch_stat( __u64 cgid, struct cgrp_ctx* cgc, struct cpu_ctx *cpuc )
{
#if DEBUG
    if ( !cgc || !cpuc ) return;

    // 1. Store enqueue-dispatch stats
    struct cgrp_stats *cg_stat = bpf_map_lookup_elem(&cgrp_stats, &cgid );
    if (!cg_stat) return;

    // Read atomically
    __u64 ts = __sync_fetch_and_add( &cg_stat->first_enq_ts, 0 );
    if ( ts == 0 ) return; // Not armed

    // Win the race to clear to 0
    if (__sync_val_compare_and_swap( &cg_stat->first_enq_ts, ts, 0 ) != ts )
        return; // Someone else recorded


    //u64 now = scx_bpf_now();
    u64 now = bpf_ktime_get_ns();

    if ( ts > now ) return;
    
    __u64 lat = now - ts;

    log("\tcgrp_dispatch_stat: ts = %llu, now = %llu, bumping count", cgc->sens_class, ts, now);

    __sync_fetch_and_add( &cg_stat->lat_sum_ns, lat );
    __u64 lat_cnt = __sync_fetch_and_add( &cg_stat->lat_cnt, 1 );

    __u64 lat_max = __sync_fetch_and_add( &cg_stat->lat_max, 0 );

    // No floating point types in BPF code
    __u64 lat_ms_int = lat / 1000000;
    __u64 lat_ms_frac = lat % 1000000;

    if ( lat_cnt > 100 && ( lat > lat_max || ( lat / 10000 ) >= 10 ) )
    {
        if ( cgc->sens_class )
            log("\tcgrp_dispatch_stat: lat = %llu.%llu ms (sens_class = %d), NEW MAX!", cgc->sens_class, lat_ms_int, lat_ms_frac, cgc->sens_class);

        __sync_val_compare_and_swap( &cg_stat->lat_max, lat_max, lat );
    }

    // Prep dispatch-running stats
    if ( cpuc->first_move_ts == 0 )
    {
        __sync_fetch_and_add( &cpuc->first_move_ts, now );
    }

#endif
}

static void cgrp_running_stat( __u64 cgid, struct cgrp_ctx* cgc, struct cpu_ctx *cpuc )
{
#if DEBUG
    if ( !cgc || !cpuc ) return;

    struct cgrp_stats *cg_stat = bpf_map_lookup_elem( &cgrp_stats, &cgid );
    if (!cg_stat) return;

    // Read atomically
    u64 ts = __sync_fetch_and_add( &cpuc->first_move_ts, 0 );
    if ( ts == 0 ) return; // Not armed

    // Win the race to clear to 0
    if (__sync_val_compare_and_swap( &cpuc->first_move_ts, ts, 0 ) != ts )
        return; // Someone else recorded

    u64 lat = scx_bpf_now() - ts;

    // Increment the CGRP stats with the CPU stats
    __sync_fetch_and_add( &cg_stat->move_lat_sum_ns, lat );
    __sync_fetch_and_add( &cg_stat->move_lat_cnt, 1 );

#endif
}

static __always_inline void
task_enqueue_stat(struct task_struct *p, struct task_ctx *taskc, u64 cgid, bool is_idle, bool can_kick)
{
#if DEBUG
    if (!p || !taskc)
        return;

    if (p->pid <= 0)
        return;

    struct cgrp_stats *cg_stat = bpf_map_lookup_elem(&cgrp_stats, &cgid);
    if (!cg_stat)
        return;

    if (__sync_fetch_and_add(&taskc->first_enq_ts, 0) == 0) {
        u64 ts = bpf_ktime_get_ns();
        __sync_val_compare_and_swap(&taskc->first_enq_ts, 0, ts);

        if (is_idle)
        {
            taskc->sens_enq_bucket = CPU_IDLING;
        }
        else if (can_kick)
        {
            taskc->sens_enq_bucket = CPU_BG;
        }
        else 
        {
            taskc->sens_enq_bucket = CPU_SENS;
        }
    }
#endif
}

static __always_inline void
task_running_stat(struct task_struct *p, struct task_ctx *taskc,
                   u64 cgid, struct cgrp_ctx *cgc)
{
#if DEBUG
    if (!p || !taskc || !cgc)
        return;

    // Read armed ts from the task
    u64 ts = __sync_fetch_and_add(&taskc->first_enq_ts, 0);
    if (ts == 0)
        return;

    // Win race to consume it once
    if (__sync_val_compare_and_swap(&taskc->first_enq_ts, ts, 0) != ts)
        return;

    u64 now = bpf_ktime_get_ns();
    if (ts > now)
        return;

    u64 lat = now - ts;

    // Attribute to cgroup stats
    struct cgrp_stats *cg_stat = bpf_map_lookup_elem(&cgrp_stats, &cgid);
    if (!cg_stat)
        return;

    u64 *enq_cnt;
    u64 *enq_sum_ns;
    u64 *enq_max;
    
    if ( CPU_IDLING == taskc->sens_enq_bucket )
    {
        enq_cnt = &cg_stat->enq_idle_cnt;
        enq_max = &cg_stat->enq_idle_max;
        enq_sum_ns = &cg_stat->enq_idle_sum_ns;
    }
    else if ( CPU_BG == taskc->sens_enq_bucket)
    {
        enq_cnt = &cg_stat->enq_bg_cnt;
        enq_max = &cg_stat->enq_bg_max;
        enq_sum_ns = &cg_stat->enq_bg_sum_ns;
    }
    else
    {
        enq_cnt = &cg_stat->enq_sens_cnt;
        enq_max = &cg_stat->enq_sens_max;
        enq_sum_ns = &cg_stat->enq_sens_sum_ns;
    }

    __sync_fetch_and_add(enq_sum_ns, lat);
    u64 lat_cnt = __sync_fetch_and_add(enq_cnt, 1);
    u64 lat_max = __sync_fetch_and_add(enq_max, 0);

    if (lat_cnt > 100 && (lat > lat_max || (lat / 10000) >= 1 )) {
        u64 lat_ms_int  = lat / 1000000;
        u64 lat_ms_frac = lat % 1000000;

        log("\t\ttask_running_stat: NEW MAX %u with lat = %llu.%llu ms for pid %d (ts=%llu),", cgc->sens_class, taskc->sens_enq_bucket, lat_ms_int, lat_ms_frac, p->pid, ts);

        __sync_val_compare_and_swap(enq_max, lat_max, lat);
    }
#endif
}


// CGROUP STAT UTILS END

struct {
    __uint(type, BPF_MAP_TYPE_TASK_STORAGE);
    __uint(map_flags, BPF_F_NO_PREALLOC);
    __type(key, int);
    __type(value, struct task_ctx);
} task_ctx SEC(".maps");

// Gets inc'd on weight tree changes to expire the cached hweights
u64 hweight_gen = 1;

static u64 div_round_up(u64 dividend, u64 divisor)
{
    return (dividend + divisor - 1) / divisor;
}

static bool cgv_node_less(struct bpf_rb_node *a, const struct bpf_rb_node *b)
{
    struct cgv_node *cgc_a, *cgc_b;

    cgc_a = container_of(a, struct cgv_node, rb_node);
    cgc_b = container_of(b, struct cgv_node, rb_node);

    return time_before(cgc_a->cvtime, cgc_b->cvtime);
}

#define DUMP_MAX_NODES 16


static __always_inline void dump_bg_tree(void)
{
#if DEBUG
    struct cgv_node *nodes[DUMP_MAX_NODES];
    int i, cnt = 0;
    struct bpf_rb_root *root = &cgv_tree_bg;

    /* 1) Take up to DUMP_MAX_NODES nodes out of the background tree */
    bpf_spin_lock(&cgv_tree_lock);

#pragma clang loop unroll(full)
    for (i = 0; i < DUMP_MAX_NODES; i++) {
        struct bpf_rb_node *rb;
        struct bpf_rb_node *removed;
        struct cgv_node *node;

        rb = bpf_rbtree_first(root);
        if (!rb)
            break;

        removed = bpf_rbtree_remove(root, rb);
        if (!removed)
            break;

        node = container_of(removed, struct cgv_node, rb_node);
        nodes[i] = node;
        cnt++;
    }

    bpf_spin_unlock(&cgv_tree_lock);

    /* 2) Log outside the lock to avoid "function calls under lock" issues */
#pragma clang loop unroll(full)
    for (i = 0; i < DUMP_MAX_NODES; i++) {
        if (i >= cnt)
            break;

        struct cgv_node *node = nodes[i];

        /* First log argument is your "sens_class"/channel; use 0 for background */
        log("TREE_DEBUG_BG[%d] cgid=%llu cvtime=%llu",
            0,          /* sens_class / channel */
            i,
            node->cgid,
            node->cvtime);
    }

    /* 3) Re-insert the nodes to restore the background tree exactly as it was */
    bpf_spin_lock(&cgv_tree_lock);

#pragma clang loop unroll(full)
    for (i = 0; i < DUMP_MAX_NODES; i++) {
        if (i >= cnt)
            break;

        struct cgv_node *node = nodes[i];
        bpf_rbtree_add(root, &node->rb_node, cgv_node_less);
    }

    bpf_spin_unlock(&cgv_tree_lock);
#endif
}

static struct cpu_ctx *find_cpu_ctx(u32 cpu)
{
    struct cpu_ctx *cpuc;
    cpuc = bpf_map_lookup_elem(&cpu_ctx, &cpu);
    if (!cpuc) {
        scx_bpf_error("cpu_ctx lookup failed");
        return NULL;
    }
    return cpuc;
}

#define SCHED_FIFO	1
#define SCHED_RR	2
#define SCHED_DEADLINE	6

/* A higher sched class (RT, DL) has taken @cpu */
static __always_inline bool cpu_released(u32 cpu)
{
    struct cpu_ctx *cpuc = bpf_map_lookup_elem(&cpu_ctx, &cpu);
    struct task_struct *curr;
    u32 policy;

    if (cpuc && READ_ONCE(cpuc->released))
        return true;
    /* taken while idle: cpu_release() comes only when it preempts a sched_ext task */
    curr = __COMPAT_scx_bpf_cpu_curr(cpu);
    if (!curr)
        return false;
    policy = curr->policy;
    return policy == SCHED_FIFO || policy == SCHED_RR || policy == SCHED_DEADLINE;
}
extern struct rq runqueues __ksym;

/*
 * The reserve: a real-time task that never leaves a CPU would starve all
 * sched_ext tasks there. So the kernel takes the CPU away from it for 50 ms per
 * second and asks dispatch() for a sched_ext task. The kernel calls this the
 * deadline server (ext_server), see "dl_server && dl_defer" in
 * https://git.kernel.org/pub/scm/linux/kernel/git/stable/linux.git/tree/kernel/sched/deadline.c?h=v7.3.4#n1593
 *
 * If nothing else can run, @prev normally keeps the CPU by its SCX_ENQ_LAST
 * enqueue, and dispatch() returns without a task. In the reserve, the kernel then
 * switches the reserve off (dl_server_stop()). It switches it on again only when
 * a task arrives on a CPU without sched_ext tasks. But @prev still waits here and
 * cannot run, so it would starve until the real-time task sleeps or ends. So give
 * @prev a new slice instead: the kernel lets it run on, and the reserve stays on.
 */
static __always_inline void prev_keeps_cpu(struct task_struct *prev)
{
    const struct rq *rq = bpf_this_cpu_ptr(&runqueues);

    /* real-time tasks go first: if one is runnable and dispatch() is called anyway, this is the reserve */
    if (prev && (prev->scx.flags & SCX_TASK_QUEUED) && READ_ONCE(rq->rt.rt_nr_running))
        prev->scx.slice = task_slice_ns;
}


static struct cgrp_ctx *find_cgrp_ctx(struct cgroup *cgrp)
{
    struct cgrp_ctx *cgc;

    cgc = bpf_cgrp_storage_get(&cgrp_ctx, cgrp, 0, 0);
    if (!cgc) {
        scx_bpf_error("cgrp_ctx lookup failed for cgid %llu", cgrp->kn->id);
        return NULL;
    }
    return cgc;
}

/* rmdir has begun: such a cgroup gets no storage any more */
static __always_inline bool cgroup_removed(struct cgroup *cgrp)
{
    return cgrp->self.refcnt.percpu_count_ptr & __PERCPU_REF_DEAD;
}

/* @cgrp or its closest ancestor with a cgrp_ctx, acquired; a task that is being forked is in the root */
static struct cgroup *living_ancestor(struct cgroup *cgrp)
{
    int i;

    bpf_for(i, 0, cgrp->level + 1) {
        struct cgroup *anc = bpf_cgroup_ancestor(cgrp, cgrp->level - i);

        if (!anc)
            break;
        if (bpf_cgrp_storage_get(&cgrp_ctx, anc, 0, 0))
            return anc;
        bpf_cgroup_release(anc);
    }
    return NULL;
}

/* tasks in a cgroup without a cgrp_ctx, see init_task() */
static u32 nr_orphans;

/* The cgroup of @p, acquired; for an orphan the closest one that is left */
static __always_inline struct cgroup *task_cgroup(struct task_struct *p)
{
    struct cgroup *cgrp = scx_bpf_task_cgroup(p), *anc;

    if (!READ_ONCE(nr_orphans) || bpf_cgrp_storage_get(&cgrp_ctx, cgrp, 0, 0))
        return cgrp;
    anc = living_ancestor(cgrp);
    if (!anc)
        return cgrp;
    bpf_cgroup_release(cgrp);
    return anc;
}

static struct cgrp_ctx *find_ancestor_cgrp_ctx(struct cgroup *cgrp, int level)
{
    struct cgrp_ctx *cgc;

    cgrp = bpf_cgroup_ancestor(cgrp, level);
    if (!cgrp) {
        scx_bpf_error("ancestor cgroup lookup failed");
        return NULL;
    }

    cgc = find_cgrp_ctx(cgrp);
    if (!cgc)
        scx_bpf_error("ancestor cgrp_ctx lookup failed");
    bpf_cgroup_release(cgrp);
    return cgc;
}

/*
 * taskc->cnt_at: the CPU and class (sens_cnt or bg_cnt) a task is counted in, 0
 * = none. One word, so a count is always taken back in its own class, and the
 * lock-hint boost on another CPU can change the class with one atomic op.
 */
#define CNT_NONE 0

static __always_inline u32 cnt_pack(u32 cpu, bool sens)
{
    return ((cpu << 1) | (u32)sens) + 1;
}

static __always_inline u32 cnt_cpu_of(u32 v)
{
    return v == CNT_NONE ? nr_cpus : (v - 1) >> 1;
}

static __always_inline bool cnt_sens_of(u32 v)
{
    return (v - 1) & 1;
}

/* the CPU the task is counted on, or nr_cpus */
static __always_inline u32 counted_cpu(struct task_ctx *taskc)
{
    return cnt_cpu_of(READ_ONCE(taskc->cnt_at));
}

/* take the count back, in the class it was counted in; returns its CPU or nr_cpus */
static __always_inline u32 cnt_release(struct task_ctx *taskc, s32 pid, u64 cgid)
{
    u32 old, cpu;

    if (READ_ONCE(taskc->cnt_at) == CNT_NONE)
        return nr_cpus;

    old = __sync_lock_test_and_set(&taskc->cnt_at, CNT_NONE);
    cpu = cnt_cpu_of(old);

    if (cpu >= nr_cpus)
        return nr_cpus;
    cnt_dec(find_cpu_ctx(cpu), cnt_sens_of(old), cpu, pid, cgid);
    return cpu;
}

/* count the task on cpu; returns the count before */
static __always_inline u64 cnt_add(struct task_ctx *taskc, struct cpu_ctx *cpuc,
                                   u32 cpu, bool sens, s32 pid)
{
    u64 prev;

    if (!cpuc)
        return 0;
    cnt_release(taskc, pid, 0);  /* not expected: enqueue() took back a requeued count */
    prev = cnt_inc(cpuc, cpu, pid, sens);
    WRITE_ONCE(taskc->cnt_at, cnt_pack(cpu, sens));
    return prev;
}

#if LOCK_HINTING

#define FCG_MAX_PI_EVENTS 4
#define PI_SCAN_MAX 256

struct pg_wait_event {
    u64 lock;
    s32 pid;
    s32 owner_pid;
    u32 event_info;
    u8 is_start;
    u8 is_acquire_event;
    u8 type;
    u8 _pad;
};

struct {
    __uint(type, BPF_MAP_TYPE_USER_RINGBUF);
    __uint(max_entries, 1 << 20);
} postgres_rb SEC(".maps");

struct {
    __uint(type, BPF_MAP_TYPE_ARRAY);
    __uint(max_entries, 1);
    __type(key, u32);
    __type(value, u64);
} pg_rb_last_drain_ns SEC(".maps");

struct {
    __uint(type, BPF_MAP_TYPE_ARRAY);
    __uint(max_entries, FCG_MAX_PI_EVENTS);
    __type(key, u32);
    __type(value, u32); // cgid
} global_pi_board SEC(".maps");

struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 131072);
    __type(key, u32);   // waiter PID
    __type(value, u32); // owner PID
} pi_waiter_owner_map SEC(".maps");

/* runs on the waiter's CPU: count in the new class, swap the class, drop the old count */
static __always_inline void pi_convert_count(struct task_ctx *taskc,
                                             bool to_sens)
{
    struct cpu_ctx *cpuc;
    u32 cur, cpu;

    if (!taskc)
        return;

    cur = READ_ONCE(taskc->cnt_at);
    cpu = cnt_cpu_of(cur);
    if (cpu >= nr_cpus || cnt_sens_of(cur) == to_sens)
        return;

    cpuc = find_cpu_ctx(cpu);
    if (!cpuc)
        return;

    cnt_inc(cpuc, cpu, 0, to_sens);
    /* switch only if cnt_at is unchanged; else the holder stopped or was recounted: undo */
    if (__sync_val_compare_and_swap(&taskc->cnt_at, cur, cnt_pack(cpu, to_sens)) != cur) {
        cnt_dec(cpuc, to_sens, cpu, 0, 0);
        return;
    }
    cnt_dec(cpuc, !to_sens, cpu, 0, 0);
}

static u32 pi_nr_boosted;	/* sum of pi_boost_cnt: CPUs that run a boosted holder */

static __always_inline void pi_boost_cnt_dec(u32 cpu, s32 pid)
{
    struct cpu_ctx *cpuc = find_cpu_ctx(cpu);
    u64 old;

    if (!cpuc)
        return;
    old = __sync_fetch_and_sub(&cpuc->pi_boost_cnt, 1);
    if (old == 0) {
        log("\tpi_boost_dec: ERROR, pi_boost_cnt underflow on cpu %u for pid %d",
            0, cpu, pid);
        __sync_fetch_and_add(&cpuc->pi_boost_cnt, 1);
        return;
    }
    __sync_fetch_and_sub(&pi_nr_boosted, 1);
}

/* pi_boosted_cpu changes only by exchange, and the reservation is added before it is published */
static __always_inline void pi_boost_inc(struct task_ctx *taskc, u32 cpu, s32 pid)
{
    struct cpu_ctx *cpuc;
    u32 old;

    if (!taskc || cpu >= nr_cpus)
        return;
    if (READ_ONCE(taskc->pi_boosted_cpu) == cpu)
        return;

    cpuc = find_cpu_ctx(cpu);
    if (!cpuc)
        return;

    __sync_fetch_and_add(&cpuc->pi_boost_cnt, 1);
    __sync_fetch_and_add(&pi_nr_boosted, 1);
    old = __sync_lock_test_and_set(&taskc->pi_boosted_cpu, cpu);
    if (old < nr_cpus)
        pi_boost_cnt_dec(old, pid);  /* the old one, or ours twice */
}

static __always_inline void pi_boost_dec(struct task_ctx *taskc, s32 pid)
{
    u32 cpu;

    /* a reservation taken after this read is given back by its taker */
    if (!taskc || READ_ONCE(taskc->pi_boosted_cpu) >= nr_cpus)
        return;

    cpu = __sync_lock_test_and_set(&taskc->pi_boosted_cpu, nr_cpus);
    if (cpu < nr_cpus)
        pi_boost_cnt_dec(cpu, pid);
}

/* Returns true if this call boosted the task (its first waiter) */
static __always_inline bool pi_set_task_sens(struct task_ctx *taskc, s32 pid)
{
    u32 old;

    if (!taskc)
        return false;

    old = __sync_fetch_and_add(&taskc->pi_waiter_cnt, 1);
    if (old == 0) {
        u32 cpu;

        /* the class first: a holder counted from now on is counted as time-sensitive */
        taskc->sens_class = 1;
        pi_convert_count(taskc, true);
        cpu = counted_cpu(taskc);
        if (cpu < nr_cpus) {
            pi_boost_inc(taskc, cpu, pid);
            /* it stopped meanwhile: give the reservation back */
            if (counted_cpu(taskc) != cpu)
                pi_boost_dec(taskc, pid);
        }
        stat_inc(STAT_LOCK_HINT_BOOST);
        log("\tpi_set_task_sens: pid %d boosted to time-sensitive", 2, pid);
    }
    return old == 0;
}

/* Take @pid off global_pi_board */
static __always_inline void pi_board_clear(u32 pid)
{
#pragma clang loop unroll(full)
    for (u32 i = 0; i < FCG_MAX_PI_EVENTS; i++) {
        u32 key = i;
        u32 *slot = bpf_map_lookup_elem(&global_pi_board, &key);

        if (slot && *slot == pid)
            __sync_val_compare_and_swap(slot, pid, 0);
    }
}

static __always_inline void pi_clear_task_sens(struct task_ctx *taskc, s32 pid)
{
    u32 old;

    if (!taskc)
        return;

    old = __sync_fetch_and_sub(&taskc->pi_waiter_cnt, 1);
    if (old == 0) {
        __sync_fetch_and_add(&taskc->pi_waiter_cnt, 1);
        return;
    }

    if (old == 1) {
        taskc->sens_class = taskc->cgrp_sens_class;
        pi_convert_count(taskc, taskc->cgrp_sens_class);
        pi_boost_dec(taskc, pid);
        pi_board_clear(pid);
        log("\tpi_clear_task_sens: pid %d restored to class %u",
            2, pid, (u32)taskc->sens_class);
    }
}

static __always_inline void pi_finish_waiter(u32 waiter_pid)
{
    u32 *owner_pidp;
    u32 owner_pid;
    struct task_struct *owner;
    struct task_ctx *owner_ctx;

    owner_pidp = bpf_map_lookup_elem(&pi_waiter_owner_map, &waiter_pid);
    if (!owner_pidp)
        return;

    owner_pid = *owner_pidp;
    bpf_map_delete_elem(&pi_waiter_owner_map, &waiter_pid);
    if (!owner_pid)
        return;

    owner = bpf_task_from_pid(owner_pid);
    if (!owner)
        return;

    owner_ctx = bpf_task_storage_get(&task_ctx, owner, 0, 0);
    pi_clear_task_sens(owner_ctx, owner_pid);
    bpf_task_release(owner);
}

struct pi_exit_cleanup_ctx {
    u32 pid;
};

static long pi_exit_cleanup_cb(void *map, void *key, void *value, void *priv)
{
    u32 *waiter_pid = key;
    u32 *owner_pid = value;
    struct pi_exit_cleanup_ctx *ctx = priv;

    if (waiter_pid && owner_pid && ctx &&
        (*waiter_pid == ctx->pid || *owner_pid == ctx->pid))
        bpf_map_delete_elem(map, waiter_pid);

    return 0;
}

static __always_inline void pi_cleanup_exiting_task(u32 pid,
                                                    struct task_ctx *taskc)
{
    struct pi_exit_cleanup_ctx ctx = {
        .pid = pid,
    };

    /* If the task is a waiter, release its contribution to its owner. */
    pi_finish_waiter(pid);
    pi_board_clear(pid);

    /* Remove any remaining waiter/owner references to this PID. */
    if (!taskc || READ_ONCE(taskc->pi_waiter_cnt))
        bpf_for_each_map_elem(&pi_waiter_owner_map, pi_exit_cleanup_cb, &ctx, 0);
}

enum pi_holder_queue { PI_HOLDER_UNQUEUED, PI_HOLDER_LOCAL, PI_HOLDER_BG };

/* Where @p waits: nowhere (running, sleeping, being enqueued), a local queue, a background queue */
static __always_inline enum pi_holder_queue pi_holder_queue(struct task_struct *p)
{
    struct scx_dispatch_q *dsq = BPF_CORE_READ(p, scx.dsq);

    if (!dsq)
        return PI_HOLDER_UNQUEUED;
    u64 id = BPF_CORE_READ(dsq, id);
#if SENS_VTIME
    if (is_sens_dsq(id))
        return PI_HOLDER_LOCAL;	/* runs by vtime on its CPU */
#endif
    return id & SCX_DSQ_FLAG_BUILTIN ? PI_HOLDER_LOCAL : PI_HOLDER_BG;
}

static long pg_rb_cb(const struct bpf_dynptr *dynptr, void *ctx)
{
    struct pg_wait_event ev = {};
    struct task_struct *waiter = NULL;
    struct task_struct *owner = NULL;
    struct task_ctx *waiter_ctx;
    struct task_ctx *owner_ctx;
    long ret;

    stat_inc(STAT_LOCK_HINT_MSG);

    ret = bpf_dynptr_read(&ev, sizeof(ev), dynptr, 0, 0);
    if (ret) {
        log("pg_rb_cb: ignoring malformed sample", 2);
        return 0;
    }

    if (ev.is_acquire_event) {
        if (ev.is_start && ev.pid > 0)
            pi_finish_waiter(ev.pid);
        return 0;
    }

    if (!ev.is_start && ev.pid > 0)
        pi_finish_waiter(ev.pid);

    if (!ev.is_start || ev.owner_pid <= 0 || ev.pid <= 0)
        return 0;

    waiter = bpf_task_from_pid(ev.pid);
    owner = bpf_task_from_pid(ev.owner_pid);
    if (!waiter || !owner)
        goto release;

    waiter_ctx = bpf_task_storage_get(&task_ctx, waiter, 0, 0);
    owner_ctx = bpf_task_storage_get(&task_ctx, owner, 0, 0);

    /* Is a time-sensitive task waiting on a background task? */
    if (waiter_ctx && waiter_ctx->sens_class == 1 &&
        owner_ctx && !owner_ctx->cgrp_sens_class) {
        u32 waiter_pid = ev.pid;
        u32 owner_pid = ev.owner_pid;
        u32 *existing_owner;
        bool duplicate = false, boosted = false;
        s32 empty_slot = -1;

        stat_inc(STAT_LOCK_HINT_CONFLICT);

        existing_owner =
            bpf_map_lookup_elem(&pi_waiter_owner_map, &waiter_pid);
        if (!existing_owner || *existing_owner != owner_pid) {
            if (existing_owner && *existing_owner)
                pi_finish_waiter(waiter_pid);
            if (bpf_map_update_elem(&pi_waiter_owner_map, &waiter_pid,
                                    &owner_pid, BPF_ANY))
                goto release;	/* no boost without the entry that ends it */
            boosted = pi_set_task_sens(owner_ctx, owner_pid);
        }

        /*
         * dispatch() pulls holders only from our own DSQs. A CPU's local queue
         * belongs to the kernel, under that CPU's rq lock: kick that CPU instead.
         */
        if (pi_holder_queue(owner) == PI_HOLDER_LOCAL) {
            if (boosted && owner_ctx->last_cpu < nr_cpus)
                scx_bpf_kick_cpu(owner_ctx->last_cpu, SCX_KICK_PREEMPT);
            goto release;
        }

#pragma clang loop unroll(full)
        for (u32 i = 0; i < FCG_MAX_PI_EVENTS; i++) {
            u32 key = (owner_pid + i) % FCG_MAX_PI_EVENTS;
            u32 *slot = bpf_map_lookup_elem(&global_pi_board, &key);

            if (!slot)
                continue;
            if (*slot == owner_pid)
                duplicate = true;
            else if (*slot == 0 && empty_slot < 0)
                empty_slot = key;
        }

        if (!duplicate && empty_slot >= 0) {
            u32 key = empty_slot;
            u32 *slot = bpf_map_lookup_elem(&global_pi_board, &key);

            if (slot &&
                __sync_val_compare_and_swap(slot, 0, owner_pid) == 0 &&
                owner_ctx->last_cpu < nr_cpus)
                scx_bpf_kick_cpu(owner_ctx->last_cpu, SCX_KICK_PREEMPT);
        }
    }

release:
    if (owner)
        bpf_task_release(owner);
    if (waiter)
        bpf_task_release(waiter);
    return 0;
}

static __always_inline void pg_rb_try_drain(void)
{
    u32 key = 0;
    u64 now = bpf_ktime_get_ns();
    u64 *lastp = bpf_map_lookup_elem(&pg_rb_last_drain_ns, &key);
    u64 old;
    long drained;

    if (!lastp)
        return;

    old = __sync_fetch_and_add(lastp, 0);
    if (now - old < 1000000ULL)
        return;

    if (__sync_val_compare_and_swap(lastp, old, now) != old)
        return;

    drained = bpf_user_ringbuf_drain(&postgres_rb, pg_rb_cb, NULL,
                                     BPF_RB_NO_WAKEUP);
    stat_inc(STAT_LOCK_HINT_DRAIN);
    if (drained < 0)
        stat_inc(STAT_LOCK_HINT_DRAIN_FAIL);
}

#endif /* LOCK_HINTING */

/*
 * @cgc's share among the time-sensitive cgroups: its part of the parent's
 * time-sensitive share by weight. A background cgroup, or one with no active
 * time-sensitive sibling, inherits the parent's.
 */
static __always_inline u32 sens_child_hweight(struct cgrp_ctx *pcgc, struct cgrp_ctx *cgc)
{
    if (!cgc->sens_class || !pcgc->sens_weight_sum)
        return pcgc->sens_hweight;
    return div_round_up((u64)pcgc->sens_hweight * cgc->weight, pcgc->sens_weight_sum);
}

static void cgrp_refresh_hweight(struct cgroup *cgrp, struct cgrp_ctx *cgc)
{
    int level;

    if (!cgc->nr_active) {
        stat_inc(STAT_HWT_SKIP);
        return;
    }

    if (cgc->hweight_gen == hweight_gen) {
        stat_inc(STAT_HWT_CACHE);
        return;
    }

    stat_inc(STAT_HWT_UPDATES);
    bpf_for(level, 0, cgrp->level + 1) {
        struct cgrp_ctx *cgc;
        bool is_active;

        cgc = find_ancestor_cgrp_ctx(cgrp, level);
        if (!cgc)
            break;

        if (!level) {
            cgc->hweight = HWEIGHT_ONE;
            cgc->sens_hweight = HWEIGHT_ONE;
            cgc->hweight_gen = hweight_gen;
        } else {
            struct cgrp_ctx *pcgc;

            pcgc = find_ancestor_cgrp_ctx(cgrp, level - 1);
            if (!pcgc)
                break;

            /*
            * We can be opportunistic here and not grab the
            * cgv_tree_lock and deal with the occasional races.
            * However, hweight updates are already cached and
            * relatively low-frequency. Let's just do the
            * straightforward thing.
            */
            bpf_spin_lock(&cgv_tree_lock);
            is_active = cgc->nr_active;
            if (is_active) {
                cgc->hweight_gen = pcgc->hweight_gen;
                cgc->hweight =
                    div_round_up(pcgc->hweight * cgc->weight,
                            pcgc->child_weight_sum);
                cgc->sens_hweight = sens_child_hweight(pcgc, cgc);
            }
            bpf_spin_unlock(&cgv_tree_lock);

            if (!is_active) {
                stat_inc(STAT_HWT_RACE);
                break;
            }
        }
    }
}

static void cgrp_cap_budget(struct cgv_node *cgv_node, struct cgrp_ctx *cgc)
{
    u64 delta, cvtime, max_budget;

    /*
    * A node which is on the rbtree can't be pointed to from elsewhere yet
    * and thus can't be updated and repositioned. Instead, we collect the
    * vtime deltas separately and apply it asynchronously here.
    */
    delta = __sync_fetch_and_and(&cgc->cvtime_delta, 0);
    cvtime = cgv_node->cvtime + delta;

    /*
    * Allow a cgroup to carry the maximum budget proportional to its
    * hweight such that a full-hweight cgroup can immediately take up half
    * of the CPUs at the most while staying at the front of the rbtree.
    */
    max_budget = (cgrp_slice_ns * nr_cpus * cgc->hweight) /
        (2 * HWEIGHT_ONE);
    if (time_before(cvtime, cvtime_now - max_budget))
        cvtime = cvtime_now - max_budget;

    cgv_node->cvtime = cvtime;
}

static void cgrp_enqueued(struct cgroup *cgrp, struct cgrp_ctx *cgc)
{
    struct cgv_node *cgv_node;
    u64 cgid = cgrp->kn->id;

#if DEBUG
    char cg_name_buf[32];
    bpf_probe_read_kernel(&cg_name_buf, sizeof(cg_name_buf), cgrp->kn->name);
#endif

    /* paired with cmpxchg in try_pick_next_cgroup() */
    if (__sync_val_compare_and_swap(&cgc->queued, 0, 1)) {

        cgv_node = bpf_kptr_xchg(&cgc->node, NULL);
        if (!cgv_node) {
#if DEBUG
            log("\tcgrp_enqueued: skip because cgc->queued == 1 for cgid %llu (%s)", cgc->sens_class, cgid, cg_name_buf);
#endif
            stat_inc(STAT_ENQ_SKIP);
            return;
        }
    }
    else
    {
        /* NULL if the node is already on the rbtree */
        cgv_node = bpf_kptr_xchg(&cgc->node, NULL);
    }

    if (!cgv_node) 
    {
#if DEBUG
        log("\tcgrp_enqueued: cancelled because cgc->node is NULL (already on the rbtree) for cgid %llu (%s)", cgc->sens_class, cgid, cg_name_buf);
#endif
        stat_inc(STAT_ENQ_RACE);
        return;
    }

#if DEBUG
    log("\tcgrp_enqueued: confirmed cgc->node has been set to NULL for cgid %llu (%s) with cvtime=%llu", cgc->sens_class, cgid, cg_name_buf, cgv_node->cvtime);

    if (cgc->sens_class)
    {
        log("\tcgrp_enqueued: enqueue new cgid %llu (%s) to REAL-TIME tree!", cgc->sens_class, cgid, cg_name_buf);
    }
    else
    {
        log("\tcgrp_enqueued: enqueue new cgid %llu (%s) to BACKGROUND tree!", cgc->sens_class, cgid, cg_name_buf);
    }
#endif

    bpf_spin_lock(&cgv_tree_lock);
    cgrp_cap_budget(cgv_node, cgc);

    if (cgc->sens_class)
    {
        bpf_rbtree_add(&cgv_tree_sens, &cgv_node->rb_node, cgv_node_less);
    }
    else 
    {
        bpf_rbtree_add(&cgv_tree_bg, &cgv_node->rb_node, cgv_node_less);
    }

    bpf_spin_unlock(&cgv_tree_lock);
}

/* CPUSET ASSIGNMENT START */

static u32 assign_sens_cpu(struct task_struct *p,
                                         struct cgroup *cgrp,
                                         struct task_ctx *taskc,
                                         bool force)
{
    u32 pid = (__u32)p->pid;
    u64 cgid;
    struct sens_task_assignment *old_asn;
    struct sens_task_assignment new_asn = {};
    struct cpuset_bits *st = &new_asn.cpuset;
    u32 old_cpu = nr_cpus;
    u32 new_cpu;

    if (!cgrp || !taskc)
        return nr_cpus;

    cgid = cgrp->kn->id;

    snapshot_task_mask(p, st);

    old_asn = bpf_map_lookup_elem(&sens_task_assignments, &pid);
    if (old_asn) {
        old_cpu = old_asn->cpu;

        if (!force && old_asn->cgid == cgid &&
            old_cpu < nr_cpus && assignment_cpuset_allows(st, old_cpu)) {
            taskc->sens_cpu = old_cpu;
            return old_cpu;
        }
    } else if (taskc->sens_cpu < nr_cpus) {
        old_cpu = taskc->sens_cpu;
    }

    new_cpu = least_assigned_cpu_in_cpuset(st);
    if (new_cpu >= nr_cpus)
        new_cpu = bpf_cpumask_first(p->cpus_ptr);

    if (new_cpu >= nr_cpus)
        return nr_cpus;

    if (old_cpu < nr_cpus && old_cpu != new_cpu)
        sens_assigned_count_dec(old_cpu);

    if (old_cpu != new_cpu)
        sens_assigned_count_inc(new_cpu);

    new_asn.cpu = new_cpu;
    new_asn.cgid = cgid;

    bpf_map_update_elem(&sens_task_assignments, &pid, &new_asn, BPF_ANY);
    taskc->sens_cpu = new_cpu;

    log("\tassign_sens_cpu: pid %d comm %s cgid=%llu cpu %u -> %u",
        1, p->pid, p->comm, cgid, old_cpu, new_cpu);

    balance_sens_assignments();

    return new_cpu;
}

static u32 get_or_assign_sens_cpu(struct task_struct *p,
                                                const struct cpumask *allowed)
{
    struct task_ctx * taskc = bpf_task_storage_get(&task_ctx, p, 0, 0);
    struct sens_task_assignment *asn;
    struct cgroup *cgrp;
    u32 pid = (__u32)p->pid;
    u32 cpu;

    if (!taskc)
    {
        scx_bpf_error("get_or_assign_sens_cpu:: taskc is NULL");
        return bpf_cpumask_first(allowed);
    }

    asn = bpf_map_lookup_elem(&sens_task_assignments, &pid);
    if (asn && asn->cpu < nr_cpus && bpf_cpumask_test_cpu((s32)asn->cpu, allowed)) {
        taskc->sens_cpu = asn->cpu;
        return asn->cpu;
    }

    cpu = taskc->sens_cpu;
    if (cpu < nr_cpus && bpf_cpumask_test_cpu((s32)cpu, allowed))
        return cpu;

    cgrp = task_cgroup(p);
    cpu = assign_sens_cpu(p, cgrp, taskc, false);
    bpf_cgroup_release(cgrp);

    return cpu;
}

static void release_sens_cpu_assignment(struct task_struct *p,
                                                     struct task_ctx *taskc)
{
    u32 pid = (__u32)p->pid;
    struct sens_task_assignment *asn;
    u32 old_cpu = nr_cpus;

    asn = bpf_map_lookup_elem(&sens_task_assignments, &pid);
    if (asn)
        old_cpu = asn->cpu;
    else if (taskc && taskc->sens_cpu < nr_cpus)
        old_cpu = taskc->sens_cpu;

    if (old_cpu < nr_cpus)
        sens_assigned_count_dec(old_cpu);

    bpf_map_delete_elem(&sens_task_assignments, &pid);

    if (taskc)
        taskc->sens_cpu = nr_cpus;

    log("\trelease_sens_cpu_assignment: pid %d comm %s released CPU %u",
        1, p->pid, p->comm, old_cpu);

    balance_sens_assignments();
}


/* CPUSET ASSIGNMENT END */

#if PIN_TASKS
/*
 * @cpu is taken by a higher sched class or by another time-sensitive task: run
 * where the task last ran unless a time-sensitive task is there, else on an
 * idle CPU, else on a CPU that runs background work (the assignment stays).
 */
static __always_inline u32 sens_cpu_elsewhere(struct task_struct *p, u32 cpu)
{
    s32 alt = scx_bpf_task_cpu(p);
    u32 c, bg = nr_cpus;

    if (alt >= 0 && (u32)alt != cpu && (u32)alt < nr_cpus &&
        bpf_cpumask_test_cpu(alt, p->cpus_ptr) &&
        cpu_cls(alt, p->pid) != CPU_SENS && !cpu_released(alt))
        return alt;

    bpf_for(c, 0, nr_cpus) {
        enum cpu_runcls cls;

        if (c == cpu || !bpf_cpumask_test_cpu(c, p->cpus_ptr) || cpu_released(c))
            continue;
        /* sens_cnt first: a CPU is idle for a moment, too, when its task starts a new slice */
        cls = cpu_cls(c, p->pid);
        if (cls == CPU_SENS)
            continue;
        if (scx_bpf_test_and_clear_cpu_idle(c))
            return c;
        if (cls == CPU_BG && bg == nr_cpus)
            bg = c;
    }
    return bg < nr_cpus ? bg : cpu;
}

/* Is @cpu valid, not taken by a higher sched class, and still allowed for @p? */
static __always_inline bool sens_can_stay_on(struct task_struct *p, s32 cpu)
{
    return cpu >= 0 && (u32)cpu < nr_cpus && !cpu_released(cpu) &&
           bpf_cpumask_test_cpu(cpu, p->cpus_ptr);
}

/*
 * A time-sensitive task wakes up on its assigned CPU @cpu. If one runs there
 * already, stay where @p last ran, unless one runs there, too.
 */
static __always_inline u32 sens_cpu_or_last(struct task_struct *p, u32 cpu)
{
    s32 last = scx_bpf_task_cpu(p);

    if ((u32)last != cpu && cpu_cls(cpu, p->pid) == CPU_SENS && sens_can_stay_on(p, last) &&
        cpu_cls(last, p->pid) != CPU_SENS)
        return last;
    return cpu;
}

/*
 * The CPU for a time-sensitive task that is enqueued again without having
 * slept: its current one. Of two CPU-bound tasks, one leaves it for a CPU
 * without time-sensitive work. nr_cpus: it cannot stay.
 */
static __always_inline u32 sens_cpu_requeue(struct task_struct *p, struct task_ctx *taskc,
                                          u64 enq_flags)
{
    s32 last = scx_bpf_task_cpu(p);
    struct cpu_ctx *cpuc;
    bool shared;
    u64 now;

    /* get_or_assign_sens_cpu() may assign a CPU with time-sensitive tasks: keep it second */
    if (!sens_can_stay_on(p, last) ||
        (taskc->cgrp_sens_class &&
         get_or_assign_sens_cpu(p, (const struct cpumask *)p->cpus_ptr) >= nr_cpus))
        return nr_cpus;
    cpuc = find_cpu_ctx(last);
    /* CPU-bound: ran for a slice since it last slept */
    if (!cpuc || p->se.sum_exec_runtime - taskc->slept_exec_ns < task_slice_ns)
        return last;

    now = scx_bpf_now();
    shared = cpuc->sens_bound_pid != p->pid && now - cpuc->sens_bound_at < 4 * task_slice_ns;
    cpuc->sens_bound_pid = p->pid;
    cpuc->sens_bound_at = now;
    /* ENQ_LAST: dispatch() gave it the CPU, which would go idle without it */
    if (!shared || (enq_flags & SCX_ENQ_LAST) || cpu_cls(last, p->pid) != CPU_SENS)
        return last;
    return sens_cpu_elsewhere(p, last);
}

static u32 pick_cpu_to_kick_for_sens(struct task_struct *p, u32 hint_cpu,
                        bool *is_idle, bool *can_kick)
{
    const struct cpumask *allowed = (const struct cpumask *)p->cpus_ptr;
    struct task_ctx *taskc = bpf_task_storage_get(&task_ctx, p, 0, 0);
    /* time-sensitive for a moment only, e.g. a boosted lock holder: no assignment */
    bool brief = taskc && !taskc->cgrp_sens_class;
    u32 cpu;
    enum cpu_runcls cls;

    if (!is_idle || !can_kick)
        return nr_cpus;

    *is_idle = false;
    *can_kick = false;

    cpu = brief ? nr_cpus : get_or_assign_sens_cpu(p, allowed);
    /* no assignment: stay, rather than an invalid CPU */
    if (cpu >= nr_cpus) {
        cpu = scx_bpf_task_cpu(p);
        if (!bpf_cpumask_test_cpu(cpu, allowed))
            cpu = bpf_cpumask_first(allowed);
    }
    if (cpu_released(cpu) || (brief && cpu_cls(cpu, p->pid) == CPU_SENS))
        cpu = sens_cpu_elsewhere(p, cpu);
    else
        cpu = sens_cpu_or_last(p, cpu);

    cls = cpu_cls(cpu, p->pid);

    *is_idle = (cls == CPU_IDLING);
    *can_kick = (cls == CPU_BG);

    return cpu;
}
#else
static __always_inline bool sens_try_claim_cpu(u32 cpu, u32 pid, bool is_idle)
{
    //struct cpu_ctx *cpuc = find_cpu_ctx(cpu);
    struct cpu_ctx *cpuc = bpf_map_lookup_elem(&cpu_ctx, &cpu);
    if (!cpuc) return false;

    if (is_idle && __sync_fetch_and_add(&cpuc->bg_cnt_pending, 0))
        return false;

    // Winner takes CPU. Loser must pick another CPU.
    bool val = __sync_val_compare_and_swap(&cpuc->sens_claim_pid, 0, pid) == 0;

    if ( !val )
    {
        log("\tpick_cpu_to_kick_for_sens: REJECTED by %u (locked by %u) %d", 1, cpu, cpuc->sens_claim_pid, pid);
    }
    else
    {
        log("\tpick_cpu_to_kick_for_sens: ACCEPTED by %u (locked by %u)", 1, cpu, cpuc->sens_claim_pid);
    }

    return val;
}


static __always_inline void sens_clear_claim(u32 cpu, u32 pid)
{
    struct cpu_ctx *cpuc = find_cpu_ctx(cpu);
    if (cpuc) 
    {
        // Clear only if this task owns the claim
        u32 prev_pid = __sync_val_compare_and_swap(&cpuc->sens_claim_pid, pid, 0);
    }
}

static __always_inline u32 cpu_load_for_pick(u32 cpu)
{
    struct cpu_ctx *cpuc = bpf_map_lookup_elem(&cpu_ctx, &cpu);

    if ( !cpuc ) return 0;

    u64 num_bg = __sync_fetch_and_add(&cpuc->bg_cnt, 0);
    u64 num_sens = __sync_fetch_and_add(&cpuc->sens_cnt, 0);

    return (u32) ( num_bg + num_sens );
}


static __always_inline void set_flags_from_cls(enum cpu_runcls cls,
                                              bool *is_idle, bool *can_kick)
{
    *is_idle  = (cls == CPU_IDLING);
    *can_kick = (cls == CPU_BG);
}

static __always_inline s32 numa_node_for_cpu(u32 cpu)
{
    if (cpu >= nr_cpus || cpu >= MAX_CPUS)
        return NUMA_NO_NODE;

    return cpu_numa_node[cpu];
}

/* Bounded Euclid gcd (verifier-friendly). */
static __always_inline u32 gcd_u32(u32 a, u32 b)
{
#pragma clang loop unroll(disable)
    for (int i = 0; i < 32; i++) {
        if (!b)
            break;
        u32 t = a % b;
        a = b;
        b = t;
    }
    return a;
}

/* Pick a stride in [1, n-1] such that gcd(stride, n) == 1.
 * Bounded retries, fallback to 1 (always coprime).
 */
static __always_inline u32 pick_coprime_stride(u32 n)
{
    if (n <= 1)
        return 1;

    u32 step = 1;

#pragma clang loop unroll(disable)
    for (int tries = 0; tries < 8; tries++) {
        /* candidate in [1, n-1] */
        u32 cand = (bpf_get_prandom_u32() % (n - 1)) + 1;
        if (gcd_u32(cand, n) == 1) {
            step = cand;
            break;
        }
    }

    return step; /* 1 if we failed to find one in a few tries */
}

struct sens_cpu_scan_ctx {
    const struct cpumask *allowed;
    s32 preferred_node;
    u32 local_only;
    u32 pid;
    u32 hint_cpu;
    u32 n;
    u32 idx;
    u32 step;
    u32 selected_idle;
    u32 best_bg;
    u32 best_sens;
    u32 best_bg_load;
    u32 best_sens_load;
};

static long scan_sens_cpu_cb(u32 unused, void *data)
{
    struct sens_cpu_scan_ctx *ctx = data;
    u32 idx = ctx->idx;

    if (bpf_cpumask_test_cpu((s32)idx, ctx->allowed) &&
        (!ctx->local_only ||
         numa_node_for_cpu(idx) == ctx->preferred_node)) {
        enum cpu_runcls cls = cpu_cls(idx, ctx->pid);

        if (cls == CPU_IDLING) {
            if (sens_try_claim_cpu(idx, ctx->pid, true)) {
                ctx->selected_idle = idx;
                return 1;
            }
            if (ctx->best_sens == ctx->n)
                ctx->best_sens = idx;
        } else {
            u32 load = cpu_load_for_pick(idx);

            if (cls == CPU_BG) {
                if (load < ctx->best_bg_load ||
                    (load == ctx->best_bg_load && idx == ctx->hint_cpu)) {
                    ctx->best_bg = idx;
                    ctx->best_bg_load = load;
                }
            } else {
                if (load < ctx->best_sens_load ||
                    (load == ctx->best_sens_load && idx == ctx->hint_cpu)) {
                    ctx->best_sens = idx;
                    ctx->best_sens_load = load;
                }
            }
        }
    }

    if (ctx->n > 1) {
        idx += ctx->step;
        if (idx >= ctx->n)
            idx -= ctx->n;
        ctx->idx = idx;
    }

    return 0;
}

static __attribute__((noinline)) u32
scan_sens_cpus(struct sens_cpu_scan_ctx *scan, bool *is_idle, bool *can_kick)
{
    const u32 n = scan->n;

    bpf_loop(n, scan_sens_cpu_cb, scan, 0);

    if (scan->selected_idle != n) {
        *is_idle = true;
        return scan->selected_idle;
    }

    if (scan->best_bg != n &&
        sens_try_claim_cpu(scan->best_bg, scan->pid, false)) {
        set_flags_from_cls(CPU_BG, is_idle, can_kick);
        return scan->best_bg;
    }

    if (scan->best_sens != n) {
        set_flags_from_cls(CPU_SENS, is_idle, can_kick);
        return scan->best_sens;
    }

    return n;
}

static __attribute__((noinline)) u32
pick_cpu_to_kick_for_sens(struct task_struct *p, u32 hint_cpu,
                        bool *is_idle, bool *can_kick)
{
    if (!is_idle || !can_kick)
        return nr_cpus;

    *is_idle = false;
    *can_kick = false;

    const struct cpumask *allowed = (const struct cpumask *)p->cpus_ptr;
    const u32 n = nr_cpus;
    if (!n)
        return nr_cpus;

    /* pid used for claims */
    const u32 pid = (u32)p->pid;

    const bool hint_ok = (hint_cpu < n) &&
                         bpf_cpumask_test_cpu((s32)hint_cpu, allowed);
    const s32 preferred_node = hint_ok ?
                               numa_node_for_cpu(hint_cpu) : NUMA_NO_NODE;

    // Pseudo-random permutation (full cycle via coprime stride)

    u32 start = bpf_get_prandom_u32() % n;
    u32 step  = (n == 1) ? 0 : pick_coprime_stride(n);
    u32 cpu;
    struct sens_cpu_scan_ctx scan = {
        .allowed = allowed,
        .preferred_node = preferred_node,
        .local_only = preferred_node != NUMA_NO_NODE,
        .pid = pid,
        .hint_cpu = hint_cpu,
        .n = n,
        .idx = start,
        .step = step,
        .selected_idle = n,
        .best_bg = n,
        .best_sens = n,
        .best_bg_load = ~0u,
        .best_sens_load = ~0u,
    };

    if (preferred_node != NUMA_NO_NODE) {
        cpu = scan_sens_cpus(&scan, is_idle, can_kick);
        if (cpu < n)
            return cpu;

        scan.local_only = false;
        scan.idx = start;
        scan.selected_idle = n;
        scan.best_bg = n;
        scan.best_sens = n;
        scan.best_bg_load = ~0u;
        scan.best_sens_load = ~0u;
    }

    cpu = scan_sens_cpus(&scan, is_idle, can_kick);
    if (cpu < n)
        return cpu;

    log("pick_cpu_to_kick_for_sens: FOUND NOTHING for pid %d", 2, p->pid);

    return nr_cpus;
}
#endif // PIN_TASKS

static void set_bypassed_at(struct task_struct *p, struct task_ctx *taskc)
{
	/*
	 * Tell stopping() that this bypassed the regular scheduling path
	 * and should be force charged to the cgroup. 0 is used to indicate that
	 * the task isn't bypassing, so if the current runtime is 0, go back by
	 * one nanosecond.
	 */
	taskc->bypassed_at = p->se.sum_exec_runtime ?: (u64)-1;
}

#if SENS_VTIME
/*
 * vtime for @used ns: by the task's weight and the hweight of its
 * time-sensitive cgroup, so time-sensitive cgroups share a CPU by cpu.weight.
 * The factor is capped to 1/SENS_CHARGE_MIN..SENS_CHARGE_MAX, so no task waits
 * longer than about SENS_CHARGE_MIN * SENS_CHARGE_MAX slices for its turn. Nice
 * >= 0 and any hweight give factors >= 1.
 */
static __always_inline u64 sens_charge_w(u64 used, u32 weight, u32 hweight)
{
    u64 c = used * 100 / (weight ?: 1) * HWEIGHT_ONE / (hweight ?: HWEIGHT_ONE);

    if (c > used * SENS_CHARGE_MAX)
        return used * SENS_CHARGE_MAX;
    if (c < used / SENS_CHARGE_MIN)
        return used / SENS_CHARGE_MIN;
    return c;
}

static __always_inline u64 sens_charge(struct task_struct *p, struct task_ctx *taskc, u64 used)
{
    return sens_charge_w(used, p->scx.weight, taskc->sens_hweight);
}

/*
 * Place @p on the vtime clock of @cpu, the vtime of the time-sensitive task
 * that last started there. Is @p behind the time-sensitive task that runs there
 * now, with the time that task ran so far charged? Then a waking @p may preempt
 * it.
 *
 * A task from another CPU or from background keeps its distance to the clock it
 * came from. The lag is bounded to one slice, as enqueue() does for background
 * tasks: without the bound, a task that lags far behind, for example a new task
 * next to time-sensitive tasks that ran for minutes, stays ahead of the others
 * for that long. The lead is bounded to the largest charge of one slice. A
 * boosted lock holder gets the whole slice of credit: time-sensitive tasks wait
 * for it.
 */
static __always_inline bool sens_vtime_behind(struct task_struct *p, struct task_ctx *taskc,
                                            u32 cpu, struct cpu_ctx *tgtc)
{
    u64 now_v = READ_ONCE(tgtc->sens_vtime_now);
    u32 from = taskc->sens_vtime_cpu;

    if (from != cpu) {
        struct cpu_ctx *fromc = from < nr_cpus ? find_cpu_ctx(from) : NULL;
        s64 d = fromc ? (s64)(p->scx.dsq_vtime - READ_ONCE(fromc->sens_vtime_now)) : 0;

        p->scx.dsq_vtime = now_v + d;
        taskc->sens_vtime_cpu = cpu;
    }
    if (time_before(p->scx.dsq_vtime, now_v - task_slice_ns)
#if LOCK_HINTING
        || READ_ONCE(taskc->pi_waiter_cnt)
#endif
        )
        p->scx.dsq_vtime = now_v - task_slice_ns;
    else if (time_before(now_v + SENS_CHARGE_MAX * task_slice_ns, p->scx.dsq_vtime))
        p->scx.dsq_vtime = now_v + SENS_CHARGE_MAX * task_slice_ns;

    u64 t0 = READ_ONCE(tgtc->sens_run_t0);
    if (!t0)
        return false;
    u64 ran = time_delta(bpf_ktime_get_ns(), t0);
    return time_before(p->scx.dsq_vtime, READ_ONCE(tgtc->sens_run_v0) +
                       sens_charge_w(ran, READ_ONCE(tgtc->sens_run_w), READ_ONCE(tgtc->sens_run_hw)));
}

/*
 * Queue time-sensitive task @p for @cpu, which runs or has queued
 * time-sensitive tasks: in its sens_dsq(), by vtime. dispatch() runs the lowest
 * vtime next, once the local DSQ is empty: never insert there behind @p's back,
 * or time-sensitive tasks that take turns in it starve the sens_dsq().
 */
static __always_inline void sens_queue(struct task_struct *p, struct task_ctx *taskc, u32 cpu,
                                     u64 enq_flags, bool preempt)
{
#if LOCK_HINTING
    taskc->sens_queued_at = scx_bpf_now();
#endif
    scx_bpf_dsq_insert_vtime(p, sens_dsq(cpu), task_slice_ns, p->scx.dsq_vtime,
                             enq_flags & ~(SCX_ENQ_HEAD | SCX_ENQ_PREEMPT));
    /* the CPU may have gone idle since the caller looked */
    scx_bpf_kick_cpu(cpu, preempt ? SCX_KICK_PREEMPT : SCX_KICK_IDLE);
}

/* time @p ran since running() */
static __always_inline u64 ran_ns(struct task_struct *p, struct task_ctx *taskc)
{
#if DEBUG || SHARED_FOREGROUND || WEIGHTED_FALLBACK_DSQ
    return p->se.sum_exec_runtime - taskc->run_start_exec_ns;
#else
    return task_slice_ns > p->scx.slice ? task_slice_ns - p->scx.slice : 0;
#endif
}

/*
 * Does time-sensitive task @prev keep the CPU over the queued head at @head_v?
 * It does if its slice ended and its vtime, with that slice charged, is not
 * behind.
 */
static __always_inline bool sens_prev_keeps_cpu(struct task_struct *prev, u32 cpu, u64 head_v)
{
    struct task_ctx *ptc;
    u64 prev_v;

    /* it must still be runnable; kthreads are not ordered by vtime */
    if (!prev || !(prev->scx.flags & SCX_TASK_QUEUED) || is_kthread(prev))
        return false;

    ptc = bpf_task_storage_get(&task_ctx, prev, 0, 0);
    if (!ptc || !ptc->sens_class || counted_cpu(ptc) != cpu)
        return false;

    /* stopping() has not charged this slice yet */
    prev_v = prev->scx.dsq_vtime + sens_charge(prev, ptc, ran_ns(prev, ptc));
    return !time_before(head_v, prev_v);
}

/*
 * Run the queued time-sensitive task with the lowest vtime, or none if @prev
 * keeps the CPU.
 */
static __always_inline bool sens_dispatch(u32 cpu, struct task_struct *prev)
{
    u64 dsq = sens_dsq(cpu), head_v = 0;
    struct task_struct *q;
    bool found = false;

    if (scx_bpf_dsq_nr_queued(dsq) <= 0)
        return false;
    bpf_for_each(scx_dsq, q, dsq, 0) {
        head_v = q->scx.dsq_vtime;
        found = true;
        break;
    }
    if (!found)
        return false;

    if (sens_prev_keeps_cpu(prev, cpu, head_v)) {
        prev_keeps_cpu(prev);
        return true;
    }
    return ufs_dsq_move_to_local(dsq);
}

#if LOCK_HINTING
/*
 * A boosted lock holder keeps its CPU until the boost ends, however long that
 * takes. Run a time-sensitive task here that waited SENS_STEAL_NS for that CPU.
 * Not sooner: without a time-sensitive task there, the holder runs on as
 * background when the boost ends.
 */
static __noinline int sens_steal_from_boosted(u32 cpu)
{
    struct cpu_ctx *cpuc = find_cpu_ctx(cpu);
    u64 now = scx_bpf_now();
    u32 c;

    if (!cpuc || cpuc->pi_boost_cnt)
        return 0;
    bpf_for(c, 0, nr_cpus) {
        struct cpu_ctx *from = find_cpu_ctx(c);
        struct task_struct *q;
        bool moved = false;

        if (c == cpu || !from || !READ_ONCE(from->pi_boost_cnt) ||
            scx_bpf_dsq_nr_queued(sens_dsq(c)) <= 0)
            continue;
        bpf_for_each(scx_dsq, q, sens_dsq(c), 0) {
            struct task_ctx *qctx = bpf_task_storage_get(&task_ctx, q, 0, 0);

            /* a queued holder waits for its own CPU */
            if (!qctx || qctx->pi_waiter_cnt ||
                time_before(now, qctx->sens_queued_at + SENS_STEAL_NS) ||
                !bpf_cpumask_test_cpu(cpu, q->cpus_ptr) ||
                !scx_bpf_dsq_move(BPF_FOR_EACH_ITER, q, SCX_DSQ_LOCAL, 0))
                continue;
            cnt_add(qctx, cpuc, cpu, true, q->pid);
            sens_vtime_behind(q, qctx, cpu, cpuc);
            moved = true;
            break;
        }
        if (moved)
            return 1;
    }
    return 0;
}
#endif
#endif

#if PIN_TASKS && !LOCK_HINTING && !DEBUG
/* A valid assignment already identifies the destination. Claim a slot
 * once and use the prior occupancy to decide whether to compare vtime. */
static __always_inline s32 try_wake_assigned_sens(struct task_struct *p,
                                               struct task_ctx *taskc)
{
    struct sens_task_assignment *asn;
    struct cpu_ctx *target;
    u32 pid = p->pid;
    u32 cpu;

    if (!taskc->sens_class || taskc->sens_cpu >= nr_cpus)
        return -1;

    /* A rebalance may have changed the assignment while we slept. */
    asn = bpf_map_lookup_elem(&sens_task_assignments, &pid);
    if (!asn)
        return -1;
    cpu = asn->cpu;
    if (cpu >= nr_cpus || !bpf_cpumask_test_cpu(cpu, p->cpus_ptr))
        return -1;

    taskc->sens_cpu = cpu;
    cpu = sens_cpu_or_last(p, cpu);
    target = find_cpu_ctx(cpu);
    /* don't wait behind a higher class */
    if (!target || cpu_released(cpu))
        return -1;

    u64 flags = SCX_ENQ_CPU_SELECTED;
    u64 previous = cnt_add(taskc, target, cpu, true, pid);
#if SENS_VTIME
    bool behind = sens_vtime_behind(p, taskc, cpu, target);
#endif
    taskc->sel_cpu = nr_cpus;
    stat_inc(STAT_DIRECT_SENS);
#if SENS_VTIME
    if (previous) {
        sens_queue(p, taskc, cpu, 0, behind);
        return cpu;
    }
#endif
    if (!previous)
        flags |= SCX_ENQ_HEAD | SCX_ENQ_PREEMPT;
    /* starvation guard: queue behind starved local background tasks */
    if (target->guard_no_head)
        flags &= ~SCX_ENQ_HEAD;
    scx_bpf_dsq_insert(p, SCX_DSQ_LOCAL, task_slice_ns, flags);
    return cpu;
}
#endif

#if LOCAL_PARTITIONS
/* Workqueue repatriation can replace a worker's wake_cpu hint. Try
 * its last execution CPU when the entire physical core remains idle.
 * Respect hard affinity and leave assigned foreground CPUs available. */
static __always_inline bool reuse_worker_cpu(struct task_struct *p, u32 last,
                                             s32 prev_cpu)
{
    if (last == prev_cpu || last >= nr_cpus || p->nr_cpus_allowed <= 1 ||
        !(p->flags & PF_WQ_WORKER) || !(p->flags & PF_KTHREAD))
        return false;
    stat_inc(STAT_WQ_HINT);

    struct cpu_ctx *target = find_cpu_ctx(last);
    if (!target || target->sens_assigned_cnt || target->sens_cnt ||
        !bpf_cpumask_test_cpu(last, p->cpus_ptr))
        return false;

    const struct cpumask *idle = __COMPAT_scx_bpf_get_idle_smtmask_node(
        __COMPAT_scx_bpf_cpu_node((s32)last));
    bool free = bpf_cpumask_test_cpu(last, idle);
    scx_bpf_put_idle_cpumask(idle);
    if (!free || !scx_bpf_test_and_clear_cpu_idle(last))
        return false;
    stat_inc(STAT_WQ_REUSE);
    return true;
}
#endif

static __always_inline void local_waiting_inc(struct task_ctx *taskc, struct cpu_ctx *cpuc, u32 cpu);

/* a time-sensitive task that wakes before the kernel thread runs goes ahead of it, but only once */
static __always_inline void kthread_waits(struct task_ctx *taskc, s32 cpu)
{
    struct cpu_ctx *cpuc = find_cpu_ctx(cpu);

    if (cpuc)
        local_waiting_inc(taskc, cpuc, cpu);
}

/* kernel threads skip the time-sensitive CPU assignment and run on their own CPU's local DSQ */
static __always_inline s32 kthread_select_cpu(struct task_struct *p,
                                              struct task_ctx *taskc,
                                              s32 prev_cpu, u64 wake_flags)
{
    bool is_idle = false;
    s32 cpu;

#if LOCAL_PARTITIONS
    u32 last = taskc->last_cpu;

    if (reuse_worker_cpu(p, last, prev_cpu)) {
        cpu = last;
        is_idle = true;
    } else
#endif
        cpu = scx_bpf_select_cpu_dfl(p, prev_cpu, wake_flags, &is_idle);

    if (is_idle) {
        stat_inc(STAT_ENQ_KTHREAD);
        kthread_waits(taskc, cpu);
        scx_bpf_dsq_insert(p, SCX_DSQ_LOCAL, task_slice_ns, 0);
    }
    return cpu;
}

/*
 * A woken kernel thread preempts whatever runs, time-sensitive tasks included.
 * A requeued one (its slice ended) preempts only background work; on a
 * time-sensitive CPU it queues behind the time-sensitive tasks, so it cannot
 * keep pushing them aside. If another kernel thread interrupted it before it
 * used up a slice, it goes first.
 */
static __always_inline void kthread_enqueue(struct task_struct *p,
                                            struct task_ctx *taskc,
                                            u64 enq_flags)
{
    s32 cpu = scx_bpf_task_cpu(p);

    stat_inc(STAT_ENQ_KTHREAD);
#if WEIGHTED_FALLBACK_DSQ
    taskc->fallback_weighted = 0;
#endif
    if ((enq_flags & SCX_ENQ_WAKEUP) || cpu_cls((u32)cpu, p->pid) == CPU_BG)
        enq_flags |= SCX_ENQ_HEAD | SCX_ENQ_PREEMPT;
    else if (p->se.sum_exec_runtime - taskc->slept_exec_ns < task_slice_ns)
        enq_flags |= SCX_ENQ_HEAD;

    /* The CPU has already picked idle. Inserting the last runnable
     * thread locally will not by itself trigger another scheduling pass. */
    if (enq_flags & SCX_ENQ_LAST)
        scx_bpf_kick_cpu(cpu, SCX_KICK_IDLE);

    kthread_waits(taskc, cpu);
    scx_bpf_dsq_insert(p, SCX_DSQ_LOCAL, task_slice_ns, enq_flags);
}

/*
 * Starvation guard
 *
 * UFS starves background tasks while time-sensitive tasks keep every CPU busy.
 * sched_ext does not allow that: if a runnable task has not been picked for 30
 * s, the kernel watchdog ejects the scheduler. The watchdog only checks when a
 * task was last picked (p->scx.runnable_at), not whether it made progress.
 *
 * So the guard "touches" a starved task: it lets the task be picked and takes
 * the CPU away again before the task runs any of its own code. That resets the
 * watchdog clock, but the task cannot take a lock or do any work.
 *
 * Finding them: a BPF timer runs every 5 s and looks for background tasks that
 * have been runnable for starve_guard_ms (default 10 s), so each one is touched
 * within about 15 s.
 *  - Tasks in the cgroup and fallback DSQs are moved to the head of a CPU's
 *    local DSQ with SCX_ENQ_PREEMPT and marked starve_touch (guard_scan_dsq()).
 *  - Tasks already in a local DSQ cannot be moved. The timer sets guard_no_head
 *    on that CPU instead, so time-sensitive tasks queue behind them rather than
 *    ahead.
 *
 * The touch: when the task is picked, running() kicks its own CPU
 * (guard_touch()). The kick takes effect right after the switch: it empties the
 * slice and sets need_resched, so the task is switched out again at once.
 * stopping() charges it no time.
 *
 * Exception: a task that was preempted inside an RCU read-side section runs until
 * the next tick, once it has starved for 1 s. No grace period ends before it leaves
 * the section, and the kernel ejects the scheduler after an RCU stall of 21 s.
 * One task per CPU at a time, because the next one would preempt it.
 */
struct guard_timer_val {
    struct bpf_timer t;
};

struct {
    __uint(type, BPF_MAP_TYPE_ARRAY);
    __uint(max_entries, 1);
    __type(key, u32);
    __type(value, struct guard_timer_val);
} guard_timer SEC(".maps");

/*
 * HZ, measured since init: an extern CONFIG_HZ fails the load where the kernel config is missing.
 * Rounded down, and the smallest HZ (100) in the first second: the guard fires early, never late.
 */
static __always_inline u64 kernel_hz(void)
{
    u64 ms = bpf_ktime_get_ns() / (1000 * 1000) - hz_ms0;
    u64 j = bpf_jiffies64() - hz_jiffies0;

    if (ms < 1000 || j <= 100)
        return 100;
    return (j - 1) * 1000 / ms;
}

static __always_inline u64 guard_thresh_jiffies(void)
{
    return (u64)starve_guard_ms * kernel_hz() / 1000;
}

/* the field exists only with CONFIG_PREEMPT_RCU; without it, a section cannot be preempted */
struct task_struct___rcu {
    int rcu_read_lock_nesting;
} __attribute__((preserve_access_index));

static __always_inline bool in_rcu_section(struct task_struct *p)
{
    struct task_struct___rcu *t = (void *)p;

    return bpf_core_field_exists(t->rcu_read_lock_nesting) &&
           BPF_CORE_READ(t, rcu_read_lock_nesting) > 0;
}

/* The kernel watchdog's own clock: jiffies since the task became runnable, reset whenever it is picked. */
static __always_inline bool guard_is_starved(struct task_struct *p)
{
    u64 waited = bpf_jiffies64() - (u64)p->scx.runnable_at;

    if (!starve_guard_ms)
        return false;
    return (s64)waited >= (s64)guard_thresh_jiffies() ||
           ((s64)waited >= (s64)kernel_hz() && in_rcu_section(p));
}

static __always_inline void guard_touch(struct task_struct *p, struct task_ctx *taskc, u32 cpu)
{
    taskc->starve_touch = 1;	/* stopping(): no vtime charge */
    stat_inc(STAT_STARVE_TOUCH);
    if (in_rcu_section(p)) {
        p->scx.slice = GUARD_RCU_SLICE_NS;
        return;
    }
    /*
     * The kick runs from irq_work right after the switch to the task and sets
     * need_resched. The task wakes up inside schedule() (or a preemption path),
     * which loops while need_resched is set, so it is switched out again before
     * it runs any of its own code.
     */
    scx_bpf_kick_cpu(cpu, SCX_KICK_PREEMPT);
}

/* @taskc waits in the local DSQ of @cpu now: time-sensitive tasks must not overtake it again and again */
static __always_inline void local_waiting_inc(struct task_ctx *taskc,
                                              struct cpu_ctx *cpuc, u32 cpu)
{
    if (taskc->local_waiting)
        return;
    taskc->local_waiting = 1;
    taskc->local_waiting_cpu = cpu;
    if (__sync_fetch_and_add(&cpuc->local_waiting_nr, 1) == 0)
        cpuc->local_waiting_since = scx_bpf_now();
}

/* it runs or has left that local DSQ; returns whether the guard flagged that CPU */
static __always_inline bool local_waiting_dec(struct task_ctx *taskc)
{
    struct cpu_ctx *lc;
    bool flagged;

    if (!taskc->local_waiting)
        return false;
    taskc->local_waiting = 0;

    lc = find_cpu_ctx(taskc->local_waiting_cpu);
    if (!lc)
        return false;

    flagged = lc->guard_no_head;
    u32 old = __sync_fetch_and_sub(&lc->local_waiting_nr, 1);
    if (old == 0)
        __sync_fetch_and_add(&lc->local_waiting_nr, 1);
    else if (old == 1)
        lc->guard_no_head = 0;
    return flagged;
}

/* The task left a local DSQ without running: undo the guard's bookkeeping. */
static __always_inline void guard_forget(struct task_ctx *taskc)
{
    if (taskc->starve_touch) {
        struct cpu_ctx *c = find_cpu_ctx(taskc->starve_cpu);

        taskc->starve_touch = 0;
        if (c)
            cnt_dec_pending(c, taskc->starve_cpu, 0, 0);
    }
    local_waiting_dec(taskc);
}

static __always_inline s32 guard_pick_cpu(struct task_struct *p)
{
    s32 cpu = scx_bpf_task_cpu(p);

    if (cpu >= 0 && (u32)cpu < nr_cpus && bpf_cpumask_test_cpu(cpu, p->cpus_ptr))
        return cpu;

    cpu = bpf_cpumask_any_distribute(p->cpus_ptr);
    return (u32)cpu < nr_cpus ? cpu : -1;
}


s32 BPF_STRUCT_OPS(select_cpu, struct task_struct *p, s32 prev_cpu, u64 wake_flags)
{
    bool is_idle = false;

    struct task_ctx * taskc = bpf_task_storage_get(&task_ctx, p, 0, 0);
    if (!taskc) {
        scx_bpf_error("task_ctx lookup failed");
        return prev_cpu;
    }
#if WEIGHTED_FALLBACK_DSQ
    /* a direct insert from here is not weighted; enqueue() sets it again */
    taskc->fallback_weighted = 0;
#endif

    if (is_kthread(p))
        return kthread_select_cpu(p, taskc, prev_cpu, wake_flags);

#if PIN_TASKS && !LOCK_HINTING && !DEBUG
    s32 assigned = try_wake_assigned_sens(p, taskc);
    if (assigned >= 0)
        return assigned;
#endif

    struct cgroup *cgrp;
    struct cgrp_ctx *cgc;

    cgrp = task_cgroup(p);
    cgc = find_cgrp_ctx(cgrp);

    u8 sens_class = taskc->sens_class;

    // IF this is the time-sensitive class
    if (sens_class)
    {
        if ( taskc->last_cpu != nr_cpus && taskc->last_cpu != prev_cpu )
        {
            log("\tselect_cpu: MISMATCH in select_cpu, taskc->last_cpu=%u while prev_cpu=%d", 2, taskc->last_cpu, prev_cpu);
        }


        bool can_kick = false;
        taskc->sel_cpu = pick_cpu_to_kick_for_sens(p, prev_cpu, &is_idle, &can_kick);
        taskc->sel_cls = cpu_cls(taskc->sel_cpu, p->pid);

        log("\tselect_cpu: setting SEL CPU %d for pid %d (cls=%u)", 2, taskc->sel_cpu, p->pid, (u32)taskc->sel_cls);

        //if ( taskc->sel_cls == CPU_IDLING )
        //if( false )
        {
            s32 tgt = taskc->sel_cpu;
            u64 cgid = cgrp->kn->id;

            cgrp_enqueue_stat(cgrp, cgc, p->pid);
            task_enqueue_stat(p, taskc, cgid, is_idle, can_kick);
            taskc->sel_cpu = nr_cpus;

            bool is_behind = false;
            bool pi_block_preempt = false;
            struct cpu_ctx *tgtc = bpf_map_lookup_elem(&cpu_ctx, &tgt);
            if (tgtc)
            {
#if LOCK_HINTING
                pi_block_preempt =
                    __sync_fetch_and_add(&tgtc->pi_boost_cnt, 0) > 0;
#endif
                #if SENS_VTIME
                /* on the CPU's clock even when it is idle or runs background */
                is_behind = sens_vtime_behind(p, taskc, tgt, tgtc);
                if ( !is_idle && !can_kick )
                {

                    log("\tselect_cpu: pid %d cpu %u behind=%d (dsq_vtime=%llu)", sens_class, p->pid, tgt, is_behind, p->scx.dsq_vtime);
                }
                #endif
                
                cnt_add(taskc, tgtc, tgt, true, p->pid);
            }

            u64 sens_flags = SCX_ENQ_CPU_SELECTED;
            /* a waking task that is behind may preempt (not on re-enqueue) */
            if (is_idle || can_kick || (is_behind && !pi_block_preempt))
                sens_flags = sens_flags | SCX_ENQ_HEAD | SCX_ENQ_PREEMPT;
            /* starvation guard: queue behind starved local background tasks */
            if (tgtc && tgtc->guard_no_head)
                sens_flags &= ~SCX_ENQ_HEAD;

#if SENS_VTIME
            if (tgtc && !is_idle && !can_kick)
                sens_queue(p, taskc, tgt, 0, is_behind && !pi_block_preempt);
            else
#endif
            scx_bpf_dsq_insert(p, SCX_DSQ_LOCAL_ON | tgt, task_slice_ns, sens_flags);

            #if !PIN_TASKS
                sens_clear_claim(tgt, p->pid);
            #endif

            if ( is_idle )
                scx_bpf_kick_cpu(tgt, SCX_KICK_IDLE);
           //else if ( can_kick || is_behind)
           //     scx_bpf_kick_cpu(tgt, SCX_KICK_PREEMPT);


            bpf_cgroup_release(cgrp);
            return tgt;
        }

        bpf_cgroup_release(cgrp);

        return taskc->sel_cpu;
    }

    bpf_cgroup_release(cgrp);

    // ELSE: This is a Background task

	s32 cpu;
#if LOCAL_PARTITIONS
    if (reuse_worker_cpu(p, taskc->last_cpu, prev_cpu)) {
        cpu = taskc->last_cpu;
        is_idle = true;
    } else
#endif
        cpu = scx_bpf_select_cpu_dfl(p, prev_cpu, wake_flags, &is_idle);
    
	if (is_idle) {
    //if (is_idle && p->nr_cpus_allowed != nr_cpus) {
		struct cpu_ctx *cpuc = find_cpu_ctx(cpu);
		enum cpu_runcls cls = cpu_cls(cpu, 0);

		if ( cpuc && cls != CPU_SENS )
		{
			cnt_inc_pending(cpuc, cpu);

			cls = cpu_cls(cpu, 0);
			if ( cls != CPU_SENS )
			{
				set_bypassed_at(p, taskc);
				stat_inc(STAT_LOCAL);
#if WEIGHTED_FALLBACK_DSQ
                taskc->fallback_weighted = 0;
#endif
				scx_bpf_dsq_insert(p, SCX_DSQ_LOCAL, SCX_SLICE_DFL, 0);
				local_waiting_inc(taskc, cpuc, cpu);	/* starvation guard */
            }
			else
			{
				cnt_dec_pending(cpuc, cpu, 0, 0);
			}
		}
	}

	return cpu;


    // 1. Try to pick a fully idle CPU from the allowed mask
    // SCX_PICK_IDLE_CORE prefers physical cores that are totally idle
    // s32 idle_cpu = scx_bpf_pick_idle_cpu(p->cpus_ptr, SCX_PICK_IDLE_CORE);
    
    // if (idle_cpu >= 0) {
    //     return idle_cpu; // Found an idle CPU, move there immediately!
    // }

    // // 2. If no idle CPU, fall back to default (locality)
    // return scx_bpf_select_cpu_dfl(p, prev_cpu, wake_flags, &is_idle);
}

/* Kernel threads and time-sensitive tasks have their own paths. Only background
 * tasks with a restricted CPU mask use the fallback queues. */
static __always_inline bool uses_fallback(const struct task_struct *p)
{
    return p->nr_cpus_allowed != nr_cpus;
}

#if LOCAL_PARTITIONS
#define FALLBACK_PARTS 5

/* Serialize membership changes only. A task requeuing after a short
 * slice stays counted, so the common case needs no lock or shared write. */
private(FALLBACK) struct bpf_spin_lock fallback_lock;
static volatile u32 fallback_groups;

static __always_inline u64 fallback_id(u32 index)
{
    return (u64)(index % FALLBACK_PARTS + 1) << 48;
}

static __always_inline void leave_fallback(struct task_ctx *taskc, struct cgrp_ctx *cgc)
{
    if (!taskc || !taskc->in_fallback)
        return;

    taskc->in_fallback = 0;
    bpf_spin_lock(&fallback_lock);
    if (--cgc->nr_fallback == 0)
        fallback_groups--;
    bpf_spin_unlock(&fallback_lock);
}

static __always_inline u64 admission_dsq(struct task_ctx *taskc, struct cgrp_ctx *cgc,
                                         u32 cpu, bool local)
{
    if (!taskc->in_fallback) {
        taskc->in_fallback = 1;
        bpf_spin_lock(&fallback_lock);
        if (++cgc->nr_fallback == 1)
            fallback_groups++;
        bpf_spin_unlock(&fallback_lock);
    }

    /* Competing cgroups need a common virtual-time ordering. */
    if (!local || fallback_groups != 1)
        return FALLBACK_DSQ;
    stat_inc(STAT_PARTITION);
    return fallback_id(cpu);
}

static bool dispatch_partition(u32 cpu, struct cpu_ctx *cpuc)
{
    /* Admission counts a group before its first fallback insertion. */
    if (!fallback_groups)
        return false;

    /* Advance only on service. Rotate every partition-first turn once
     * the foreground goes away, or while draining a mixed workload. */
    u32 round = cpuc->fallback_round;
    u32 first = round >> 1;
    if (cpuc->sens_assigned_cnt && fallback_groups == 1)
        first = (round & 15) ? cpu : round >> 4;
    int i;

    /* A peer arrival sends new enqueues back to DSQ 0. Drain old
     * admissions without starving either side of the transition. */
    bool common_first = round & 1;
#pragma clang loop unroll(full)
    for (i = 0; i <= FALLBACK_PARTS; i++) {
        u64 id = (common_first ? i == 0 : i == FALLBACK_PARTS) ?
                 FALLBACK_DSQ : fallback_id(first + i - common_first);

        if (!scx_bpf_dsq_nr_queued(id))
            continue;
        if (cpu_cls(cpu, 0) == CPU_SENS)
            return false;
        cnt_inc_pending(cpuc, cpu);
        if (cpu_cls(cpu, 0) != CPU_SENS && ufs_dsq_move_to_local(id)) {
            cpuc->fallback_round = round + 1;
            return true;
        }
        cnt_dec_pending(cpuc, cpu, 0, 0);
    }
    return false;
}
#endif

/* per-tick limits, in .bss so the verifier sees unknown values and the loops converge */
static u32 guard_budget;	/* touches left in this tick */
static u32 guard_steps;		/* tasks inspected in the current DSQ */
static u32 guard_ncgrp;		/* cgroups inspected in this tick */
static u64 guard_tick = 1;
static bool guard_more;		/* a task waits until another one has left its RCU section */

/* Touch the starved tasks of one DSQ. */
static __always_inline void guard_scan_dsq(u64 dsq_id)
{
    struct task_struct *p;

    if (!guard_budget || scx_bpf_dsq_nr_queued(dsq_id) <= 0)
        return;

    guard_steps = 0;
    bpf_for_each(scx_dsq, p, dsq_id, 0) {
        struct task_ctx *taskc;
        struct cpu_ctx *dstc;
        s32 cpu;

        if (++guard_steps > GUARD_SCAN_MAX || !guard_budget)
            break;
        if (!guard_is_starved(p))
            continue;

        taskc = bpf_task_storage_get(&task_ctx, p, 0, 0);
        if (!taskc || taskc->sens_class)
            continue;

        cpu = guard_pick_cpu(p);
        if (cpu < 0)
            continue;
        dstc = find_cpu_ctx(cpu);
        if (!dstc)
            continue;
        if (dstc->guard_rcu_tick == guard_tick) {
            guard_more = true;
            continue;
        }
        if (in_rcu_section(p))
            dstc->guard_rcu_tick = guard_tick;

        /* before the move: the task may run on @cpu at once */
        taskc->starve_touch = 1;
        taskc->starve_cpu = cpu;
        cnt_inc_pending(dstc, cpu);

        if (scx_bpf_dsq_move(BPF_FOR_EACH_ITER, p, SCX_DSQ_LOCAL_ON | cpu,
                             SCX_ENQ_HEAD | SCX_ENQ_PREEMPT)) {
            guard_budget--;
            stat_inc(STAT_STARVE_GUARD);
        } else {
            taskc->starve_touch = 0;
            cnt_dec_pending(dstc, cpu, 0, 0);
        }
    }
}

static int starve_guard_timerfn(void *map, int *key, struct guard_timer_val *val)
{
    struct cgroup_subsys_state *pos;
    struct cgroup *root;
    u64 now = scx_bpf_now();
    u64 guard_ns = (u64)starve_guard_ms * 1000 * 1000;
    u32 i;

    /* background tasks in local DSQs: let them get ahead of time-sensitive tasks, see above */
    bpf_for(i, 0, nr_cpus) {
        struct cpu_ctx *cpuc = find_cpu_ctx(i);

        if (cpuc && cpuc->local_waiting_nr &&
            now - cpuc->local_waiting_since >= guard_ns)
            cpuc->guard_no_head = 1;
    }

    guard_tick++;
    guard_more = false;
    guard_budget = GUARD_MAX_TOUCH;
    guard_ncgrp = 0;
    guard_scan_dsq(FALLBACK_DSQ);
#if LOCAL_PARTITIONS
    bpf_for(i, 0, FALLBACK_PARTS)
        guard_scan_dsq(fallback_id(i));
#endif

    /* the DSQ of every cgroup, ID = cgroup ID (cgroup_init()) */
    root = bpf_cgroup_from_id(1);
    if (root) {
        bpf_rcu_read_lock();
        bpf_for_each(css, pos, &root->self, BPF_CGROUP_ITER_DESCENDANTS_PRE) {
            if (++guard_ncgrp > GUARD_MAX_CGROUPS || !guard_budget)
                break;
            guard_scan_dsq(pos->cgroup->kn->id);
        }
        bpf_rcu_read_unlock();
        bpf_cgroup_release(root);
    }

    if (bpf_timer_start(&val->t, guard_more ? GUARD_RCU_TICK_NS : GUARD_TICK_NS, 0))
        scx_bpf_error("starve_guard_timerfn: bpf_timer_start() failed");
    return 0;
}

/* A time-sensitive task was interrupted by a kernel thread: with a new slice each time, the background tasks and
 * kernel threads that wait in the local DSQ would never run. Not inlined: enqueue() is close to the stack limit. */
static __noinline bool local_waiting_goes_first(u32 cpu, u64 enq_flags)
{
    struct cpu_ctx *cpuc = find_cpu_ctx(cpu);

    return cpuc && cpuc->local_waiting_nr && !(enq_flags & SCX_ENQ_WAKEUP) && cpu == bpf_get_smp_processor_id();
}

void BPF_STRUCT_OPS(enqueue, struct task_struct *p, u64 enq_flags)
{
    struct task_ctx *taskc;
    struct cgroup *cgrp;
    struct cgrp_ctx *cgc;
    struct cpu_ctx *tgtc;
    bool kick_idle = false;

    taskc = bpf_task_storage_get(&task_ctx, p, 0, 0);
    if (!taskc) {
        scx_bpf_error("task_ctx lookup failed");
        return;
    }

    /* requeued before it ran (affinity, nice, policy, cpuset change): take back its count */
    guard_forget(taskc);
    cnt_release(taskc, p->pid, 0);

    if (is_kthread(p)) {
        kthread_enqueue(p, taskc, enq_flags);
        return;
    }

    cgrp = task_cgroup(p);

    cgc = find_cgrp_ctx(cgrp);
    if (!cgc)
        goto out_release;

    u64 cgid = cgrp->kn->id;

    bool is_idle = false;
    bool can_kick = false;
    u32 tgt = nr_cpus;

    cgrp_enqueue_stat( cgrp, cgc, p->pid );

#if LOCAL_PARTITIONS
    /* A runnable task can change CPU affinity without going to sleep. */
    if (taskc->in_fallback && !uses_fallback(p))
        leave_fallback(taskc, cgc);
#endif

    u8 sens_class = taskc->sens_class;

    if (sens_class)
    {
        const struct cpumask *allowed = (const struct cpumask *)p->cpus_ptr;

        bool sel_cpu_allowed = taskc->sel_cpu < nr_cpus &&
                               bpf_cpumask_test_cpu(taskc->sel_cpu, allowed);

        enum cpu_runcls cls = taskc->sel_cls;

        if (sel_cpu_allowed)
        {
            tgt = taskc->sel_cpu;
            is_idle  = (cls == CPU_IDLING);
            can_kick = (cls == CPU_BG);
        }
        else
        {
#if PIN_TASKS
            if (!(enq_flags & SCX_ENQ_WAKEUP))
                tgt = sens_cpu_requeue(p, taskc, enq_flags);
#endif
            if (tgt >= nr_cpus)
                tgt = pick_cpu_to_kick_for_sens(p, taskc->last_cpu, &is_idle, &can_kick);
            cls = cpu_cls(tgt, p->pid);
#if PIN_TASKS
            is_idle  = (cls == CPU_IDLING);
            can_kick = (cls == CPU_BG);
#endif
            taskc->sel_cls = cls;
        }

        tgtc = bpf_map_lookup_elem(&cpu_ctx, &tgt);

        // Task accounting
        task_enqueue_stat( p, taskc, cgid, is_idle, can_kick );
        taskc->sel_cpu = nr_cpus;

        bool is_behind = false;
        if (tgtc)
        {
            #if SENS_VTIME
            /* on the CPU's clock even when it is idle or runs background */
            is_behind = sens_vtime_behind(p, taskc, tgt, tgtc);
            if ( !is_idle && !can_kick )
            {

                log("\tenqueue: pid %d cpu %u behind=%d (dsq_vtime=%llu)", cgc->sens_class, p->pid, tgt, is_behind, p->scx.dsq_vtime);
            }
            #endif

            cnt_add(taskc, tgtc, tgt, true, p->pid);
        }
        
        // Task direct enqueue 
        u64 sens_flags = enq_flags | SCX_ENQ_CPU_SELECTED;// | SCX_ENQ_HEAD; //| SCX_ENQ_PREEMPT;

        if ( is_idle || can_kick )
            sens_flags = sens_flags | SCX_ENQ_HEAD | SCX_ENQ_PREEMPT;
        else if ( is_behind ) {
            /*
             * A task that was just preempted or used up its slice must not
             * preempt in turn, or two behind tasks preempt each other forever.
             * Only a waking task may preempt.
             */
            sens_flags = sens_flags | SCX_ENQ_HEAD;
            if (enq_flags & SCX_ENQ_WAKEUP)
                sens_flags = sens_flags | SCX_ENQ_PREEMPT;
        }
        /* starvation guard: queue behind starved local background tasks */
        if (tgtc && tgtc->guard_no_head)
            sens_flags &= ~SCX_ENQ_HEAD;
        if (local_waiting_goes_first(tgt, enq_flags))
            sens_flags &= ~(SCX_ENQ_HEAD | SCX_ENQ_PREEMPT);
        
#if WEIGHTED_FALLBACK_DSQ
        taskc->fallback_weighted = 0;
#endif
#if SENS_VTIME
        /* SCX_ENQ_LAST: dispatch() let @p keep the CPU (sens_dispatch()) */
        if (tgtc && !is_idle && !can_kick && !(enq_flags & SCX_ENQ_LAST))
            sens_queue(p, taskc, tgt, enq_flags, is_behind && (enq_flags & SCX_ENQ_WAKEUP));
        else
#endif
        scx_bpf_dsq_insert( p, SCX_DSQ_LOCAL_ON | tgt, task_slice_ns, sens_flags );

        #if !PIN_TASKS
            sens_clear_claim( tgt, p->pid );
        #endif

        if ( is_idle )
        {
            log("\tenqueue: direct kick IDLE CPU %d for pid %d", cgc->sens_class, tgt, p->pid);
            scx_bpf_kick_cpu(tgt, SCX_KICK_IDLE);
        }
        /* ENQ_LAST: this CPU already picked idle, make it dispatch again */
        else if (enq_flags & SCX_ENQ_LAST)
            scx_bpf_kick_cpu(tgt, SCX_KICK_IDLE);
        else if ( can_kick || is_behind )
        {
            //log("\tenqueue: direct kick PREEMPT CPU %d for pid %d ", /*cgc->sens_class*/2, tgt, p->pid);
            //scx_bpf_kick_cpu(tgt, SCX_KICK_PREEMPT);
        }
    }
    else
    {
        /* ENQ_LAST: this CPU already picked idle, make it dispatch again */
        if (enq_flags & SCX_ENQ_LAST)
            scx_bpf_kick_cpu(bpf_get_smp_processor_id(), SCX_KICK_IDLE);
        /* moved off a CPU a higher class took (cpu_release): wake an idle CPU for it */
        kick_idle = enq_flags & SCX_ENQ_REENQ;

        if (uses_fallback(p)) {
            set_bypassed_at(p, taskc);
    
            u32 cpu = bpf_get_smp_processor_id();
            struct cpu_ctx *cpuc = find_cpu_ctx(cpu);

#if WEIGHTED_FALLBACK_DSQ
            u64 tvtime = p->scx.dsq_vtime;
            #if SENS_ACTIVE_CHECK
            u64 slice = cpuc && cpu_sens_active(cpuc) ? BG_ACTIVE_SLICE_NS : task_slice_ns;
            #else
            u64 slice = task_slice_ns;
            #endif

            stat_inc(STAT_GLOBAL);
            cgrp_refresh_hweight(cgrp, cgc);

            if (time_before(tvtime, fallback_vtime_now - task_slice_ns))
                tvtime = fallback_vtime_now - task_slice_ns;

            taskc->fallback_weighted = 1;
            taskc->fallback_slice_ns = slice;
            u64 dsq = FALLBACK_DSQ;
#if LOCAL_PARTITIONS
            /* A wake can be handled on a remote waker. Partition only
             * a local short-slice requeue under foreground contention.
             * Track competing groups even if ineligible themselves. */
            bool local = cpuc && cpuc->sens_assigned_cnt &&
                         slice == BG_ACTIVE_SLICE_NS &&
                         !(enq_flags & SCX_ENQ_WAKEUP) &&
                         p->nr_cpus_allowed > 1 &&
                         cgc->nr_runnable <= p->nr_cpus_allowed &&
                         scx_bpf_task_cpu(p) == cpu &&
                         bpf_cpumask_test_cpu(cpu, p->cpus_ptr);
            dsq = admission_dsq(taskc, cgc, cpu, local);
#endif
            scx_bpf_dsq_insert_vtime(p, dsq, slice, tvtime, enq_flags);
#else
            stat_inc(STAT_GLOBAL);
            scx_bpf_dsq_insert(p, FALLBACK_DSQ, SCX_SLICE_DFL,
                enq_flags);
#endif
            goto out_release;
        }
        
        u64 tvtime = p->scx.dsq_vtime;

        /*
        * Limit the amount of budget that an idling task can accumulate
        * to one slice.
        */
        if (time_before(tvtime, cgc->tvtime_now - task_slice_ns))
            tvtime = cgc->tvtime_now - task_slice_ns;

        log("\tenqueue: NOT A DIRECT ENQUEUE ON CPU %d for pid %d on cgid %llu with slice %llu", cgc->sens_class, tgt, p->pid, cgid, task_slice_ns);

        // Credit once per DSQ residency
        increment_enq_count( taskc, cgc, cgid );
#if WEIGHTED_FALLBACK_DSQ
        taskc->fallback_weighted = 0;
#endif

        cgrp_enqueued(cgrp, cgc);

        scx_bpf_dsq_insert_vtime(p, cgrp->kn->id, task_slice_ns, tvtime, enq_flags);
    }

    log("\tenqueue: enqueue task %d (cgid %llu, q=%d) slice=%llu enq_count=%llu", cgc->sens_class, p->pid, cgrp->kn->id,
        scx_bpf_dsq_nr_queued(cgrp->kn->id), cgrp_slice_ns, cgc->enq_count);

out_release:
    if (kick_idle) {
        s32 idle = __COMPAT_scx_bpf_pick_idle_cpu_node(p->cpus_ptr,
                __COMPAT_scx_bpf_cpu_node(bpf_get_smp_processor_id()), 0);

        if (idle >= 0)
            scx_bpf_kick_cpu(idle, SCX_KICK_IDLE);
    }

    bpf_cgroup_release(cgrp);
}

/*
 * Add @delta to the active children's weight in @pcgc, for child @cgc.
 * time-sensitive children count in sens_weight_sum, too. The caller holds
 * cgv_tree_lock.
 */
static __always_inline void add_child_weight(struct cgrp_ctx *pcgc, struct cgrp_ctx *cgc, s64 delta)
{
    pcgc->child_weight_sum += delta;
    if (cgc->sens_class)
        pcgc->sens_weight_sum += delta;
}

/*
* Walk the cgroup tree to update the active weight sums as tasks wake up and
* sleep. The weight sums are used as the base when calculating the proportion a
* given cgroup or task is entitled to at each level.
*/
static void update_active_weight_sums(struct cgroup *cgrp, bool runnable)
{
    struct cgrp_ctx *cgc;
    bool updated = false;
    int idx;

    cgc = find_cgrp_ctx(cgrp);
    if (!cgc)
        return;

    /*
    * In most cases, a hot cgroup would have multiple threads going to
    * sleep and waking up while the whole cgroup stays active. In leaf
    * cgroups, ->nr_runnable which is updated with __sync operations gates
    * ->nr_active updates, so that we don't have to grab the cgv_tree_lock
    * repeatedly for a busy cgroup which is staying active.
    */
    if (runnable) {
        if (__sync_fetch_and_add(&cgc->nr_runnable, 1))
            return;
        stat_inc(STAT_ACT);
    } else {
        if (__sync_sub_and_fetch(&cgc->nr_runnable, 1))
            return;
        stat_inc(STAT_DEACT);
    }

    /*
    * If @cgrp is becoming runnable, its hweight should be refreshed after
    * it's added to the weight tree so that enqueue has the up-to-date
    * value. If @cgrp is becoming quiescent, the hweight should be
    * refreshed before it's removed from the weight tree so that the usage
    * charging which happens afterwards has access to the latest value.
    */
    if (!runnable)
        cgrp_refresh_hweight(cgrp, cgc);

    /* propagate upwards */
    bpf_for(idx, 0, cgrp->level) {
        int level = cgrp->level - idx;
        struct cgrp_ctx *cgc, *pcgc = NULL;
        bool propagate = false;

        cgc = find_ancestor_cgrp_ctx(cgrp, level);
        if (!cgc)
            break;
        if (level) {
            pcgc = find_ancestor_cgrp_ctx(cgrp, level - 1);
            if (!pcgc)
                break;
        }

        /*
        * We need the propagation protected by a lock to synchronize
        * against weight changes. There's no reason to drop the lock at
        * each level but bpf_spin_lock() doesn't want any function
        * calls while locked.
        */
        bpf_spin_lock(&cgv_tree_lock);

        if (runnable) {
            if (!cgc->nr_active++) {
                updated = true;
                if (pcgc) {
                    propagate = true;
                    add_child_weight(pcgc, cgc, cgc->weight);
                }
            }
        } else {
            if (!--cgc->nr_active) {
                updated = true;
                if (pcgc) {
                    propagate = true;
                    add_child_weight(pcgc, cgc, -(s64)cgc->weight);
                }
            }
        }

        bpf_spin_unlock(&cgv_tree_lock);

        if (!propagate)
            break;
    }

    if (updated)
        __sync_fetch_and_add(&hweight_gen, 1);

    if (runnable)
        cgrp_refresh_hweight(cgrp, cgc);
}

void BPF_STRUCT_OPS(runnable, struct task_struct *p, u64 enq_flags)
{
    struct cgroup *cgrp = task_cgroup(p);

#if DEBUG
    struct cgrp_ctx *cgc = find_cgrp_ctx(cgrp);
    u8 sens_class = cgc ? cgc->sens_class : 0;
    log("\trunnable: pid %d comm %s sens_class=%u", sens_class, p->pid, p->comm, sens_class);
#endif
    update_active_weight_sums(cgrp, true);
    bpf_cgroup_release(cgrp);
}

void BPF_STRUCT_OPS(running, struct task_struct *p)
{
    struct cgroup *cgrp;
    struct cgrp_ctx *cgc;
    struct cpu_ctx *cpuc;

    /* Update per-CPU current cgid immediately for selected CPU */
    cgrp = task_cgroup(p);
    cgc = find_cgrp_ctx(cgrp);

    u32 cpu = scx_bpf_task_cpu(p); /* not the current one if another CPU changes a running task */
    cpuc = find_cpu_ctx(cpu);

    if (cpuc && cpuc->sens_claim_pid == p->pid)
    {
        // Sometimes a process goes straight from select_cpu to running, skipping enqueue.
        // In that case, we need to clear the claim here.
        #if !PIN_TASKS
            sens_clear_claim(cpu, p->pid);
        #endif    
    }

    u64 cgid = cgrp->kn->id;
    struct task_ctx *taskc = bpf_task_storage_get(&task_ctx, p, 0, 0);
    u8 sens_class = taskc ? taskc->sens_class : 0;

    if (taskc) {
        taskc->last_cpu = cpu;
#if WEIGHTED_FALLBACK_DSQ
        /* the queue head sets the clock, not the largest charged vtime */
        if (taskc->fallback_weighted && time_before(fallback_vtime_now, p->scx.dsq_vtime))
            fallback_vtime_now = p->scx.dsq_vtime;
#endif

        /* starvation guard: touch a task the timer moved, or a background task leaving a flagged CPU */
        bool was_local = taskc->local_waiting, guard_flagged = local_waiting_dec(taskc);
        /* or one from select_cpu(), if a time-sensitive task waits for this CPU by now */
        if (taskc->starve_touch || (guard_flagged && !sens_class) ||
            (was_local && !sens_class && cpuc && READ_ONCE(cpuc->sens_cnt)))
            guard_touch(p, taskc, cpu);
        
        if (counted_cpu(taskc) == nr_cpus)
        {
            cnt_add(taskc, cpuc, cpu, sens_class, p->pid);
            /* kthread_enqueue() does not take a pending background slot */
            if (!is_kthread(p))
                cnt_dec_pending(cpuc, cpu, p->pid, cgid);
        }

#if LOCK_HINTING
        if (taskc->pi_waiter_cnt && taskc->sens_class &&
            !taskc->cgrp_sens_class)
            pi_boost_inc(taskc, cpu, p->pid);
#endif

#if DEBUG || SHARED_FOREGROUND || WEIGHTED_FALLBACK_DSQ
        taskc->run_start_exec_ns = p->se.sum_exec_runtime;
#endif
#if SENS_VTIME
        /* the vtime clock: the task that starts, the lowest queued (sens_dispatch());
         * kthreads are not ordered by vtime */
        if (cpuc && sens_class && !is_kthread(p)) {
            if (time_before(cpuc->sens_vtime_now, p->scx.dsq_vtime))
                WRITE_ONCE(cpuc->sens_vtime_now, p->scx.dsq_vtime);
            WRITE_ONCE(cpuc->sens_run_v0, p->scx.dsq_vtime);
            WRITE_ONCE(cpuc->sens_run_w, p->scx.weight);
            WRITE_ONCE(cpuc->sens_run_hw, taskc->sens_hweight);
            WRITE_ONCE(cpuc->sens_run_t0, bpf_ktime_get_ns());
        } else if (cpuc) {
            WRITE_ONCE(cpuc->sens_run_t0, 0);
        }
#endif
    } else {
        scx_bpf_error("running: task_ctx lookup failed for pid %d", p->pid);
    }

    log("\trunning cpu=%d: pid %d comm %s (cur_cgid <= %llu, slice=%llu)", (cgc ? 2 : 0), cpu, p->pid, p->comm, cgid, p->scx.slice);

    if (cgc) 
    {
        if (sens_class)
        {
            task_running_stat( p, taskc, cgid, cgc );
#if LOCK_HINTING
            if (!cgc->sens_class && p->scx.slice < task_slice_ns)
                p->scx.slice = task_slice_ns;
#endif
        }
        else
        {
            cgrp_running_stat( cgid, cgc, cpuc );
            #if SENS_ACTIVE_CHECK
            /* A direct wake or migration can bring a longer slice here. */
            if (cpuc && cpu_sens_active(cpuc) && p->scx.slice > BG_ACTIVE_SLICE_NS &&
                uses_fallback(p)) {
                p->scx.slice = BG_ACTIVE_SLICE_NS;
#if WEIGHTED_FALLBACK_DSQ
                if (taskc)
                    taskc->fallback_slice_ns = BG_ACTIVE_SLICE_NS;
#endif
            }
            #endif
        }

        // Decrement the enq_count if applicable and set the enq cgid to 0
        decrement_enq_count( taskc, cgc, cgid );

        /*
        * @cgc->tvtime_now always progresses forward as tasks start
        * executing. The test and update can be performed concurrently
        * from multiple CPUs and thus racy. Any error should be
        * contained and temporary. Let's just live with it.
        */
        if (time_before(cgc->tvtime_now, p->scx.dsq_vtime))
            cgc->tvtime_now = p->scx.dsq_vtime;
    }

    bpf_cgroup_release(cgrp);
}

/*
 * Self-demotion
 *
 * A task that moves itself to a background cgroup does so inside its
 * cgroup.procs write, holding cgroup_mutex and cgroup_threadgroup_rwsem. As
 * background it would starve under time-sensitive saturation with these held
 * and block every fork(), exit() and cgroup write (the PostgreSQL extension
 * does this: SET task_tier, §5.3).
 *
 * So it keeps its class (cgmove_hold) until the fexit below sees the write
 * return. The new class then applies in stopping() only when the task blocks
 * (a preempted one may hold the rwsem), never while it exits, and in any
 * stopping() after CGMOVE_HOLD_MAX_NS (bounds CPU-bound tasks and a lost fexit).
 */
#define CGMOVE_HELD		1
#define CGMOVE_RELEASED		2
#define CGMOVE_HOLD_MAX_NS	(1000ULL * 1000 * 1000)
#define PF_EXITING		0x00000004
#define SIGNAL_GROUP_EXIT	0x00000004

/* time-sensitive waiters boosting the task (lock hints) */
static __always_inline u32 pi_waiters(struct task_ctx *taskc)
{
#if LOCK_HINTING
    return taskc->pi_waiter_cnt;
#else
    return 0;
#endif
}

static __always_inline bool cgmove_self_demotion(struct task_struct *p,
                                                 struct task_ctx *taskc)
{
    return taskc->sens_class && !taskc->cgrp_sens_class && !pi_waiters(taskc) &&
           (void *)bpf_get_current_task_btf() == (void *)p;
}

/* cgroup.procs, cgroup.threads and the v1 tasks file are kernfs files */
SEC("fexit/kernfs_fop_write_iter")
int BPF_PROG(ufs_kernfs_write_exit, struct kiocb *iocb, struct iov_iter *iter,
             ssize_t ret)
{
    struct task_ctx *taskc;

    taskc = bpf_task_storage_get(&task_ctx, bpf_get_current_task_btf(), 0, 0);
    if (taskc && taskc->cgmove_hold == CGMOVE_HELD)
        taskc->cgmove_hold = CGMOVE_RELEASED;
    return 0;
}

static __always_inline void cgmove_apply(struct task_struct *p,
                                         struct task_ctx *taskc, bool runnable)
{
    if (!taskc || !taskc->cgmove_hold)
        return;
    /* SIGNAL_GROUP_EXIT is set before exit_signals(), PF_EXITING in it */
    if ((p->flags & PF_EXITING) || (p->signal->flags & SIGNAL_GROUP_EXIT))
        return;
    /*
     * Keep the class while the cgroup write has not returned (HELD) or the task did not block
     * (runnable: it was preempted), unless the hold is older than CGMOVE_HOLD_MAX_NS.
     */
    if ((taskc->cgmove_hold == CGMOVE_HELD || runnable) &&
        bpf_ktime_get_ns() - taskc->cgmove_hold_at < CGMOVE_HOLD_MAX_NS)
        return;

    taskc->cgmove_hold = 0;
    if (!pi_waiters(taskc))
        taskc->sens_class = taskc->cgrp_sens_class;
    stat_inc(STAT_SELF_DEMOTE_RELEASE);
}

/* vtime for @used ns; time-sensitive tasks of a time-sensitive cgroup also by its hweight (sens_charge()) */
static __always_inline u64 task_charge(struct task_struct *p, struct task_ctx *taskc,
                                       struct cgroup *cgrp, struct cgrp_ctx *cgc,
                                       int sens_class, u64 used)
{
#if SENS_VTIME
    if (sens_class && cgrp && cgc && cgc->sens_class && !is_kthread(p)) {
        cgrp_refresh_hweight(cgrp, cgc);
        taskc->sens_hweight = cgc->sens_hweight;
        return sens_charge(p, taskc, used);
    }
    taskc->sens_hweight = 0;
    if (!sens_class)
        taskc->sens_vtime_cpu = nr_cpus;	/* background vtime: off every clock */
#endif
    return used * 100 / p->scx.weight;
}

void BPF_STRUCT_OPS(stopping, struct task_struct *p, bool runnable)
{
    struct task_ctx *taskc;
    struct cgroup *cgrp;
    struct cgrp_ctx *cgc;

    u32 cpu = scx_bpf_task_cpu(p); /* not the current one if another CPU changes a running task */
    struct cpu_ctx *cpuc = find_cpu_ctx(cpu);


    int sens_class = 0;
    taskc = bpf_task_storage_get(&task_ctx, p, 0, 0);
    if (!taskc) {
        scx_bpf_error("task_ctx lookup failed");
        goto log_and_out;
    }

    cgrp = task_cgroup(p);
    cgc = find_cgrp_ctx(cgrp);

    u64 cgid = cgrp ? cgrp->kn->id : 0;

    sens_class = taskc->sens_class;

    /* starvation guard: a touch is not charged */
    bool touched = taskc->starve_touch;
    taskc->starve_touch = 0;

    u64 charged_slice = task_slice_ns;
#if WEIGHTED_FALLBACK_DSQ
    bool weighted = taskc->fallback_weighted && cgc && !cgc->sens_class;
    /* Direct wakes can receive a short slice without visiting a weighted DSQ. */
    if (taskc->fallback_slice_ns)
        charged_slice = taskc->fallback_slice_ns;
#endif
    u64 used = charged_slice > p->scx.slice ? charged_slice - p->scx.slice : 0;
    if (touched)
        used = 0;

#if SHARED_FOREGROUND
    /* SCX_ENQ_PREEMPT clears the victim's remaining slice. On shared
     * foreground CPUs a wakeup can interrupt a very short run, so cap
     * that charge at the actual execution time since running(). */
    if (!p->scx.slice && cpuc && cpuc->sens_assigned_cnt > 1) {
        u64 elapsed = p->se.sum_exec_runtime - taskc->run_start_exec_ns;

        if (elapsed < used)
            used = elapsed;
    }
#endif

#if WEIGHTED_FALLBACK_DSQ
    /* Pinned fallback tasks carry the cgroup weight directly. */
    if (weighted) {
        /* a short background slice ends at the tick: charge the time it ran */
        if (!touched)
            used = p->se.sum_exec_runtime - taskc->run_start_exec_ns;
        p->scx.dsq_vtime += used * HWEIGHT_ONE / (cgc->hweight ?: 1);
    } else {
        p->scx.dsq_vtime += task_charge(p, taskc, cgrp, cgc, sens_class, used);
    }
    taskc->fallback_weighted = 0;
    taskc->fallback_slice_ns = 0;
#else
    p->scx.dsq_vtime += task_charge(p, taskc, cgrp, cgc, sens_class, used);
#endif

	if (cgc && taskc->bypassed_at)
    {
		__sync_fetch_and_add(&cgc->cvtime_delta,
				     (p->se.sum_exec_runtime - taskc->bypassed_at) *
				     HWEIGHT_ONE / (cgc->hweight ?: 1));
		taskc->bypassed_at = 0;
	}

	bpf_cgroup_release(cgrp);

log_and_out:
/* Clear per-CPU current cgid only on sleep so select_cpu can consider this CPU again */

#if SENS_VTIME
    if (cpuc)
        WRITE_ONCE(cpuc->sens_run_t0, 0);	/* no time-sensitive task runs here until the next running() */
#endif
    if ( taskc )
    {
        u32 cnt_cpu = cnt_release(taskc, p->pid, cgid);

        if (!runnable)
            taskc->slept_exec_ns = p->se.sum_exec_runtime;

        if ( cnt_cpu < nr_cpus && cnt_cpu != cpu )
        {
            log("\tstopping: ERROR, counted on cpu %d != cpu (%d) for pid %d!!!", sens_class, cnt_cpu, cpu, p->pid);
        }

#if LOCK_HINTING
        /* after the count: see pi_set_task_sens() */
        pi_boost_dec(taskc, p->pid);
#endif
    }

    /* a self-demotion takes effect once its cgroup write has returned
     * and the task stops voluntarily */
    cgmove_apply(p, taskc, runnable);
    
#if DEBUG
    u64 delta = taskc ? ( p->se.sum_exec_runtime - taskc->run_start_exec_ns ) : 0;

    if ( delta > 500000 && !sens_class )
    {
        log("\tstopping: WARNING, pid %d on cpu %d comm %s ran %llu ns", sens_class, p->pid, cpu, p->comm, delta);
    }

    if ( !runnable )
    {
        log("\tstopping: cpu %d sleep pid %d comm %s (cur_cgid cleared, ran %llu ns)", sens_class, cpu, p->pid, p->comm, delta);
    }
    else if (p->scx.slice > 0)
    {
        log("\tstopping: preempt pid %d comm %s on cpu %d (slice_left=%u, ran %llu ns)", sens_class, p->pid, p->comm, cpu, p->scx.slice, delta);
    }
    else
    {
        log("\tstopping: timeslice/yield pid %d comm %s on cpu %d (ran %llu ns)", sens_class, p->pid, p->comm, cpu, delta);
    }
#endif 
}

#define DEQUEUE_SLEEP 1
void BPF_STRUCT_OPS(dequeue, struct task_struct *p, u64 deq_flags)
{
    if (deq_flags & DEQUEUE_SLEEP)
    {
        log("\tdequeue: SLEEP pid %d comm %s", 1, p->pid, p->comm);
    }
    else 
    {
        log("\tdequeue: pid %d comm %s state %u", 1, p->pid, p->comm, p->__state);
    }
}

void BPF_STRUCT_OPS(quiescent, struct task_struct *p, u64 deq_flags)
{
    struct cgrp_ctx *cgc;
    struct cgroup *cgrp;

    cgrp = task_cgroup(p);
    update_active_weight_sums(cgrp, false);

    cgc = find_cgrp_ctx(cgrp);

    // Decrement the enq_count if applicable and set the enq cgid to 0
    if ( cgc )
    {
        struct task_ctx *taskc = bpf_task_storage_get(&task_ctx, p, 0, 0);
        if (!taskc)
            scx_bpf_error("quiescent: task_ctx lookup failed for pid %d", p->pid);
        decrement_enq_count( taskc, cgc, cgrp->kn->id );
#if LOCAL_PARTITIONS
        leave_fallback(taskc, cgc);
#endif
    }

    // Remove vtime tracking entry for this task
    #if DEBUG
    {
        __u32 pid = (__u32)p->pid;
        bpf_map_delete_elem(&task_vtime_map, &pid);
    }
    #endif

    bpf_cgroup_release(cgrp);
}

void BPF_STRUCT_OPS(cgroup_set_weight, struct cgroup *cgrp, u32 weight)
{
    struct cgrp_ctx *cgc, *pcgc = NULL;

    cgc = find_cgrp_ctx(cgrp);
    if (!cgc)
        return;

    if (cgrp->level) {
        pcgc = find_ancestor_cgrp_ctx(cgrp, cgrp->level - 1);
        if (!pcgc)
            return;
    }

    bpf_spin_lock(&cgv_tree_lock);
    /* the parent's sums hold the weights of its active children only */
    if (pcgc && cgc->nr_active)
        add_child_weight(pcgc, cgc, (s64)weight - cgc->weight);
    cgc->weight = weight;
    bpf_spin_unlock(&cgv_tree_lock);

    /* *** invalidate cached hweights so refresh actually runs *** */
    __sync_fetch_and_add(&hweight_gen, 1);

    /* Optional: refresh now if active so next dispatch uses new hweight */
    if (cgc->nr_active)
        cgrp_refresh_hweight(cgrp, cgc);
}

inline static void try_stash_node( u64 cgid, struct cgrp_ctx *cgc, struct bpf_rb_root *cgv_tree, struct cgv_node *cgv_node, s32 cpu )
{
    if ( NULL == cgc || NULL == cgv_tree || NULL == cgv_node ) return;

    __sync_val_compare_and_swap( &cgc->queued, 1, 0 );

    /* it may replace the node of a cgroup_init() that just ran */
    cgv_node->gen = READ_ONCE( cgc->node_gen );
    cgv_node = bpf_kptr_xchg(&cgc->node, cgv_node);
    log("\tdispatch: STASHING node for cgid %llu on cpu %d", cgc->sens_class, cgid, cpu );

    u64 enq_count =__sync_fetch_and_add( &cgc->enq_count, 0 );
    u32 qsz  = scx_bpf_dsq_nr_queued( cgid );

    if ( ( enq_count > 0 || qsz > 0 ) && 0 == __sync_val_compare_and_swap( &cgc->queued, 0, 1 ) ) // Race condition with enqueue, we must undo the stash!
    {
        log("\tdispatch: RACE-CONDITION with enqueue, undoing STASH cgid %llu on cpu %d (qsz=%u)", cgc->sens_class, cgid, cpu, qsz);

        struct cgv_node *back = bpf_kptr_xchg(&cgc->node, NULL);
        if ( back )
        {
            bpf_spin_lock( &cgv_tree_lock );
            
            cgrp_cap_budget( back, cgc );

            bpf_rbtree_add( cgv_tree, &back->rb_node, cgv_node_less );

            bpf_spin_unlock( &cgv_tree_lock );
        }
    }

    if ( cgv_node ) bpf_obj_drop( cgv_node );
}

/* nodes that a dispatch() has taken off the background tree and not put back yet */
static u32 bg_nodes_out;

static bool try_pick_next_cgroup(u64 *cgidp, struct bpf_rb_root *cgv_tree, s32 cpu, struct cpu_ctx *cpuc)
{
    struct bpf_rb_node *rb_node;
    struct cgrp_ctx *cgc = NULL;
    struct cgv_node *cgv_node = NULL;
    struct cgroup *cgrp;
    u64 cgid;
    u32 gen;

    bpf_spin_lock(&cgv_tree_lock);

    rb_node = bpf_rbtree_first(cgv_tree);
    if (!rb_node) {
        bool out = bg_nodes_out;

        bpf_spin_unlock(&cgv_tree_lock);
        stat_inc(STAT_PNC_NO_CGRP);
        /* its cgroup may have work: look again once this CPU is idle */
        if (out)
            scx_bpf_kick_cpu(cpu, SCX_KICK_IDLE);
        if ( cpu < NR_CPUS_LOG ) log("\t\ttry_pick_next_cgroup: no cgroup found (is time-sensitive tree %d)", (&cgv_tree_sens == cgv_tree) ? 1 : 0, &cgv_tree_sens == cgv_tree);
        return true;
    }

    rb_node = bpf_rbtree_remove(cgv_tree, rb_node);
    if (!rb_node) {
        bpf_spin_unlock(&cgv_tree_lock);
        scx_bpf_error("node could not be removed");
        return true;
    }

    cgv_node = container_of(rb_node, struct cgv_node, rb_node);
    cgid = cgv_node->cgid;
    gen = cgv_node->gen;
    __sync_fetch_and_add(&bg_nodes_out, 1);
    bpf_spin_unlock(&cgv_tree_lock);

    cgrp = bpf_cgroup_from_id(cgid);

    if (cgrp) cgc = bpf_cgrp_storage_get(&cgrp_ctx, cgrp, 0, 0);
    /* an old node: the cpu controller was off, the DSQ is gone or a new one */
    if (!cgrp || !cgc || gen != READ_ONCE(cgc->node_gen))
    {
        stat_inc(STAT_PNC_GONE);
        log("\t\ttry_pick_next_cgroup: !cgrp || !cgc (is time-sensitive tree %d)", (&cgv_tree_sens == cgv_tree) ? 1 : 0, &cgv_tree_sens == cgv_tree);

        bpf_obj_drop( cgv_node );
        __sync_fetch_and_sub(&bg_nodes_out, 1);
        if (cgrp) bpf_cgroup_release(cgrp);

        return true;
    }

    /* Only unrestricted background tasks enter a per-cgroup DSQ.
     * A sibling's affinity is not a valid filter for the whole queue.
     * move_to_local checks each task's current mask before migration.
     * time-sensitive placement uses each task's mask too (assign_sens_cpu()).
     */
    enum cpu_runcls cls = cpu_cls(cpu, 0);
    if ( cls == CPU_SENS )
    {
        bpf_spin_lock(&cgv_tree_lock);
        bpf_rbtree_add(cgv_tree, &cgv_node->rb_node, cgv_node_less);
        __sync_fetch_and_sub(&bg_nodes_out, 1);
        bpf_spin_unlock(&cgv_tree_lock);

        bpf_cgroup_release(cgrp);
        return true;
    }

    cnt_inc_pending(cpuc, cpu);

    cls = cpu_cls(cpu, 0);
    if ( cls == CPU_SENS )
    {
        cnt_dec_pending(cpuc, cpu, 0, cgid);

        bpf_spin_lock(&cgv_tree_lock);
        bpf_rbtree_add(cgv_tree, &cgv_node->rb_node, cgv_node_less);
        __sync_fetch_and_sub(&bg_nodes_out, 1);
        bpf_spin_unlock(&cgv_tree_lock);

        bpf_cgroup_release(cgrp);
        return true;
    }

    u64 enq_count =__sync_fetch_and_add(&cgc->enq_count, 0);

    if (ufs_dsq_move_to_local(cgid))
    {
        if ( cpu < NR_CPUS_LOG ) log("\t\ttry_pick_next_cgroup: ufs_dsq_move_to_local(%llu, %d) SUCCEEDED (is time-sensitive tree %d) (enq_count=%llu)", cgc->sens_class, cgid, cpu, &cgv_tree_sens == cgv_tree, enq_count);

        if (cpuc)
        {
            cgrp_dispatch_stat( cgid, cgc, cpuc );
        }
    }
    else
    {
        cnt_dec_pending(cpuc, cpu, 0, cgid);

        if ( cpu < NR_CPUS_LOG ) log("\t\ttry_pick_next_cgroup: ufs_dsq_move_to_local(%llu, %d) FAILED (is time-sensitive tree %d) (enq_count=%llu)", cgc->sens_class, cgid, cpu, &cgv_tree_sens == cgv_tree, enq_count);

        if ( enq_count == 0 )
        {
            // TRUE-EMPTY: remove & stash if it’s still the same head
            stat_inc(STAT_PNC_EMPTY);

            log("\tdispatch: TRUE EMPTY for cgid %llu on cpu %d", cgc->sens_class, cgid, cpu );
            try_stash_node( cgid, cgc, cgv_tree, cgv_node, cpu );
            __sync_fetch_and_sub(&bg_nodes_out, 1);

            bpf_cgroup_release(cgrp);

            return false;
        }


        /* Tasks exist (qsz > 0), but move_to_local returned 0.
        * This means tasks are pinned to other CPUs. We must rotate the tree
        * to avoid Head-of-Line blocking. */

        bpf_spin_lock(&cgv_tree_lock);
        cgv_node->cvtime += cgrp_slice_ns * HWEIGHT_ONE / (cgc->hweight ?: 1);
        bpf_rbtree_add(cgv_tree, &cgv_node->rb_node, cgv_node_less);
        __sync_fetch_and_sub(&bg_nodes_out, 1);
        bpf_spin_unlock(&cgv_tree_lock);
        
        bpf_cgroup_release(cgrp);
        return true; // Return true so dispatch loop tries the next node
    }

    /*
    * Successfully consumed from the cgroup. This will be our current
    * cgroup for the new slice. Refresh its hweight.
    */
    cgrp_refresh_hweight(cgrp, cgc);

    log("\tdispatch: charging cvtime for cgid %llu!!!", 0, cgid );

    bpf_spin_lock(&cgv_tree_lock);

    if (time_before(cvtime_now, cgv_node->cvtime))
        cvtime_now = cgv_node->cvtime;

    /*
    * Charge the full slice upfront and exact later according to
    * actual consumption. Prevents lowpri thundering herd.
    */
    cgv_node->cvtime += cgrp_slice_ns * HWEIGHT_ONE / (cgc->hweight ?: 1);
    cgrp_cap_budget(cgv_node, cgc); 

    bpf_rbtree_add(cgv_tree, &cgv_node->rb_node, cgv_node_less);
    __sync_fetch_and_sub(&bg_nodes_out, 1);

    bpf_spin_unlock(&cgv_tree_lock);

    *cgidp = cgid;
    stat_inc(STAT_PNC_NEXT);

    log("\tdispatch: try_pick_next_cgroup picked new cgroup %llu! for cpu %d (tree sizes sens=%u bg=%u)", cgc->sens_class, cgid, cpu, cls_get_sens(), cls_get_bg());
    
    bpf_cgroup_release(cgrp);

    return true;
}


void BPF_STRUCT_OPS(dispatch, s32 cpu, struct task_struct *prev)
{
    struct cpu_ctx *cpuc;
    struct cgrp_ctx *cgc;
    struct cgroup *cgrp;
    u64 now = scx_bpf_now();

    cpuc = find_cpu_ctx(cpu);
    if (!cpuc)
        return;

#if LOCK_HINTING
    // --- MULTI-LOCK PRIORITY INVERSION BYPASS ---

    pg_rb_try_drain();

    log("\tdispatch: dispatch called on cpu %d", 2, cpu);

#pragma clang loop unroll(full)
    for (u32 i = 0; i < FCG_MAX_PI_EVENTS; i++) {
        u32 key = i;
        u32 *slot = bpf_map_lookup_elem(&global_pi_board, &key);

        if (slot && *slot != 0) {
            bool pulled = false;
            u32 pid_to_pull = *slot;

            log("\tdispatch bypass: found slot for pid %u on cpu %d",
                2, pid_to_pull, cpu);

            struct task_struct *owner_task =
                bpf_task_from_pid(pid_to_pull);
            if (!owner_task) {
                log("\tdispatch bypass: dead task pointer for pid %u on cpu %d",
                    2, pid_to_pull, cpu);
                __sync_val_compare_and_swap(slot, pid_to_pull, 0);
                continue;
            }

            struct task_ctx *owner_ctx =
                bpf_task_storage_get(&task_ctx, owner_task, 0, 0);
            if (!owner_ctx) {
                log("\tdispatch bypass: NULL ctx for pid %u on cpu %d",
                    2, pid_to_pull, cpu);
                bpf_task_release(owner_task);
                continue;
            }
            enum pi_holder_queue where = pi_holder_queue(owner_task);
            bool boosted = READ_ONCE(owner_ctx->pi_waiter_cnt);

            /* the boost is over, or a local queue holds it: the slot is done */
            if (!boosted || where == PI_HOLDER_LOCAL)
                __sync_val_compare_and_swap(slot, pid_to_pull, 0);
            /* only a holder in a background queue needs the pull */
            if (!boosted || where != PI_HOLDER_BG) {
                bpf_task_release(owner_task);
                continue;
            }

            const struct cpumask *allowed =
                (const struct cpumask *)owner_task->cpus_ptr;
            u32 dst_cpu = cpu;
            u64 dst_dsq = SCX_DSQ_LOCAL;

            if (!bpf_cpumask_test_cpu((s32)dst_cpu, allowed)) {
                dst_cpu = owner_ctx->last_cpu;
                if (dst_cpu >= nr_cpus ||
                    !bpf_cpumask_test_cpu((s32)dst_cpu, allowed)) {
                    log("\tdispatch bypass: cpuset rejected pid %u on cpu %d (last_cpu=%u)",
                        2, pid_to_pull, cpu, dst_cpu);
                    bpf_task_release(owner_task);
                    continue;
                }
                dst_dsq = SCX_DSQ_LOCAL_ON | dst_cpu;
            }

            struct cpu_ctx *dstc = find_cpu_ctx(dst_cpu);
            if (!dstc) {
                log("\tdispatch bypass: NULL cpu ctx for pid %u on dst cpu %u",
                    2, pid_to_pull, dst_cpu);
                bpf_task_release(owner_task);
                continue;
            }

            u64 cgid_to_pull = owner_ctx->current_cgid;
#if DEBUG
            char cg_name_buf[32];
            struct cgroup *owner_cgrp =
                bpf_cgroup_from_id(cgid_to_pull);
            bpf_probe_read_kernel(&cg_name_buf, sizeof(cg_name_buf),
                                  owner_cgrp && owner_cgrp->kn ?
                                  owner_cgrp->kn->name : NULL);
            log("\tdispatch bypass: cgroup for pid %u on cpu %d: %s",
                2, pid_to_pull, cpu, cg_name_buf);
            if (owner_cgrp)
                bpf_cgroup_release(owner_cgrp);
#endif

            /* dst_cpu is in the owner's mask (checked above) */
            {
                struct bpf_iter_scx_dsq it;
                struct task_struct *queued;
                u64 src_dsq = cgid_to_pull;

                if (owner_task->nr_cpus_allowed != nr_cpus)
                    src_dsq = FALLBACK_DSQ;

                bpf_iter_scx_dsq_new(&it, src_dsq, 0);

                int steps = 0;
                while ((queued = bpf_iter_scx_dsq_next(&it))) {
                    if (++steps > PI_SCAN_MAX)
                        break;

                    log("\tdispatch bypass: iterating %u", 2, queued->pid);

                    if (queued->pid == pid_to_pull) {
                        log("\tdispatch bypass: found pid %u in cgid %llu",
                            2, pid_to_pull, cgid_to_pull);

                        if (scx_bpf_dsq_move(&it, queued, dst_dsq,
                                             SCX_ENQ_PREEMPT)) {
                            __sync_val_compare_and_swap(slot, pid_to_pull, 0);

                            pi_boost_inc(owner_ctx, dst_cpu, pid_to_pull);
                            cnt_inc_pending(dstc, dst_cpu);
                            dstc->cur_bg_cgid = cgid_to_pull;
                            dstc->cur_bg_at = now;
                            pulled = true;
                            stat_inc(STAT_LOCK_HINT_DISPATCH_BOOST);

                            if (dst_cpu != cpu)
                                scx_bpf_kick_cpu(dst_cpu,
                                                 SCX_KICK_PREEMPT);

                            log("\tdispatch bypass: boosted pid %u on dst cpu %u from cpu %d",
                                2, pid_to_pull, dst_cpu, cpu);
                            break;
                        } else {
                            log("\tdispatch bypass: failed to move pid %u to dst cpu %u from cpu %d",
                                2, pid_to_pull, dst_cpu, cpu);
                        }
                    }
                }

                log("\tdispatch bypass: finished scanning for pid %u on cpu %d dst cpu %u (cgid %llu)",
                    2, pid_to_pull, cpu, dst_cpu, cgid_to_pull);
                bpf_iter_scx_dsq_destroy(&it);
            }

            bpf_task_release(owner_task);
            if (pulled)
                return;
        }
    }

    // --- END BYPASS ---
#endif

#if SENS_VTIME
    /* not by sens_cnt: cgroup_move() and an ending boost take the count of a queued task */
#if LOCK_HINTING
    if (READ_ONCE(pi_nr_boosted) && sens_steal_from_boosted(cpu))
        return;
#endif
    if (sens_dispatch(cpu, prev))
        return;
#endif

    if (!cpuc->cur_bg_cgid)
        goto pick_next_cgroup;

    enum cpu_runcls cls = cpu_cls(cpu, 0);
    if ( cls == CPU_SENS )
    {
        stat_inc(STAT_CNS_GONE);

        log("\tdispatch: CANCELLED on CPU %d as it is running time-sensitive (last background %llu at %llu)", 0, cpu, cpuc->cur_bg_cgid, cpuc->cur_bg_at);
        prev_keeps_cpu(prev);
        return;
    }

    /*
     * time-sensitive fast path: skip the heavy "keep cgroup" and cvtime debt
     * paths that take cgv_tree_lock. Just reset and go straight to a
     * single-shot background dispatch attempt.
     */
    #if SENS_ACTIVE_CHECK
    if ( cpu_sens_active(cpuc) )
        goto pick_next_cgroup;
    #endif

    if ( time_before(now, cpuc->cur_bg_at + cgrp_slice_ns) ) {

        cgrp = bpf_cgroup_from_id(cpuc->cur_bg_cgid);
        if (cgrp) {
            cgc = bpf_cgrp_storage_get(&cgrp_ctx, cgrp, 0, 0);
        }

        /* If current is background and any time-sensitive task waits, try those first. */
        if ( cgrp && cgc && cgc->sens_class == 0 ) 
        {
            log("\tdispatch: Should we stay on same CPU %d for cgroup %llu with sens=%llu", 0, cpu, cpuc->cur_bg_cgid, cls_get_sens());

            bpf_cgroup_release( cgrp );
            goto pick_next_cgroup;
        }
        
        if (ufs_dsq_move_to_local(cpuc->cur_bg_cgid)) {
            stat_inc(STAT_CNS_KEEP);

            log("\tdispatch: ufs_dsq_move_to_local(%llu, %d) SUCCEEDED in KEEP path", 0, cpuc->cur_bg_cgid, cpu);

            if ( cgrp )
            {
                cgrp_dispatch_stat( cpuc->cur_bg_cgid, cgc, cpuc );

                log("\tdispatch: staying on same CPU %d for cgroup %llu", 0, cpu, cpuc->cur_bg_cgid);

                bpf_cgroup_release(cgrp);
            }
            else
            {
                log("\tdispatch: staying on same CPU %d for task with no cgroup", 0, cpu);
            }

            cnt_inc_pending(cpuc, cpu);

            return;
        }

        if ( cgrp )
        {
            log("\tdispatch: cannot stay on CPU %d as it is empty for cgroup %llu", 0, cpu, cpuc->cur_bg_cgid);

            bpf_cgroup_release(cgrp);

            goto pick_next_cgroup;
        }

        stat_inc(STAT_CNS_EMPTY);
    
    } else {
        stat_inc(STAT_CNS_EXPIRE);
    }

    /*
    * The current cgroup is expiring. It was already charged a full slice.
    * Calculate the actual usage and accumulate the delta.
    */
    cgrp = bpf_cgroup_from_id(cpuc->cur_bg_cgid);
    if (!cgrp) {
        stat_inc(STAT_CNS_GONE);
        goto pick_next_cgroup;
    }

    cgc = bpf_cgrp_storage_get(&cgrp_ctx, cgrp, 0, 0);
    if (cgc) {
		s64 delta = now - cpuc->cur_bg_at - cgrp_slice_ns;

		bpf_spin_lock(&cgv_tree_lock);
		/* keep the dividends positive, BPF division is unsigned */
		if (delta >= 0)
			__sync_fetch_and_add(&cgc->cvtime_delta,
					     (u64)delta * HWEIGHT_ONE /
					     (cgc->hweight ?: 1));
		else
			__sync_fetch_and_sub(&cgc->cvtime_delta,
					     (u64)-delta * HWEIGHT_ONE /
					     (cgc->hweight ?: 1));
		bpf_spin_unlock(&cgv_tree_lock);
    } else {
        stat_inc(STAT_CNS_GONE);
    }

    bpf_cgroup_release( cgrp );

pick_next_cgroup:
    cpuc->cur_bg_at = now;
    cpuc->cur_bg_cgid = 0;

#if LOCAL_PARTITIONS
    if (dispatch_partition(cpu, cpuc))
        return;
#else
	if ( scx_bpf_dsq_nr_queued(FALLBACK_DSQ) > 0 )
	{
		enum cpu_runcls cls = cpu_cls(cpu, 0);
		if ( cls != CPU_SENS )
		{
			cnt_inc_pending(cpuc, cpu);

			cls = cpu_cls(cpu, 0);
			if ( cls != CPU_SENS )
			{
				if (ufs_dsq_move_to_local(FALLBACK_DSQ)) {
					return;
				}
			}

			cnt_dec_pending(cpuc, cpu, 0, 0);
		}
	}

#endif

    if ( cls_get_bg() != 0 )
    {
        if ( cpu < NR_CPUS_LOG )
            log("\tdispatch: pick_next_cgroup trying to move background to local (size %u) on cpu %d", 0, cls_get_bg(), cpu);

        #if SENS_ACTIVE_CHECK
        bpf_repeat(cpu_sens_active(cpuc) ? 2 : CGROUP_MAX_RETRIES) {
        #else
        bpf_repeat(CGROUP_MAX_RETRIES) {
        #endif
            if (try_pick_next_cgroup( &cpuc->cur_bg_cgid, &cgv_tree_bg, cpu, cpuc )) {
                return;
            }
        }
    }
    else
    {
        stat_inc(STAT_CNS_EMPTY);
        prev_keeps_cpu(prev);
        return;
    }

    /*
    * This only happens if try_pick_next_cgroup() races against enqueue
    * path for more than CGROUP_MAX_RETRIES times, which is extremely
    * unlikely and likely indicates an underlying bug. There shouldn't be
    * any stall risk as the race is against enqueue.
    */
    if ( cpu < NR_CPUS_LOG )
    {
        log("\t\t\tdispatch: pick_next_cgroup failed for cpu %d!!! (tree sizes sens=%u bg=%u)", 0, cpu, cls_get_sens(), cls_get_bg());

        stat_inc(STAT_PNC_FAIL);
    }
}

s32 BPF_STRUCT_OPS(init_task, struct task_struct *p,
        struct scx_init_task_args *args)
{
    struct cgroup *cgrp = args->cgroup, *anc = NULL;
    struct task_ctx *taskc;
    struct cgrp_ctx *cgc;

    /*
    * @p is new. Let's ensure that its task_ctx is available. We can sleep
    * in this function and the following will automatically use GFP_KERNEL.
    */
    taskc = bpf_task_storage_get(&task_ctx, p, 0,
                    BPF_LOCAL_STORAGE_GET_F_CREATE);
    if (!taskc) {
        init_error("init_task: task_ctx allocation failed for pid %d", p->pid);
        return -ENOMEM;
    }

    taskc->cnt_at           = CNT_NONE;
    taskc->sel_cpu          = nr_cpus;
    taskc->last_cpu         = nr_cpus;
    taskc->slept_exec_ns    = p->se.sum_exec_runtime;
    taskc->enq_cgid         = 0;
    taskc->sens_cpu           = nr_cpus;
    taskc->cgmove_hold      = 0;
    taskc->starve_touch     = 0;
    taskc->local_waiting    = 0;
    taskc->starve_cpu       = nr_cpus;
    taskc->local_waiting_cpu = nr_cpus;
#if LOCK_HINTING
    taskc->pi_boosted_cpu   = nr_cpus;
    taskc->pi_waiter_cnt    = 0;
    taskc->current_cgid     = args->cgroup->kn->id;
#endif
#if WEIGHTED_FALLBACK_DSQ
    taskc->fallback_slice_ns = 0;
    taskc->fallback_weighted = 0;
#endif
#if SENS_VTIME
    taskc->sens_hweight       = 0;
    taskc->sens_vtime_cpu     = nr_cpus;
#endif

    /*
     * When we load, a task that has ended or is about to may still be in a removed cgroup. When we
     * unload, there is no cgroup_init() for new cgroups any more, but still an init_task() for new tasks.
     */
    taskc->orphan = !bpf_cgrp_storage_get(&cgrp_ctx, cgrp, 0, 0) && (args->fork || cgroup_removed(cgrp));
    if (taskc->orphan) {
        __sync_fetch_and_add(&nr_orphans, 1);
        /* the verifier does not trust args->cgroup */
        anc = living_ancestor(p->cgroups->dfl_cgrp);
        if (anc)
            cgrp = anc;
    }
    if (!(cgc = find_cgrp_ctx(cgrp))) {
        if (anc)
            bpf_cgroup_release(anc);
        return -ENOENT;
    }

    taskc->cgrp_sens_class = task_base_sens_class(p, cgc->sens_class);
    taskc->sens_class = taskc->cgrp_sens_class;

    #if DEBUG
        char cg_name_buf[32] = {};
        bpf_probe_read_kernel(&cg_name_buf, sizeof(cg_name_buf), args->cgroup->kn->name);
        log("\tinit_task: pid %d comm %s cgid=%llu cgroup=%s sens_class=%u",
            cgc->sens_class, p->pid, p->comm, args->cgroup->kn->id, cg_name_buf,
            (u32)cgc->sens_class);
    #endif /* DEBUG */

    if (cgc->sens_class && !taskc->orphan)
    {
        taskc->sens_cpu = assign_sens_cpu(p, cgrp, taskc, true);
        log("\tinit_task: time-sensitive task %d allocated to CPU %u", 1, p->pid, taskc->sens_cpu);
    }

    p->scx.dsq_vtime = cgc->tvtime_now;

    if (anc)
        bpf_cgroup_release(anc);
    return 0;
}

int BPF_STRUCT_OPS_SLEEPABLE(cgroup_init, struct cgroup *cgrp,
                struct scx_cgroup_init_args *args)
{
    struct cgrp_ctx *cgc;
    struct cgv_node *cgv_node;
    u64 cgid = cgrp->kn->id;
    int ret;

    /*
    * Technically incorrect as cgroup ID is full 64bit while dsq ID is
    * 63bit. Should not be a problem in practice and easy to spot in the
    * unlikely case that it breaks.
    */
    ret = scx_bpf_create_dsq(cgid, -1);
    if (ret) {
        init_error("cgroup_init: scx_bpf_create_dsq() failed (%d) for cgroup %llu", ret, cgid);
        return ret;
    }

    cgc = bpf_cgrp_storage_get(&cgrp_ctx, cgrp, 0,
                BPF_LOCAL_STORAGE_GET_F_CREATE);
    /* removed but still online for sched_ext: no storage, at most orphans, cgroup_exit() follows */
    if (!cgc && cgroup_removed(cgrp))
        return 0;
    if (!cgc) {
        init_error("cgroup_init: cgrp_ctx allocation failed for cgroup %llu", cgid);
        ret = -ENOMEM;
        goto err_destroy_dsq;
    }

    cgc->weight = args->weight;
    cgc->hweight = HWEIGHT_ONE;
    cgc->sens = cgroup_named(cgrp);
    cgc->sens_class = cgc->sens == NAMED_YES;

    cgv_node = bpf_obj_new(struct cgv_node);
    if (!cgv_node) {
        init_error("cgroup_init: cgv_node allocation failed for cgroup %llu", cgid);
        ret = -ENOMEM;
        goto err_destroy_dsq;
    }

    cgv_node->cgid = cgid;
    cgv_node->cvtime = cvtime_now;
    cgv_node->gen = cgc->node_gen;

    log("\tcgroup_init: setting the stash to NON-NULL for cgroup %llu (weight=%llu)!!!", cgc->sens_class, cgid, args->weight);

    /* the storage and its node survive when the cpu controller is switched off */
    cgv_node = bpf_kptr_xchg(&cgc->node, cgv_node);
    if (cgv_node)
        bpf_obj_drop(cgv_node);

    return 0;

err_destroy_dsq:
    scx_bpf_destroy_dsq(cgid);
    return ret;
}

void BPF_STRUCT_OPS(cgroup_exit, struct cgroup *cgrp)
{
    struct cgrp_ctx *cgc = bpf_cgrp_storage_get(&cgrp_ctx, cgrp, 0, 0);
    u64 cgid = cgrp->kn->id;

    /*
    * For now, there's no way find and remove the cgv_node if it's on the
    * cgv_tree. Let's drain them in the dispatch path as they get popped
    * off the front of the tree. A stashed node is freed with cgrp_ctx.
    * The cgroup lives on if only its cpu controller is switched off.
    */
    if (cgc)
        __sync_fetch_and_add(&cgc->node_gen, 1);
    scx_bpf_destroy_dsq(cgid);
}

void BPF_STRUCT_OPS(cgroup_move, struct task_struct *p,
            struct cgroup *from, struct cgroup *to)
{
    struct cgrp_ctx *from_cgc, *to_cgc;
    s64 delta;
    bool was_sens;

    /*
     * cgroup_move has no sched_ext kfunc permissions. In particular, don't
     * call find_cgrp_ctx(), scx_bpf_task_cgroup(), or scx_bpf_error() here.
     */
    from_cgc = bpf_cgrp_storage_get(&cgrp_ctx, from, 0, 0);
    to_cgc = bpf_cgrp_storage_get(&cgrp_ctx, to, 0, 0);
    if (!from_cgc || !to_cgc)
        return;

    was_sens = task_base_sens_class(p, from_cgc->sens_class);

    struct task_ctx *taskc = bpf_task_storage_get(&task_ctx, p, 0, 0);

#if SENS_VTIME
    /* the vtime of a time-sensitive task is on a CPU's clock, not on its cgroup's: keep it */
    if (!from_cgc->sens_class || !to_cgc->sens_class)
#endif
    {
        delta = (s64)(p->scx.dsq_vtime - from_cgc->tvtime_now);
        p->scx.dsq_vtime = to_cgc->tvtime_now + delta;
#if SENS_VTIME
        if (taskc)
            taskc->sens_vtime_cpu = nr_cpus;
#endif
    }

    if ( !taskc ) return;
#if LOCAL_PARTITIONS
    leave_fallback(taskc, from_cgc);
#endif

    taskc->cgrp_sens_class = task_base_sens_class(p, to_cgc->sens_class);
    if (cgmove_self_demotion(p, taskc)) {
        /* self-demotion: keep the effective class until the write returns */
        taskc->cgmove_hold = CGMOVE_HELD;
        taskc->cgmove_hold_at = bpf_ktime_get_ns();
        stat_inc(STAT_SELF_DEMOTE_HOLD);
    } else {
        taskc->cgmove_hold = 0;
        if (!pi_waiters(taskc))
            taskc->sens_class = taskc->cgrp_sens_class;
    }
#if LOCK_HINTING
    taskc->current_cgid = to->kn->id;
#endif

    if (to_cgc->sens_class)
    {
        taskc->sens_cpu = assign_sens_cpu(p, to, taskc, true);
        log("\tcgroup_move: time-sensitive task %d allocated to CPU %u", 2, p->pid, taskc->sens_cpu);
    }
    else if (from_cgc->sens_class || taskc->sens_cpu < nr_cpus)
    {
        release_sens_cpu_assignment(p, taskc);
    }

    /* the new class is counted by the next enqueue or running() */
    u32 cur_cpu = cnt_release(taskc, p->pid, from->kn->id);
    if ( cur_cpu < nr_cpus )
        log("\tcgroup_move: moving task %d on CPU %d from cgroup %llu to cgroup %llu!!!", was_sens, p->pid, cur_cpu, from->kn->id, to->kn->id);
}

s32 BPF_STRUCT_OPS_SLEEPABLE(init)
{
    int ret;
#if LOCAL_PARTITIONS
    int i;
    for (i = 0; i < FALLBACK_PARTS; i++) {
        ret = scx_bpf_create_dsq(fallback_id(i), -1);
        if (ret) {
            scx_bpf_error("init: scx_bpf_create_dsq(%llu) failed (%d)", fallback_id(i), ret);
            return ret;
        }
    }
#endif
    struct guard_timer_val *gt;
    u32 key = 0;

    ret = scx_bpf_create_dsq(FALLBACK_DSQ, -1);
    if (ret) {
        scx_bpf_error("init: scx_bpf_create_dsq(FALLBACK_DSQ) failed (%d)", ret);
        return ret;
    }
#if SENS_VTIME
    u32 c;
    bpf_for(c, 0, nr_cpus) {
        ret = scx_bpf_create_dsq(sens_dsq(c), -1);
        if (ret) {
            scx_bpf_error("init: scx_bpf_create_dsq(sens_dsq(%u)) failed (%d)", c, ret);
            return ret;
        }
    }
#endif

    /* starvation guard; the timer may move tasks, as it runs unlocked */
    if (!starve_guard_ms)
        return 0;

    hz_jiffies0 = bpf_jiffies64();
    hz_ms0 = bpf_ktime_get_ns() / (1000 * 1000);

    gt = bpf_map_lookup_elem(&guard_timer, &key);
    if (!gt) {
        scx_bpf_error("init: guard_timer lookup failed");
        return -ESRCH;
    }
    ret = bpf_timer_init(&gt->t, &guard_timer, CLOCK_MONOTONIC);
    if (ret) {
        scx_bpf_error("init: bpf_timer_init() failed (%d)", ret);
        return ret;
    }
    ret = bpf_timer_set_callback(&gt->t, starve_guard_timerfn);
    if (ret) {
        scx_bpf_error("init: bpf_timer_set_callback() failed (%d)", ret);
        return ret;
    }
    ret = bpf_timer_start(&gt->t, GUARD_TICK_NS, 0);
    if (ret)
        scx_bpf_error("init: bpf_timer_start() failed (%d)", ret);
    return ret;
}

/* the kernel removes the scheduler if a task is placed 256 times before it runs */
#define REENQ_MIN_NS	(500ULL * 1000 * 1000)

/*
 * A higher sched class took @cpu: place the tasks queued there again, but not
 * each time. An interrupt thread can run thousands of times per second.
 */
void BPF_STRUCT_OPS(cpu_release, s32 cpu, struct scx_cpu_release_args *args)
{
    struct cpu_ctx *cpuc;

    /* a stopper task (migration/N) is gone in microseconds */
    if (args->reason == SCX_CPU_PREEMPT_STOP)
        return;
    cpuc = find_cpu_ctx(cpu);
    if (cpuc) {
        u64 now = scx_bpf_now();

        WRITE_ONCE(cpuc->released, 1);
        if (time_before(now, cpuc->reenq_at + REENQ_MIN_NS))
            return;
        cpuc->reenq_at = now;
    }
    scx_bpf_reenqueue_local();
    /* the local DSQ is empty now, its tasks count again where they are placed */
    if (cpuc)
        __sync_lock_test_and_set(&cpuc->bg_cnt_pending, 0);
#if SENS_VTIME
    if (bpf_ksym_exists(scx_bpf_dsq_reenq___ufs))
        scx_bpf_dsq_reenq___ufs(sens_dsq(cpu), 0);
#endif
}

void BPF_STRUCT_OPS(cpu_acquire, s32 cpu, struct scx_cpu_acquire_args *args)
{
    struct cpu_ctx *cpuc = find_cpu_ctx(cpu);

    if (cpuc)
        WRITE_ONCE(cpuc->released, 0);
}

void BPF_STRUCT_OPS(ufs_exit, struct scx_exit_info *ei)
{
    UEI_RECORD(uei, ei);
}

void BPF_STRUCT_OPS(exit_task, struct task_struct *p, struct scx_exit_task_args *args)
{
    u64 cgid = 0;
    u8 sens_class = 0;

    struct task_ctx *taskc = bpf_task_storage_get(&task_ctx, p, 0, 0);

#if LOCK_HINTING
    pi_cleanup_exiting_task((u32)p->pid, taskc);
#endif

    if ( !taskc ) 
    {
        scx_bpf_error("exit_task: !taskc for pid %d", p->pid);
        return;
    }
#if LOCAL_PARTITIONS
    if (taskc->in_fallback) {
        struct cgroup *cgrp = task_cgroup(p);
        struct cgrp_ctx *cgc = find_cgrp_ctx(cgrp);
        if (cgc)
            leave_fallback(taskc, cgc);
        bpf_cgroup_release(cgrp);
    }
#endif

    if (taskc->orphan)
        __sync_fetch_and_sub(&nr_orphans, 1);

    if (taskc->sens_cpu < nr_cpus)
        release_sens_cpu_assignment(p, taskc);

    guard_forget(taskc);	/* starvation guard */

#if LOCK_HINTING
    sens_class = taskc->sens_class;
    cgid = taskc->current_cgid;
#endif

    /* the count first, then the reservation: see pi_set_task_sens() */
    u32 cur_cpu = cnt_release(taskc, p->pid, 0);
#if LOCK_HINTING
    pi_boost_dec(taskc, p->pid);
#endif
    if ( cur_cpu >= nr_cpus )
        return;

    log("\ttask_exit: task with pid %d (cgid %llu) exiting!!!", sens_class, p->pid, cgid);
    #if !PIN_TASKS
        sens_clear_claim( cur_cpu, p->pid );
    #endif
}

SCX_OPS_DEFINE(weightedcg_ops,
        .select_cpu		    = (void *)select_cpu,
        .enqueue			= (void *)enqueue,
        .dispatch		    = (void *)dispatch,
        .runnable		    = (void *)runnable,
        .running			= (void *)running,
        .stopping		    = (void *)stopping,
        .quiescent		    = (void *)quiescent,
        .dequeue		    = (void *)dequeue,
        .init_task		    = (void *)init_task,
        .exit_task          = (void *)exit_task,
        .cpu_acquire        = (void *)cpu_acquire,
        .cpu_release        = (void *)cpu_release,
        .cgroup_set_weight	= (void *)cgroup_set_weight,
        .cgroup_init		= (void *)cgroup_init,
        .cgroup_exit		= (void *)cgroup_exit,
        .cgroup_move		= (void *)cgroup_move,
        .init			    = (void *)init,
        .exit			    = (void *)ufs_exit,
        .flags			    = SCX_OPS_ENQ_LAST,
        .timeout_ms		    = 0,
        .name			    = "weightedcg");
