"""Put the model's replies together into questions, and check them.

A question is a dict (stored in ImportQuestion.data):

    part, number, label     as printed; label is what people see ("12", "C 1")
    first_page, last_page   in the file it came from
    section, points
    stem                    blocks: {"kind": "text", "text"} |
                            {"kind": "table", "rows"} |
                            {"kind": "figure", "page", "box"}
    items                   label, type, text, options [{label, text}], explanation,
                            answer   as text: "C", "A, C", "true", "42 mm" or ""
                            source   where the answer is from, see below
                            reason   why the model suggests it
                            key_answer  what the key says, if the file disagrees
    explanation

Texts use the archive's inline tags, with line breaks as "\\n".

Answer sources: "file" (given with the question), "key" (a separate answer key),
"suggested" (worked out by the model: not official until a reviewer confirms it)
and "person" (typed or confirmed by someone).
"""
from __future__ import annotations

import html
import re

TAGS = re.compile(r"(</?(?:i|b|u|sub|sup)>)")
MARKS = re.compile(r"\[\[|\]\]")
TRUE = {"true", "t", "yes", "+", "верно", "да", "в", "туура", "ооба", "т"}
FALSE = {"false", "f", "no", "-", "неверно", "нет", "н", "туура эмес", "жок", "ката"}
MENTIONS_FIGURE = re.compile(
    r"\b(figure|fig\.|diagram|graph|picture|shown (?:below|above)|рисун|схем|график|диаграмм|сүрөт)", re.I)


# --------------------------------------------------------------------------- #
# Text
# --------------------------------------------------------------------------- #
def tidy(text: str | None) -> str:
    """Text from the model or a form, without highlighter marks or stray spaces."""
    text = MARKS.sub("", (text or "").replace("\r\n", "\n").replace("<br>", "\n"))
    return re.sub(r"[ \t]+", " ", text).strip()


def to_rich(text: str) -> str:
    """The archive's form: the allowed tags kept, everything else escaped."""
    parts = TAGS.split(text)
    # Drop tags that do not pair up; they would swallow the text after them.
    for tag in ("i", "b", "u", "sub", "sup"):
        if parts.count(f"<{tag}>") != parts.count(f"</{tag}>"):
            parts = [p for p in parts if p not in (f"<{tag}>", f"</{tag}>")]
    return "".join(
        p if TAGS.fullmatch(p) else html.escape(html.unescape(p), quote=False) for p in parts
    ).replace("\n", "<br>")


def to_plain(text: str) -> str:
    return html.unescape(TAGS.sub("", text))


def option_label(raw: str) -> str:
    label = re.sub(r"[\s().:\]\[]+", "", raw or "")
    return label.upper()[:10]


# --------------------------------------------------------------------------- #
# Answers
# --------------------------------------------------------------------------- #
def answer_value(item: dict, raw: str | None = None) -> dict | None:
    """The answer in the archive's form, or None if there is none that fits."""
    text = tidy(to_plain(item["answer"] if raw is None else raw))
    if not text:
        return None
    kind = item["type"]
    if kind == "true_false":
        word = text.lower().rstrip(".")
        return {"bool": True} if word in TRUE else {"bool": False} if word in FALSE else None
    if kind in ("single_choice", "multiple_choice"):
        labels = {o["label"] for o in item["options"]}
        chosen = _chosen(text, item["options"], labels)
        if not chosen or not chosen <= labels:
            return None
        if kind == "single_choice":
            return {"option": next(iter(chosen))} if len(chosen) == 1 else None
        return {"options": sorted(chosen)}
    if kind == "numeric":
        match = re.match(r"([-+−]?\d[\d\s]*(?:[.,]\d+)?)\s*(.*)$", text, re.S)
        if match:
            number = float(re.sub(r"\s", "", match.group(1)).replace("−", "-").replace(",", "."))
            return {"number": number, **({"unit": match.group(2).strip()} if match.group(2).strip() else {})}
    return {"text": text}


def _chosen(text: str, options: list[dict], labels: set[str]) -> set[str]:
    for option in options:
        if tidy(to_plain(option["text"])).lower() == text.lower() and option["text"]:
            return {option["label"]}
    parts = {option_label(p) for p in re.split(r"[,;/&+]|\band\b|\bи\b|\s+", text) if option_label(p)}
    if parts <= labels:
        return parts
    whole = option_label(text)  # "ACD"
    if set(whole) <= labels:
        return set(whole)
    first = re.match(r"\(?(\w)[).:]\s", text)  # "C) CD8 T cells"
    return {first.group(1).upper()} if first else parts


# --------------------------------------------------------------------------- #
# Replies -> questions
# --------------------------------------------------------------------------- #
def question_from_reply(raw: dict) -> dict:
    stem = []
    for block in raw["stem"]:
        if block["kind"] == "text" and tidy(block["text"]):
            stem.append({"kind": "text", "text": tidy(block["text"])})
        elif block["kind"] == "table" and any(any(c.strip() for c in row) for row in block["rows"]):
            stem.append({"kind": "table", "rows": [[tidy(c) for c in row] for row in block["rows"]]})
        elif block["kind"] == "figure":
            box = block["box"]
            stem.append({"kind": "figure", "page": block["page"] or raw["page"],
                         "box": [box["left"], box["top"], box["right"], box["bottom"]]})
    items = []
    for item in raw["items"]:
        items.append({
            "label": tidy(item["label"]).strip("().")[:10], "type": item["type"], "text": tidy(item["text"]),
            "options": [{"label": option_label(o["label"]) or "ABCDEFGHIJKLMNOPQRSTUVWXYZ"[i % 26],
                         "text": tidy(o["text"])} for i, o in enumerate(item["options"])],
            "answer": tidy(item["answer"]), "source": "file" if tidy(item["answer"]) else "",
            "explanation": tidy(item["explanation"]), "reason": "",
        })
    return {
        "part": tidy(raw["part"]), "number": tidy(raw["number"]).strip("."), "label": "",
        "first_page": raw["page"], "last_page": max(raw["page"], raw["last_page"]),
        "section": raw["section"], "points": raw["points"] or None,
        "stem": stem, "items": items, "explanation": tidy(raw["explanation"]),
    }


