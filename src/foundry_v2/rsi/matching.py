"""Select whole SFT families with matched assistant-token budgets across RSI arms."""

from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Iterator, Sequence
from functools import partial, reduce
from itertools import accumulate
from operator import mul

from foundry_v2.rsi.dataset import SFTGroup, loss_tokens, select_sft_groups
from foundry_v2.rsi.diagnose import NORMAL_TAGS, TWIN_PAIRS

MIX_TOLERANCE = 0.02
ARMS = ("targeted", "random")

def amount(groups: Iterable[SFTGroup]) -> int:
    return loss_tokens(row for group in groups for row in group)


def reachable_tokens(groups: list[SFTGroup]) -> list[int]:
    reachable = 1
    for group in groups:
        reachable |= reachable << loss_tokens(group)
    raw = reachable.to_bytes((reachable.bit_length() + 7) // 8, "little")
    return [8 * byte + bit for byte, value in enumerate(raw) if value for bit in range(8) if value & (1 << bit)]


def closest(values: list[int], target: float) -> int:
    i = bisect_left(values, target)
    return min(values[max(0, i - 1):i + 1], key=lambda n: (abs(n - target), n))


def mix_ok(parts: Sequence[int], mix: tuple[float, float, float]) -> bool:
    total = sum(parts)
    return bool(total and all(abs(tokens / total - ratio) <= MIX_TOLERANCE + 1e-12
                              for tokens, ratio in zip(parts, mix, strict=True)))


def mix_candidates(attainable: list[list[int]], ratios: tuple[float, ...]) -> Iterator[tuple[int, ...]]:
    total = int(min((values[-1] / (ratio - MIX_TOLERANCE) for values, ratio in zip(attainable, ratios, strict=True)
                     if ratio > MIX_TOLERANCE), default=0))
    while total > 0:
        tokens = tuple(closest(values, total * ratio) for values, ratio in zip(attainable, ratios, strict=True))
        yield tokens
        # Nearest choices change only at the midpoints between consecutive reachable sums.
        switches = []
        for values, ratio, weight in zip(attainable, ratios, tokens, strict=True):
            i = bisect_left(values, weight)
            if ratio and i:
                midpoint = (values[i - 1] + weight) / 2
                switches.append(bisect_right(range(1, total), midpoint, key=partial(mul, ratio)))
        total = max(switches, default=0)


def add_group_totals(previous: dict[int, int], group: SFTGroup) -> dict[int, int]:
    """Track reachable loss-token sums as a bitset for each sample count."""
    reachable = previous.copy()
    weight = loss_tokens(group)
    for count, tokens in previous.items():
        size = count + len(group)
        reachable[size] = reachable.get(size, 0) | (tokens << weight)
    return reachable


def select_at_count(groups: list[SFTGroup], tokens: int, count: int, rng_seed: int) -> list[SFTGroup]:
    ordered = select_sft_groups(groups, amount(groups), rng_seed)
    prefixes = list(accumulate(ordered, add_group_totals, initial={0: 1}))
    selected = []
    for group, previous in reversed(list(zip(ordered, prefixes[:-1], strict=True))):
        if not previous.get(count, 0) & (1 << tokens):
            selected.append(group)
            tokens -= loss_tokens(group)
            count -= len(group)
    return selected[::-1]


def choose_training_groups(
    fresh: dict[str, list[SFTGroup]], replay: list[SFTGroup], mix: tuple[float, float, float], rng_seed: int,
) -> tuple[dict[str, list[SFTGroup]], list[SFTGroup], list[SFTGroup]]:
    normal: list[SFTGroup] = []
    boundary: list[SFTGroup] = []
    for group in replay:
        tags = {row["mechanism_tag"] for row in group}
        if tags <= set(NORMAL_TAGS):
            normal.append(group)
        elif len(group) == 2 and tags == set(TWIN_PAIRS[1]):
            boundary.append(group)
    pools = [fresh[arm] for arm in ARMS] + [normal, boundary]
    attainable = [reachable_tokens(pool) for pool in pools]
    left, right = (reduce(add_group_totals, pool, {0: 1}) for pool in pools[:2])
    shared_counts = sorted(left.keys() & right.keys(), reverse=True)
    for tokens in mix_candidates(attainable, (mix[0], *mix)):
        a, b, n, edge = tokens
        if (not mix_ok((a, n, edge), mix) or not mix_ok((b, n, edge), mix)
                or abs(a - b) > MIX_TOLERANCE * max(a + n + edge, b + n + edge)):
            continue
        a_bit, b_bit = 1 << a, 1 << b
        count = next((size for size in shared_counts if left[size] & a_bit and right[size] & b_bit), None)
        if count is None:
            continue
        first, second, keep_normal, keep_boundary = [
            select_sft_groups(pool, target, rng_seed, tolerance=0)
            for pool, target in zip(pools, tokens, strict=True)]
        # Both arms share the replay rows and accumulation. Matching fresh counts aligns partial updates.
        if sum(map(len, first)) != sum(map(len, second)):
            first = select_at_count(pools[0], a, count, rng_seed)
            second = select_at_count(pools[1], b, count, rng_seed)
        return dict(zip(ARMS, (first, second), strict=True)), keep_normal, keep_boundary

    # A small pool can make the requested mix unattainable. Export the measured shortfall.
    fresh_limit = min(amount(pool) for pool in pools[:2])
    nominal = fresh_limit / mix[0] if mix[0] else min(
        amount(pool) / ratio for pool, ratio in zip(pools[2:], mix[1:], strict=True) if ratio)
    keep_normal = select_sft_groups(normal, round(nominal * mix[1]), rng_seed)
    keep_boundary = select_sft_groups(boundary, round(nominal * mix[2]), rng_seed)
    return ({arm: select_sft_groups(fresh[arm], fresh_limit, rng_seed) for arm in ARMS}, keep_normal, keep_boundary)
