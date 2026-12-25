"""How well does the comparison of answers work? Imitated exams, with and without copying.

    python -m loadtest.similarity --students 20000 --paper all

Nothing here touches a database. The imitated students are made to be difficult on purpose:
they differ in ability and in what they are good at, schools teach some topics better and
some things wrongly, misconceptions are common, some guess, some say "true" more often, some
leave blanks and some do not finish.
"""
from __future__ import annotations

import argparse
import os
import time

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

import numpy as np

from app.services.similarity import Item, compare

PAPERS = {
    # true/false questions of four, choices of one in four, numbers, difficulty (-1 is easy)
    "true/false": (50, 0, 0, 0.0),
    "easy": (50, 0, 0, -2.0),
    "hard": (50, 0, 0, 1.5),
    "mixed": (25, 25, 5, 0.0),
    "choices": (0, 60, 0, 0.0),
}


def make_exam(students: int, paper: str = "true/false", seed: int = 1, plain: bool = False):
    """(codes, items, question of each item, school of each student). `plain` leaves out all
    that makes students alike."""
    rng = np.random.default_rng(seed)
    blocks, choices, numbers, level = PAPERS[paper]
    items, question = [], []
    for q in range(blocks):
        items += [Item(2, int(rng.integers(2))) for _ in range(4)]
        question += [q] * 4
    for q in range(choices):
        items.append(Item(4, int(rng.integers(4))))
        question.append(blocks + q)
    for q in range(numbers):
        items.append(Item(4, 0))
        question.append(blocks + choices + q)
    question = np.array(question)
    total = len(items)
    topic = question * 8 // (question.max() + 1)

    # Schools from 1 to about 200 students; a fifth of the students have none in the list.
    size = rng.lognormal(3, 0.9, max(2, students // 30))
    school = rng.choice(len(size), students, p=size / size.sum())
    like = 0.0 if plain else 1.0
    skill = rng.normal(0, 1, students) + like * 0.5 * rng.normal(0, 1, len(size))[school]
    by_topic = like * (0.6 * rng.normal(0, 1, (students, 8))
                       + 0.3 * rng.normal(0, 1, (len(size), 8))[school])
    in_block = like * 0.4 * rng.normal(0, 1, (students, question.max() + 1))
    hard = rng.normal(level, 1.2, total)
    sharp = rng.lognormal(0, 0.3, total)
    strength = sharp * (skill[:, None] + by_topic[:, topic] + in_block[:, question] - hard)
    knows = 1 / (1 + np.exp(-strength))
    del strength, in_block

    codes = np.empty((students, total), np.int8)
    yes = like * rng.normal(0, 0.12, students)
    for i, item in enumerate(items):
        lucky = np.clip(0.5 + yes * (1 if item.right else -1), 0.1, 0.9) if item.options == 2 else 0.2
        right = rng.random(students) < knows[:, i] + (1 - knows[:, i]) * lucky
        wrong = [o for o in range(item.options) if o != item.right]
        pull = rng.dirichlet(np.ones(len(wrong)) * 2) if len(wrong) > 1 else [1.0]
        codes[:, i] = np.where(right, item.right, rng.choice(wrong, students, p=pull))
    del knows
    if not plain:
        # Misconceptions: each held by some students, and wrong in the same way on a few items.
        def believe(who, on, how_sure=0.85):
            for i in on:
                wrong = (items[i].right + 1) % items[i].options
                sure = who & (rng.random(students) < how_sure)
                codes[sure, i] = wrong
        for _ in range(15):
            believe(rng.random(students) < rng.uniform(0.05, 0.4),
                    rng.choice(total, int(rng.integers(3, 9)), replace=False))
        for s in range(len(size)):  # what one teacher taught wrongly
            believe(school == s, rng.choice(total, 3, replace=False), 0.6)
        blank = rng.beta(0.6, 10, students)
        codes[rng.random(codes.shape) < blank[:, None]] = -1
        for a in np.flatnonzero(rng.random(students) < 0.15):  # did not finish
            codes[a, question > rng.uniform(0.3, 1) * question.max()] = -1
    listed = np.where(rng.random(students) < 0.2, -1, school)
    return codes, items, question, listed


def plant(codes, question, school, length: int, pairs: int, near: bool, seed: int = 2, slips=0.03,
          single: bool = False):
    """`pairs` students take the answers to `length` questions from another, or with `single`
    to so many single statements. A few go wrong on the way (`slips`). Returns the pairs."""
    rng = np.random.default_rng(seed)
    free = rng.permutation(len(codes)).tolist()
    used, planted = set(), []
    for a in free:
        if len(planted) == pairs:
            break
        if a in used:
            continue
        if near:
            others = [b for b in np.flatnonzero(school == school[a]) if b != a and b not in used] \
                if school[a] >= 0 else []
        else:
            others = [b for b in rng.integers(0, len(codes), 20)
                      if b != a and b not in used and (school[b] != school[a] or school[a] < 0)]
        if not others:
            continue
        b = int(rng.choice(others))
        unit = np.arange(len(question)) if single else question
        taken = np.isin(unit, rng.choice(unit.max() + 1, length, replace=False))
        taken &= rng.random(len(question)) >= slips
        codes[a, taken] = codes[b, taken]
        used |= {a, b}
        planted.append((min(a, b), max(a, b)))
    return set(planted)


def run(codes, items, school):
    return compare(codes, items, np.arange(len(codes)), [school])


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--students", type=int, default=20_000)
    parser.add_argument("--paper", default="all")
    parser.add_argument("--seeds", type=int, default=1, help="exams without copying of each kind")
    parser.add_argument("--lengths", default="10,15,20,25,30,40,50")
    parser.add_argument("--single", action="store_true", help="lengths are statements, not questions")
    parser.add_argument("--plain", action="store_true", help="students have nothing in common")
    parser.add_argument("--group", default="", help="sizes of groups that share one whole paper")
    parser.add_argument("--pairs", type=int, default=100)
    options = parser.parse_args()
    papers = list(PAPERS) if options.paper == "all" else [options.paper]
    for paper in papers:
        for seed in range(options.seeds):
            codes, items, question, school = make_exam(options.students, paper, seed + 1, options.plain)
            began = time.perf_counter()
            r = run(codes, items, school)
            print(f"{paper}: nobody copied (seed {seed + 1}): {r.found} pairs of {r.compared:,} "
                  f"({sum(p.near for p in r.pairs)} in one school); limit {r.limit:.2f}, "
                  f"in a school {r.near_limit:.2f}, spread {r.spread:.3f}, {r.patterns} patterns, "
                  f"{time.perf_counter() - began:.0f} s", flush=True)
        for near in (False, True):
            for length in map(int, filter(None, options.lengths.split(","))):
                codes, items, question, school = make_exam(options.students, paper, 1, options.plain)
                if length > (len(items) if options.single else question.max() + 1):
                    continue
                planted = plant(codes, question, school, length, options.pairs, near, single=options.single)
                r = run(codes, items, school)
                hit = {(p.a, p.b) for p in r.pairs}
                print(f"{paper}: {length} of {len(items) if options.single else question.max() + 1} "
                      f"{'statements' if options.single else 'questions'} copied, "
                      f"{'one school' if near else 'anywhere'}: "
                      f"{len(hit & planted)} of {len(planted)} found, "
                      f"{len(hit - planted)} others", flush=True)
        for size in map(int, filter(None, options.group.split(","))):
            codes, items, question, school = make_exam(options.students, paper, 1, options.plain)
            rng = np.random.default_rng(3)
            group = rng.permutation(len(codes))[:size]
            for row in group[1:]:
                kept = rng.random(codes.shape[1]) >= 0.03
                codes[row, kept] = codes[group[0], kept]
            r = run(codes, items, school)
            inside = np.isin([row for p in r.pairs for row in (p.a, p.b)], group).reshape(-1, 2).all(1)
            named = {row for p, i in zip(r.pairs, inside) if i for row in (p.a, p.b)}
            print(f"{paper}: a group of {size} with one paper: {len(named)} of them found, "
                  f"{int((~inside).sum())} other pairs", flush=True)


if __name__ == "__main__":
    main()