def _part_key(part: str) -> str:
    return re.sub(r"^(part|часть|бөлүк)\b|[\s.:()]", "", part.lower())


def put_together(batches: list[tuple[int, int, int, dict]], key_entries: list[dict]) -> list[tuple[int, dict]]:
    """Questions in order, as (file id, question), with the key's answers filled in.

    `batches` are (file id, first page, last page, reply) in reading order.
    """
    found: list[tuple[int, dict]] = []
    for file_id, first, last, reply in batches:
        for raw in reply["questions"]:
            # The page after a batch is only there for context. What starts on it
            # belongs to the next batch.
            if raw["page"] <= last:
                raw = {**raw, "page": max(raw["page"], first)}
                found.append((file_id, question_from_reply(raw)))

    by_number = relabel([q for _, q in found])
    for entry in key_entries:
        same = by_number.get(tidy(entry["number"]).strip(".").lower(), [])
        if len(same) > 1:
            same = [q for q in same if _part_key(q["part"]) == _part_key(entry["part"])]
        if len(same) == 1:
            _use_key(same[0], entry)
    return found


def relabel(questions: list[dict]) -> dict[str, list[dict]]:
    """Set each question's label and note repeated numbers. Returns the questions
    by number."""
    by_number: dict[str, list[dict]] = {}
    for q in questions:
        by_number.setdefault(q["number"].lower(), []).append(q)
    for same in by_number.values():
        for q in same:
            parted = len({_part_key(o["part"]) for o in same}) > 1
            q["label"] = f"{q['part']} {q['number']}".strip()[:40] if parted else q["number"][:40]
            q["repeated"] = bool(q["number"]) and sum(
                _part_key(o["part"]) == _part_key(q["part"]) for o in same) > 1
    return by_number


def _use_key(question: dict, entry: dict) -> None:
    items, wanted = question["items"], option_label(entry["item"])
    if wanted:
        items = [i for i in items if option_label(i["label"]) == wanted]
    if len(items) != 1:
        return
    item, answer = items[0], tidy(entry["answer"])
    if answer:
        if item["answer"] and answer_value(item) != answer_value(item, answer):
            item["file_answer"] = item["answer"]
        item["answer"], item["source"] = answer, "key"
    if tidy(entry["explanation"]) and not item["explanation"]:
        item["explanation"] = tidy(entry["explanation"])


# --------------------------------------------------------------------------- #
# Checks
# --------------------------------------------------------------------------- #
def check(question: dict) -> list[dict]:
    """What a reviewer should look at. The texts are import.warning.<code>."""
    found = []
    if question.get("repeated"):
        found.append({"code": "repeated"})
    if not question["number"]:
        found.append({"code": "no_number"})
    text = " ".join(b["text"] for b in question["stem"] if b["kind"] == "text")
    if not text and not any(i["text"] for i in question["items"]):
        found.append({"code": "no_text"})
    if MENTIONS_FIGURE.search(text) and not any(b["kind"] != "text" for b in question["stem"]):
        found.append({"code": "no_figure"})
    if not question["items"]:
        found.append({"code": "no_items"})
    for item in question["items"]:
        name = item["label"]
        if item["type"] in ("single_choice", "multiple_choice"):
            labels = [o["label"] for o in item["options"]]
            if len(labels) < 2:
                found.append({"code": "few_options", "item": name})
            if len(set(labels)) != len(labels):
                found.append({"code": "same_labels", "item": name})
        if not item["answer"]:
            found.append({"code": "no_answer", "item": name})
        elif answer_value(item) is None:
            found.append({"code": "bad_answer", "item": name, "answer": item["answer"][:80]})
        elif item["source"] == "suggested":
            found.append({"code": "suggested", "item": name})
        if item.get("file_answer"):
            found.append({"code": "key_differs", "item": name, "answer": item["file_answer"][:80]})
    return found


def missing_numbers(questions: list[dict]) -> list[str]:
    """Gaps in the numbering, part by part: ["7", "B 12"]."""
    parts: dict[str, set[int]] = {}
    names: dict[str, str] = {}
    for q in questions:
        if q["number"].isdigit():
            key = _part_key(q["part"])
            parts.setdefault(key, set()).add(int(q["number"]))
            names[key] = q["part"]
    # Parts that continue one another (A 1-60, B 61-120) are one run of numbers.
    runs: list[tuple[str, set[int]]] = []
    for key, numbers in parts.items():
        if runs and not (runs[-1][1] & numbers) and min(numbers) > max(runs[-1][1]):
            runs[-1] = ("", runs[-1][1] | numbers)
        else:
            runs.append((names[key], set(numbers)))
    gaps = []
    for name, numbers in runs:
        start = 1 if min(numbers) < 10 else min(numbers)
        gaps += [f"{name if len(runs) > 1 else ''} {n}".strip()
                 for n in range(start, max(numbers)) if n not in numbers]
    return gaps[:50]
