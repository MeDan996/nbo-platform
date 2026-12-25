"""Which pairs of sittings agree more than two people who worked alone?

This file is arithmetic: numbers in, pairs out. `services/comparing.py` reads the answers of
an exam, calls it, and writes the flags. How well it does on imitated exams is measured by
`python -m loadtest.similarity` and written down in docs/loadtest/2026-12-26-similarity.md.

The idea, step by step:

1. **What was to be expected.** Each student gets one number for ability. For each answer a
   smooth curve over ability, fitted to the whole exam, says how likely somebody was to give it.
2. **What was surprising.** What is left of an answer after taking away the expectation. The
   right answer of a strong student to an easy question leaves almost nothing; a rare answer
   leaves much. Two people who surprise in the same way, question after question, score high.
3. **What many share.** Students who are good at one topic, hold one misconception or tend to
   say "true" surprise alike without knowing each other. Such patterns show up in the exam as
   a whole, and they are given little weight. A pattern that belongs to a few students only
   is left as it is, or a group that copies together would hide itself.
4. **A score for each pair**: 0 for chance, about 1 for the usual spread of chance. The spread is
   then checked on the pairs of this very exam, nearly all of which are independent.
5. **A limit that follows from the number of pairs.** With 200 million pairs, one in a
   million happens 200 times. The limit is set so that an exam without any copying has a
   small chance (`CHANCE`) of a single pair.

Pairs of one school or network are few, so a lower limit does for them. What their school has
in common by itself (one teacher) is measured and taken off first.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from statistics import NormalDist

import numpy as np

# The chance that an exam in which nobody copied gets any flag at all: for pairs from
# anywhere, and again for pairs from one school or network.
CHANCE = 0.03
LEAST_SITTINGS = 20  # fewer, and nobody can say which answers are usual
LEAST_COMMON = 20  # answers both have given
RARE = 0.1  # an answer rarer than this counts as this rare, so that no single one decides
CROWD = 3  # so many people with similar papers may have made their answers look usual
WIDEST = 1.5  # a wider spread than this is not chance but many people with the same answers
LARGEST_NEAR = 2000  # an address with more people is a mobile operator, not a place
MOST_SHIFT = 2.0  # how much agreement a school may have in common before it counts
MOST_KEPT = 100_000
BLOCK = 256


@dataclass
class Item:
    """One thing to answer: a statement, or a question with one answer."""

    options: int  # answers are numbered 0 to options - 1; `options` itself is "something else"
    right: int | None  # which of them is right; None if it is not known
    other: bool = False  # whether "something else" is possible

    @property
    def pair(self) -> bool:
        """Of two possible answers, one column says everything."""
        return self.options == 2 and not self.other


@dataclass
class Pair:
    a: int
    b: int
    score: float
    near: bool  # found with the limit for one school or network


@dataclass
class Result:
    pairs: list[Pair] = field(default_factory=list)
    found: int = 0  # can be more than are listed
    compared: int = 0  # pairs of sittings
    limit: float = 0.0
    near_limit: float = 0.0
    spread: float = 1.0
    patterns: int = 0  # shared by many, and given little weight
    comparison: Comparison | None = None
    involved: np.ndarray | None = None  # for each sitting, whether it is in any pair


def abilities(right: np.ndarray, answered: np.ndarray, typical: np.ndarray, rounds: int = 12) -> np.ndarray:
    """One number for each student, from the questions they answered and how hard those are."""
    share = (right[typical].sum(0) + 0.5) / (answered[typical].sum(0) + 1.0)
    hard = -np.log(share / (1 - share)).astype(np.float32)
    able = np.zeros(len(right), np.float32)
    for _ in range(rounds):
        p = 1 / (1 + np.exp(hard[None, :] - able[:, None]))
        left, spread = (right - p) * answered, p * (1 - p) * answered
        # The 1 keeps the ability of someone with everything right finite.
        able += np.clip((left.sum(1) - able) / (spread.sum(1) + 1), -1, 1)
        hard -= np.clip(left[typical].sum(0) / (spread[typical].sum(0) + 0.1), -1, 1)
        hard -= hard.mean()
    return able


def _powers(able: np.ndarray) -> np.ndarray:
    return np.stack([np.ones_like(able), able, able * able - 1])


def _chances(able: np.ndarray, curves: np.ndarray) -> np.ndarray:
    return 1 / (1 + np.exp(-(_powers(able).T @ curves)))


def _curves(shown: np.ndarray, answered: np.ndarray, able: np.ndarray, bent: bool, rounds: int = 8):
    """How likely an answer is at each ability: a smooth curve for each answer, fitted to all
    students. The share within a small group of equals would be simpler, but forty people with
    the same answers would make those answers look usual in their group."""
    powers = _powers(able)
    squares = (powers[:, None] * powers[None]).reshape(9, -1)
    share = (shown.sum(0) + 0.5) / (answered.sum(0) + 1.0)
    curves = np.zeros((3, shown.shape[1]))
    curves[0] = np.log(share / (1 - share))
    flat = curves.copy()
    pull = np.diag([0.1, 1.0, 4.0 if bent else 1e6])  # towards a flat line, for small exams
    for _ in range(rounds):
        p = _chances(able, curves.astype(np.float32))
        slope = powers @ ((shown - p) * answered) - pull @ (curves - flat)
        bend = (squares @ (p * (1 - p) * answered)).reshape(3, 3, -1) + pull[:, :, None]
        step = np.linalg.solve(bend.transpose(2, 0, 1), slope.T[:, :, None])[:, :, 0].T
        curves += np.clip(step, -1, 1)
    return curves.astype(np.float32)


class Comparison:
    """The answers of one exam, prepared so that a pair is a sum of products."""

    def __init__(self, codes: np.ndarray, items: list[Item],
                 typical: np.ndarray | None = None, discount: bool = True) -> None:
        """`codes` has a row for each sitting and a column for each item; -1 is no answer.
        What is usual is learnt from the `typical` rows only (all, if not given)."""
        if typical is None:
            typical = np.ones(len(codes), bool)
        self.codes, self.items = codes, items
        self.typical, self.discounted = np.flatnonzero(typical), discount
        answered = codes >= 0
        right = np.zeros(codes.shape, bool)
        known = np.zeros(len(items), bool)
        for i, item in enumerate(items):
            if item.right is not None:
                right[:, i], known[i] = codes[:, i] == item.right, True
        if known.any():
            self.able = abilities(right[:, known].astype(np.float32),
                                  answered[:, known].astype(np.float32), typical)
        else:
            self.able = np.zeros(len(codes), np.float32)
        self.able = np.clip(
            (self.able - self.able[typical].mean()) / (self.able[typical].std() + 1e-6), -3, 3)

        # A column for each answer.
        columns = [(i, c) for i, item in enumerate(items)
                   for c in range(1 if item.pair else item.options)]
        of = np.array([i for i, _ in columns])
        option = np.array([c for _, c in columns])
        two = np.array([items[i].pair for i in of])
        shown = (codes[:, of] == option).astype(np.float32)
        given = answered[:, of].astype(np.float32)
        self.columns, self.curves = of, _curves(
            shown[typical], given[typical], self.able[typical], bent=discount)
        p = _chances(self.able, self.curves)
        spread = np.where(two, p * (1 - p), p)
        rarest = np.where(two, RARE * (1 - RARE), RARE).astype(np.float32)
        spread = np.maximum(spread, rarest)
        surprise = (shown - p) / np.sqrt(spread) * given
        usual = p * (1 - p) / spread * given
        del shown, p, spread
        self.patterns = self._discount_patterns(surprise, given, typical) if discount else 0
        surprise *= given
        self.surprise = surprise.astype(np.float32)

        # An item with four answers can say as much as three with two.
        weight = np.array([max(1, item.options - (not item.other)) for item in items], np.float32)
        self.answered = answered.astype(np.float32)
        self.weighted = self.answered * weight

        def by_item(values: np.ndarray) -> np.ndarray:
            first = np.flatnonzero(np.diff(of, prepend=-1))
            return np.add.reduceat(values, first, axis=1) / np.sqrt(weight)

        self.energy = by_item(self.surprise ** 2)  # how much a student did surprise
        self.usual = by_item(usual)  # and how much was to be expected

    @staticmethod
    def _discount_patterns(surprise: np.ndarray, given: np.ndarray, typical: np.ndarray) -> int:
        """Reduce, in place, what a large part of the students have in common."""
        some, there = surprise[typical], given[typical]
        n, columns = some.shape
        together = np.maximum(there.T @ there, 1)
        values, vectors = np.linalg.eigh((some.T @ some / together).astype(np.float64))
        del some, there
        edge = (1 + (columns / n) ** 0.5) ** 2 * 1.02  # chance alone reaches this
        strong = values > edge
        if not strong.any():
            return 0
        vectors = vectors[:, strong].astype(np.float32)
        along = surprise @ vectors
        # The spread among ordinary students. A few with an extreme value, such as a group
        # with the same answers, do not change it; a topic or a misconception does.
        low, high = np.percentile(along[typical], [16, 84], axis=0)
        size = np.minimum(((high - low) / 2) ** 2, values[strong])
        keep = 1 / np.sqrt(np.maximum(size, 1))
        surprise += (along * (keep - 1).astype(np.float32)) @ vectors.T
        return int((keep < 0.99).sum())

    def scores(self, rows, others) -> np.ndarray:
        """The score of each of `rows` with each of `others`."""
        score = self.surprise[rows] @ self.surprise[others].T
        # The variance of that sum for two people who worked alone, or a little more: with
        # little room for surprise, as in two perfect papers, one odd answer must not decide.
        chance = self.weighted[rows] @ self.answered[others].T
        for mine, theirs in ((self.energy, self.usual), (self.usual, self.energy)):
            np.maximum(chance, mine[rows] @ theirs[others].T, out=chance)
        score /= np.sqrt(np.maximum(chance, 1))
        few = self.answered[rows] @ self.answered[others].T < LEAST_COMMON
        score[few] = 0
        return score

    def facts(self, a: int, b: int) -> dict:
        """What a person wants to know about one pair, in numbers of answers."""
        mine, theirs = self.codes[a], self.codes[b]
        both = (mine >= 0) & (theirs >= 0)
        options = np.array([item.options for item in self.items])
        right = np.array([-9 if item.right is None else item.right for item in self.items])
        same = both & (mine == theirs) & (mine < options)
        x, y = _chances(self.able[[a, b]], self.curves)
        two = np.array([self.items[i].pair for i in self.columns])
        alike = np.where(two, x * y + (1 - x) * (1 - y), x * y)
        expected = np.minimum(1, np.bincount(self.columns, alike, len(self.items)))
        gave = (self.codes == mine).sum(0) / np.maximum((self.codes >= 0).sum(0), 1)
        return {
            "common": int(both.sum()), "same": int(same.sum()),
            "expected": round(float(expected[both].sum())),
            "same_wrong": int((same & (right != mine) & (right != -9)).sum()),
            "rare": int((same & (gave < 0.2)).sum()),
            "agreeing": np.flatnonzero(same).tolist(),
            "differing": np.flatnonzero(both & ~same).tolist(),
        }


def limit_for(pairs: int, chance: float = CHANCE) -> float:
    return NormalDist().inv_cdf(1 - min(0.5, chance / max(1, pairs)))


def _spread(sample: np.ndarray, first_look: bool) -> tuple[float, float]:
    """The middle of the scores, and how much wider they are than chance would make them.

    With enough pairs the tail is looked at too. If it widens from one pair in a hundred to
    one in a thousand, it will widen further towards the one in many millions of the limit.
    Not at first: then a crowd of copies may still be in it.
    """
    def at(tail: float) -> float:
        return (float(np.quantile(sample, 1 - tail)) - middle) / NormalDist().inv_cdf(1 - tail)

    middle, spread = float(np.median(sample)), 1.0
    if len(sample) >= 100:
        spread = max(spread, at(0.16))
    if len(sample) >= 20_000:
        spread = max(spread, at(0.01))
    if len(sample) >= 200_000 and not first_look:
        spread = max(spread, at(0.001) + 2.5 * max(0.0, at(0.001) - at(0.01)))
    elif 2_000 <= len(sample) < 200_000:
        spread = max(spread, 1.06)  # too few pairs to see the tail, enough for it to matter
    return middle, min(spread, WIDEST)


def compare(codes: np.ndarray, items: list[Item], people: np.ndarray, places: list[np.ndarray],
            breathe=lambda seconds: None) -> Result:
    """Everything: learn what is usual, and find the pairs that are not.

    People with the same answers change what looks usual (three do in a class, fifty in a
    large exam) and would hide themselves. So there is a first look without step 3, and whoever
    stands out in it is left out when the usual is learnt again. They are still compared like
    everybody else.
    """
    typical = np.ones(len(codes), bool)
    result = find(Comparison(codes, items, typical, discount=False), people, places, breathe)
    for look in range(4):
        crowd = result.involved & typical
        if crowd.sum() >= CROWD and (typical & ~crowd).sum() > len(codes) / 2:
            typical &= ~crowd
        elif look:
            break
        result.comparison = None  # it is large
        result = find(Comparison(codes, items, typical), people, places, breathe)
    return result


def find(comparison: Comparison, people: np.ndarray, places: list[np.ndarray],
         breathe=lambda seconds: None) -> Result:
    """Compare every pair once.

    `people` says whose sitting each row is: two sittings of one person are not compared.
    `places` has some numbers for each row, such as the school and the network; equal numbers
    mean the same place, -1 none. `breathe` is called with the time each part took.
    """
    n = len(people)
    result = Result(patterns=comparison.patterns, comparison=comparison, involved=np.zeros(n, bool), compared=n * (n - 1) // 2)
    if n < 2:
        return result
    kept: list[tuple[np.ndarray, ...]] = []  # (a, b, score, near)

    def keep(a: np.ndarray, b: np.ndarray, scores: np.ndarray, near: bool) -> None:
        nonlocal kept
        result.found += len(a)
        result.involved[a] = result.involved[b] = True
        if len(a):
            kept.append((np.minimum(a, b), np.maximum(a, b), scores, np.full(len(a), near)))
        if sum(len(k[0]) for k in kept) > 2 * MOST_KEPT:
            joined = [np.concatenate(k) for k in zip(*kept)]
            best = np.argpartition(-joined[2], MOST_KEPT)[:MOST_KEPT]
            kept = [tuple(k[best] for k in joined)]

    # --- What chance looks like in this exam -------------------------------- #
    some = np.random.default_rng(0).permutation(comparison.typical)[:3000]
    small = len(some) < 1500  # then every pair is looked at, and not only half against half
    left, right = (some, some) if small else (some[: len(some) // 2], some[len(some) // 2:])
    parts = []
    for at in range(0, len(left), BLOCK):
        began = time.perf_counter()
        rows = left[at:at + BLOCK]
        block = comparison.scores(rows, right)
        parts.append(block[(rows[:, None] < right[None, :]) & (people[rows][:, None] != people[right][None, :])])
        breathe(time.perf_counter() - began)
    middle, result.spread = _spread(np.concatenate(parts), not comparison.discounted)
    del parts
    result.limit = middle + result.spread * limit_for(result.compared)

    # --- Within a school or network ----------------------------------------- #
    places = [np.where((size := np.bincount(place + 1))[place + 1] <= LARGEST_NEAR, place, -1)
              for place in places]
    found_near: list[tuple[np.ndarray, np.ndarray, np.ndarray]] = []
    for number, place in enumerate(places):
        order = np.argsort(place, kind="stable")
        for rows in np.split(order, np.flatnonzero(np.diff(place[order])) + 1):
            if place[rows[0]] < 0 or len(rows) < 2:
                continue
            began = time.perf_counter()
            block = comparison.scores(rows, rows)
            fresh = np.triu(people[rows][:, None] != people[rows][None, :], 1)
            for earlier in places[:number]:
                here = earlier[rows]
                fresh &= (here[:, None] != here[None, :]) | (here[:, None] < 0)
            x, y = np.nonzero(fresh)
            if len(x):
                found_near.append((rows[x].astype(np.int32), rows[y].astype(np.int32), block[x, y]))
            breathe(time.perf_counter() - began)
    if found_near:
        usual = max(0.0, float(np.median(np.concatenate([v for _, _, v in found_near]))))
        step = result.spread * limit_for(sum(len(v) for _, _, v in found_near))
        result.near_limit = usual + step
        for a, b, scores in found_near:
            # What this place has in common by itself, if there are pairs enough to tell. If
            # it is very much, that is no teacher but the thing we are looking for.
            shift = max(usual, float(np.median(scores))) if len(a) >= 45 else usual
            over = scores > min(min(shift, MOST_SHIFT) + step, max(result.limit, result.near_limit))
            keep(a[over], b[over], scores[over], True)
    del found_near

    # --- Everywhere else ---------------------------------------------------- #
    for at in range(0, n, BLOCK):
        began = time.perf_counter()
        block = comparison.scores(slice(at, at + BLOCK), slice(at, n))
        x, y = np.nonzero(block > result.limit)
        scores = block[x, y]
        x, y = x + at, y + at
        other = (x < y) & (people[x] != people[y])
        for place in places:
            other &= (place[x] != place[y]) | (place[x] < 0)
        keep(x[other], y[other], scores[other], False)
        breathe(time.perf_counter() - began)

    if kept:
        joined = [np.concatenate(k) for k in zip(*kept)]
        best = np.argsort(-joined[2], kind="stable")[:MOST_KEPT]
        result.pairs = [Pair(*row) for row in zip(*(k[best].tolist() for k in joined))]
    return result
