"""Collects what happened and says it in plain words."""
from __future__ import annotations

import time
from collections import Counter, defaultdict

KINDS = ["sign in", "start", "exam page", "questions", "save answer", "sign of life",
         "sent away for a while", "submit", "other page"]
SAFE = "from an answer to it being safe"


class Log:
    """What one process of imitated students saw."""

    def __init__(self) -> None:
        self.requests: dict[str, list] = defaultdict(list)  # kind: (second, duration, problem)
        self.waits: dict[str, list] = defaultdict(list)
        self.late: list[float] = []  # how late this program itself woke up

    def request(self, kind: str, took: float, problem: str | None) -> None:
        self.requests[kind].append((int(time.time()), took, problem))

    def waited(self, what: str, took: float) -> None:
        self.waits[what].append(took)


def percentile(values: list[float], share: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * share))] if ordered else 0.0


def merge(parts: list[dict]) -> dict:
    requests, waits = defaultdict(list), defaultdict(list)
    outcomes, late, lost, unchecked = Counter(), [], 0, 0
    for part in parts:
        for kind, rows in part["requests"].items():
            requests[kind] += rows
        for what, rows in part["waits"].items():
            waits[what] += rows
        outcomes.update(part["outcomes"])
        late += part["late"]
        lost += part["lost"]
        unchecked += part["unchecked"]
    return {"requests": requests, "waits": waits, "outcomes": outcomes, "late": late, "lost": lost,
            "unchecked": unchecked}


def summarise(parts: list[dict], students: int, imitated: int, broken_is_fine: bool = False) -> dict:
    """`broken_is_fine`: copies of the site were stopped on purpose, so connections broke. Errors
    that the site itself answered with still count."""
    data = merge(parts)
    table = {}
    for kind in KINDS:
        rows = data["requests"].get(kind)
        if not rows:
            continue
        took = [r[1] for r in rows]
        seconds = Counter(r[0] for r in rows)
        span = max(seconds) - min(seconds) + 1
        table[kind] = {
            "count": len(rows), "per_second": round(len(rows) / span, 1), "peak": max(seconds.values()),
            "median": round(percentile(took, 0.5), 3), "p95": round(percentile(took, 0.95), 3),
            "p99": round(percentile(took, 0.99), 3), "problems": dict(Counter(r[2] for r in rows if r[2])),
        }
    waits = {
        what: {"median": round(percentile(v, 0.5), 2), "p95": round(percentile(v, 0.95), 2),
               "worst": round(max(v), 2)}
        for what, v in data["waits"].items()
    }
    submitted = data["outcomes"].get("submitted", 0)
    errors = sum(count for row in table.values() for why, count in row["problems"].items()
                 if why.isdigit() or not broken_is_fine)
    safe = waits.get(SAFE, {}).get("p95")
    return {
        "students": students, "imitated": imitated, "requests": table, "waits": waits,
        "outcomes": dict(data["outcomes"]), "lost_answers": data["lost"],
        "unchecked": data["unchecked"], "errors": errors, "copies_stopped": broken_is_fine,
        "tester_late_p95": round(percentile(data["late"], 0.95), 3),
        "passed": submitted == imitated and data["lost"] == 0 and data["unchecked"] == 0 and errors == 0
        and safe is not None and safe < 1,
    }


def as_text(result: dict, about: str) -> str:
    lines = [f"# Load of {result['students']:,} students", "", about, "",
             "**" + ("PASSED" if result["passed"] else "NOT PASSED") + "** (the target: everyone submits, no "
             "answer is lost, no request fails, and 95% of answers are safe within 1 second)"
             + (" Connections that broke when a copy was stopped are listed, but do not count."
                if result["copies_stopped"] else ""), "",
             "| Request | Number | A second | Busiest second | Median, s | 95% within, s | 99% within, s | Failed |",
             "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for kind, r in result["requests"].items():
        failed = ", ".join(f"{n} {why}" for why, n in sorted(r["problems"].items())) or "0"
        lines.append(f"| {kind} | {r['count']:,} | {r['per_second']:,} | {r['peak']:,} | {r['median']} | "
                     f"{r['p95']} | {r['p99']} | {failed} |")
    lines += ["", "| What students waited for | Median, s | 95% within, s | Longest, s |", "| --- | --- | --- | --- |"]
    lines += [f"| {what} | {w['median']} | {w['p95']} | {w['worst']} |" for what, w in result["waits"].items()]
    lines += ["", f"- Imitated students: {result['imitated']:,}. "
              + "; ".join(f"{k}: {v}" for k, v in sorted(result["outcomes"].items())) + ".",
              f"- Answers lost: {result['lost_answers']}."
              + (f" Students whose answers could not be checked: {result['unchecked']}." if result["unchecked"] else "")]
    if result["tester_late_p95"] > 0.1:
        lines.append(f"- **The tester itself was overloaded** (it ran {result['tester_late_p95']} s late). The "
                     "waiting times are too pessimistic: use more processes or another machine.")
    return "\n".join(lines) + "\n"
