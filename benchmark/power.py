"""Plan balanced throughput comparisons from identical-code calibration pairs.

Use plan(math.log(second / first) for first, second in chronological_pairs).
Use one scheduler, workload and protocol per call. For each percentage gain,
the estimate assumes independent future pairs with the observed distribution of
time effects and a constant multiplicative throughput gain. Temporal dependence,
changes in that distribution and very small samples can invalidate planning.
This estimates throughput sensitivity alone. Joint acceptance also needs p95
and the other workload checks. Freeze the budget before collecting new data.
"""

from functools import cache
import math


@cache
def _rank(n):
    """Lower order statistic used by benchmark.analysis.effect, or 0 if unbounded."""
    # Add fair-coin outcomes while the one-sided probability stays <= 1/40.
    rank, tail, mass = 0, 0, 1
    while 40 * (tail + mass) <= 1 << n:
        tail += mass
        rank += 1
        mass = mass * (n - rank + 1) // rank
    return rank


def _budget(ab, ba, cap):
    """First even budget giving >=80% probability of a positive lower bound."""
    if ab + ba <= 1:
        return None, None
    # In each AB + BA pair of pairs, the candidate can lose 0, 1 or 2 signs.
    zero = ab * ba
    one = ab * (1 - ba) + ba * (1 - ab)
    two = (1 - ab) * (1 - ba)
    losses = [1.0]
    for n in range(2, cap + 1, 2):
        prev = [0.0, 0.0, *losses, 0.0, 0.0]
        losses = [zero * prev[i] + one * prev[i-1] + two * prev[i-2]
                  for i in range(2, n+3)]
        # The kth ordered effect is positive iff fewer than k are <= zero.
        power = math.fsum(losses[:_rank(n)])
        if power >= 0.8:
            return n, min(1.0, power)
    return None, None


@cache
def _small_gap_lower(hits, n):
    """One-sided Clopper-Pearson lower limit, covering the three gains per cell."""
    if not hits:
        return 0.0
    log_n = math.lgamma(n + 1)
    weights = [log_n - math.lgamma(i + 1) - math.lgamma(n - i + 1)
               for i in range(hits, n + 1)]
    lo, hi = 0.0, 1.0
    for _ in range(50):
        x = (lo + hi) / 2
        a, b = math.log(x), math.log1p(-x)
        tail = math.fsum(math.exp(w + i*a + (n-i)*b) for i, w in enumerate(weights, hits))
        if tail < .05 / 3:
            lo = x
        else:
            hi = x
    return lo


def _sufficient_pairs(lower, cap):
    """Hoeffding bound on missing the lower sign endpoint in balanced future pairs."""
    # P(AB win) + P(BA win) = 1 + P(|gap| < shift), even for ties.
    q = (1 + lower) / 2
    for n in range(6, cap + 1, 2):
        margin = q - (n - _rank(n)) / n
        if margin > 0 and 2*n*margin**2 >= math.log(5):
            return n
    return None


def plan(log_gaps, *, max_pairs=1000):
    """Return sign-test plans keyed by 0.5, 1 and 2 percent throughput gains.

    Each gap is ln(second / first) in chronological order. With AB order the
    gap adds to the gain. With BA order the gap subtracts from it. p_ab and
    p_ba estimate strict win probabilities for those two orders.

    pairs counts comparisons (two trials each) at the first qualifying even
    budget. power is a probability at exactly that budget. Discrete thresholds
    can make power fall at the next even count. conservative_pairs uses a 95%
    Dvoretzky–Kiefer–Wolfowitz band for the calibration CDF, lowering both win
    probabilities simultaneously across all targets in this call. This can be
    very conservative. The supplementary sufficient_pairs estimate instead
    uses a simultaneous lower limit on small gaps and a win-count bound.
    None means no budget through max_pairs.
    """
    gaps = list(log_gaps)
    if not gaps or not all(map(math.isfinite, gaps)):
        raise ValueError("Provide finite chronological log gaps for at least one pair")
    if not isinstance(max_pairs, int) or max_pairs < 6:
        raise ValueError("Choose an integer max_pairs of at least six")
    size = len(gaps)
    radius = math.sqrt(math.log(40) / (2 * size))
    plans = {}
    for pct in (0.5, 1, 2):
        shift = math.log1p(pct / 100)
        ab = sum(x > -shift for x in gaps) / size
        ba = sum(x < shift for x in gaps) / size
        pairs, power = _budget(ab, ba, max_pairs)
        conservative, _ = _budget(max(0, ab - radius), max(0, ba - radius), max_pairs)
        hits = sum(abs(x) < shift for x in gaps)
        lower = _small_gap_lower(hits, size)
        plans[pct] = dict(p_ab=ab, p_ba=ba, pairs=pairs, power=power,
                          conservative_pairs=conservative,
                          small_gaps=hits, small_gap_lower=lower,
                          sufficient_pairs=_sufficient_pairs(lower, max_pairs))
    return plans
