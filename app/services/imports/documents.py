"""Read files that have no fixed pages: Word documents and Canvas exports.

They are cut into blocks of text at the time of upload. Pictures are taken out,
numbered, and marked in the text as [picture 3]. `readers` treats a block like a
page.
"""
from __future__ import annotations

import html
import io
import json
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from collections import deque
from dataclasses import dataclass, field

import pymupdf

BLOCK_CHARS = 6000
MAX_UNPACKED = 300 * 1024 * 1024
MAX_PICTURE_SIDE = 1600

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


@dataclass
class Document:
    blocks: list[dict] = field(default_factory=list)  # {"text": ..., "clean": starts with a question}
    pictures: list[bytes] = field(default_factory=list)  # PNG; [picture 1] is the first
    outline: str = ""


def as_png(data: bytes) -> bytes:
    """A picture as a PNG on white, not larger than it needs to be."""
    pix = pymupdf.Pixmap(data)
    if pix.colorspace is None or pix.colorspace.n != 3:
        pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
    if pix.alpha:
        doc = pymupdf.open()
        page = doc.new_page(width=pix.width, height=pix.height)
        page.insert_image(page.rect, pixmap=pix)
        pix = page.get_pixmap(alpha=False)
    while max(pix.width, pix.height) > 2 * MAX_PICTURE_SIDE:
        pix.shrink(1)
    return pix.tobytes("png")


def _open_zip(data: bytes) -> zipfile.ZipFile:
    archive = zipfile.ZipFile(io.BytesIO(data))
    if sum(i.file_size for i in archive.infolist()) > MAX_UNPACKED:
        raise ValueError("the archive is too large when unpacked")
    return archive


def _xml(data: bytes) -> bytes:
    # These formats never declare entities; a file that does is up to something.
    if b"<!ENTITY" in data[:4096] or b"<!DOCTYPE" in data[:4096]:
        raise ValueError("unexpected document type declaration")
    return data


# --------------------------------------------------------------------------- #
# Word
# --------------------------------------------------------------------------- #
# A line that starts a question, if the numbers are typed rather than automatic.
_TYPED_NUMBER = re.compile(r"^\s*(?:<b>)?\s*(?:№\s*)?\d{1,4}\s*[.)]\s*\S")
_OPTION = re.compile(r"^\s*(?:<b>)?\(?[A-Ha-hА-Еа-е][.)]")


def read_word(data: bytes) -> Document:
    with _open_zip(data) as archive:
        return _Word(archive).read()


class _Word:
    def __init__(self, archive: zipfile.ZipFile) -> None:
        self.archive = archive
        self.names = set(archive.namelist())
        self.links = self._links()
        self.numbering = _Numbering(self._part("word/numbering.xml"), self._part("word/styles.xml"))
        self.out = Document()
        self.tables: set[int] = set()  # lines on which a table starts
        self.known: dict[str, int] = {}  # file inside the document -> picture number

    def _part(self, name: str) -> ET.Element | None:
        return ET.fromstring(_xml(self.archive.read(name))) if name in self.names else None

    def _links(self) -> dict[str, str]:
        rels = self._part("word/_rels/document.xml.rels")
        return {} if rels is None else {
            r.get("Id"): posixpath.normpath(posixpath.join("word", r.get("Target", ""))) for r in rels
            if r.get("TargetMode") != "External"
        }

    def read(self) -> Document:
        lines: list[tuple[str, bool, int | None]] = []  # text, starts a question, list
        with self.archive.open("word/document.xml") as stream:
            _xml(stream.read(4096))
        with self.archive.open("word/document.xml") as stream:
            depth = 0
            # The document can be large: take its paragraphs and tables one by one.
            for event, node in ET.iterparse(stream, events=("start", "end")):
                if event == "start":
                    depth += 1
                    continue
                depth -= 1
                if depth != 2:  # document > body > this
                    continue
                if node.tag == W + "tbl":
                    rows = self._table(node)
                    self.tables.add(len(lines))
                    lines += [(row, False, None) for row in rows]
                elif node.tag == W + "p":
                    lines.append(self._paragraph(node))
                elif node.tag == W + "sdt":
                    lines += [self._paragraph(p) for p in node.iter(W + "p")]
                node.clear()
        self._cut(lines)
        return self.out

    # -- one paragraph ------------------------------------------------------ #
    def _paragraph(self, node: ET.Element) -> tuple[str, bool, int | None]:
        number, list_id, starts = self.numbering.next(node)
        text, extras = self._text(node)
        text = text.strip()
        if number and (text or extras):
            text = f"[L{list_id}] {number} {text}" if starts else f"{number} {text}"
        if extras:
            text = f"{text}\n{extras}".strip()
        return text, starts and bool(text), list_id if starts else None

    def _text(self, node: ET.Element) -> tuple[str, str]:
        """The text with its formatting, and what is drawn beside it."""
        pieces: list[tuple[tuple, str]] = []
        pictures: list[str] = []
        boxes: list[str] = []

        def walk(element: ET.Element, style: tuple) -> None:
            for child in element:
                tag = child.tag.rsplit("}", 1)[-1]
                if tag in ("Fallback", "del", "pPr", "instrText"):
                    continue  # Fallback repeats what Choice says, for old programs
                if tag == "txbxContent":
                    label = " ".join(self._text(p)[0].strip() for p in child.iter(W + "p"))
                    if label.strip():
                        boxes.append(re.sub(r"<[^>]+>", "", label).strip())
                elif tag in ("blip", "imagedata"):
                    target = child.get(R + "embed") or child.get(R + "id") or child.get(R + "link")
                    pictures.append(self._picture(self.links.get(target or "")))
                elif tag == "chart":
                    pictures.append("[picture that cannot be read: a chart]")
                elif tag == "r":
                    walk(child, _style(child))
                elif tag == "t":
                    pieces.append((style, child.text or ""))
                elif tag in ("tab", "br", "cr"):
                    pieces.append(((), "\n" if tag != "tab" else "  "))
                elif tag == "noBreakHyphen":
                    pieces.append((style, "-"))
                else:
                    walk(child, style)

        walk(node, ())
        extras = list(dict.fromkeys(pictures))
        if boxes and pictures:
            extras.append(f"(written over the picture: {'; '.join(dict.fromkeys(boxes))})")
        elif boxes:
            extras.append(f"(text box: {'; '.join(dict.fromkeys(boxes))})")
        return _join(pieces), "\n".join(extras)

    def _picture(self, name: str | None) -> str:
        if name is None or name not in self.names:
            return "[picture that cannot be read]"
        if name not in self.known:
            try:
                self.out.pictures.append(as_png(self.archive.read(name)))
            except Exception:  # EMF, WMF and other drawings that need Word itself
                self.known[name] = 0
            else:
                self.known[name] = len(self.out.pictures)
        number = self.known[name]
        return f"[picture {number}]" if number else "[picture that cannot be read: a Windows drawing]"

    def _table(self, node: ET.Element) -> list[str]:
        rows = []
        for row in node.iter(W + "tr"):
            cells = []
            for cell in row.findall(W + "tc"):
                parts = [self._paragraph(p)[0] for p in cell.iter(W + "p")]
                cells.append(" ".join(p.replace("\n", " ") for p in parts if p))
            if any(cells):
                rows.append("| " + " | ".join(cells) + " |")
        return rows

    # -- blocks -------------------------------------------------------------- #
    def _cut(self, lines: list[tuple[str, bool, int | None]]) -> None:
        """Blocks that begin with a question where possible. Each says what came
        above it, so that a heading is not lost when its section is cut."""
        automatic = sum(starts for _, starts, _ in lines) >= 3
        recent: deque[str] = deque(maxlen=3)
        lists: dict[int, dict] = {}
        current: list[str] = []
        size, clean, above = 0, True, ""

        def close() -> None:
            nonlocal current, size
            if any(current):
                text = "\n".join(line for line in current if line)
                self.out.blocks.append({"text": (f"(above this: {above})\n" if above else "") + text, "clean": clean})
            current, size = [], 0

        for at, (text, starts, list_id) in enumerate(lines):
            begins = starts if automatic else bool(_TYPED_NUMBER.match(text))
            if (begins and size > BLOCK_CHARS * 0.7) or size > BLOCK_CHARS * 1.5:
                close()
                clean, above = begins, " / ".join(recent)
            current.append(text)
            size += len(text) + 1
            block = len(self.out.blocks) + 1
            if starts and list_id is not None:
                entry = lists.setdefault(list_id, {"first": block, "count": 0, "before": " / ".join(recent)})
                entry["last"], entry["count"] = block, entry["count"] + 1
            elif text and (at in self.tables if text.startswith("|") else len(text) < 90 and not _OPTION.match(text)):
                recent.append(re.sub(r"<[^>]+>|\[\[|\]\]", "", text).replace("\n", " ").strip()[:90])
        close()
        self.out.outline = "\n".join(
            f"L{n}: {e['count']} numbered paragraphs, blocks {e['first']}-{e['last']}; before it: {e['before']}"
            for n, e in lists.items() if e["count"] > 1
        )


def _style(run: ET.Element) -> tuple:
    """The formatting that carries meaning: tags, and "mark" for highlighted text."""
    props = run.find(W + "rPr")
    if props is None:
        return ()

    def on(name: str) -> bool:
        node = props.find(W + name)
        return node is not None and node.get(W + "val") not in ("0", "false", "none")

    style = [tag for name, tag in (("b", "b"), ("i", "i"), ("u", "u")) if on(name)]
    script = props.find(W + "vertAlign")
    if script is not None:
        style += {"subscript": ["sub"], "superscript": ["sup"]}.get(script.get(W + "val"), [])
    shade, colour = props.find(W + "shd"), props.find(W + "color")
    if on("highlight") or (shade is not None and _vivid(shade.get(W + "fill"))) or (
            colour is not None and _vivid(colour.get(W + "val"), text=True)):
        style.append("mark")
    return tuple(style)


def _vivid(value: str | None, text: bool = False) -> bool:
    """A colour used to point something out. For text that means red or green;
    dark blue and the like are how people decorate."""
    if not value or not re.fullmatch(r"[0-9A-Fa-f]{6}", value):
        return False
    r, g, b = (int(value[i:i + 2], 16) for i in (0, 2, 4))
    if text:
        return max(r, g) >= 0x80 and abs(r - g) > 100 and b < 0x60
    return max(r, g, b) - min(r, g, b) > 100


def _join(pieces: list[tuple[tuple, str]]) -> str:
    out, i = "", 0
    while i < len(pieces):
        style, text = pieces[i]
        while i + 1 < len(pieces) and pieces[i + 1][0] == style:
            i += 1
            text += pieces[i][1]
        i += 1
        if style and text.strip():
            left = text[:len(text) - len(text.lstrip())]
            right = text[len(text.rstrip()):]
            core = text.strip()
            for tag in style:
                core = f"[[{core}]]" if tag == "mark" else f"<{tag}>{core}</{tag}>"
            text = left + core + right
        out += text
    # Word splits text into runs at random; put equal neighbours together again.
    return re.sub(r"</(\w+)>(\s*)<\1>", r"\2", out).replace("]][[", "")


class _Numbering:
    """Automatic numbers, which Word stores as a rule and not as text."""

    def __init__(self, numbering: ET.Element | None, styles: ET.Element | None) -> None:
        self.levels: dict[str, dict[int, tuple[str, str, int]]] = {}
        self.of: dict[str, str] = {}
        self.restarts: dict[tuple[str, int], int] = {}
        self.counts: dict[tuple[str, int], int] = {}
        self.seen: set[str] = set()
        self.by_style: dict[str, tuple[str, int]] = {}
        for node in (numbering if numbering is not None else ()):
            if node.tag == W + "abstractNum":
                self.levels[node.get(W + "abstractNumId")] = {
                    int(level.get(W + "ilvl")): (_val(level, "numFmt", "decimal"), _val(level, "lvlText", ""),
                                                int(_val(level, "start", "1")))
                    for level in node.findall(W + "lvl")
                }
            elif node.tag == W + "num":
                number = node.get(W + "numId")
                self.of[number] = _val(node, "abstractNumId", "")
                for change in node.findall(W + "lvlOverride"):
                    start = change.find(W + "startOverride")
                    if start is not None:
                        self.restarts[number, int(change.get(W + "ilvl"))] = int(start.get(W + "val"))
        for node in (styles if styles is not None else ()):
            rule = node.find(f"{W}pPr/{W}numPr")
            if node.tag == W + "style" and rule is not None and rule.find(W + "numId") is not None:
                self.by_style[node.get(W + "styleId")] = (_val(rule, "numId", "0"), int(_val(rule, "ilvl", "0")))

    def next(self, paragraph: ET.Element) -> tuple[str, int, bool]:
        """(number as shown, list, whether it is a top-level Arabic number)."""
        props = paragraph.find(W + "pPr")
        if props is None:
            return "", 0, False
        rule = props.find(W + "numPr")
        if rule is not None and rule.find(W + "numId") is not None:
            number, level = _val(rule, "numId", "0"), int(_val(rule, "ilvl", "0"))
        else:
            number, level = self.by_style.get(_val(props, "pStyle", ""), ("0", 0))
        rules = self.levels.get(self.of.get(number, ""), {})
        if level not in rules or not "".join(t.text or "" for t in paragraph.iter(W + "t")).strip():
            return "", 0, False
        base = self.of[number]  # lists made from the same rule count on together
        if number not in self.seen:
            self.seen.add(number)
            for (n, lvl), start in self.restarts.items():
                if n == number:
                    self.counts[base, lvl] = start - 1
        kind, pattern, start = rules[level]
        self.counts[base, level] = self.counts.get((base, level), start - 1) + 1
        for deeper in [k for k in self.counts if k[0] == base and k[1] > level]:
            del self.counts[deeper]
        if kind in ("bullet", "none"):
            return "-", 0, False

        def shown(match: re.Match) -> str:
            lvl = int(match.group(1)) - 1
            fmt, _, first = rules.get(lvl, ("decimal", "", 1))
            return _numeral(self.counts.get((base, lvl), first), fmt)

        return re.sub(r"%(\d)", shown, pattern), int(base), level == 0 and kind == "decimal"


def _val(node: ET.Element, name: str, default: str) -> str:
    child = node.find(W + name)
    return default if child is None else child.get(W + "val", default)


def _numeral(n: int, kind: str) -> str:
    if kind in ("lowerLetter", "upperLetter"):
        letter = chr(97 + (n - 1) % 26) * ((n - 1) // 26 + 1)
        return letter if kind == "lowerLetter" else letter.upper()
    if kind in ("russianLower", "russianUpper"):
        letter = "абвгдежзиклмнопрстуфхцчшщэюя"[(n - 1) % 28]
        return letter if kind == "russianLower" else letter.upper()
    if kind in ("lowerRoman", "upperRoman"):
        out = ""
        for value, sign in ((1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"), (50, "L"),
                            (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")):
            while n >= value:
                out, n = out + sign, n - value
        return out.lower() if kind == "lowerRoman" else out
    return str(n)


# --------------------------------------------------------------------------- #
# Canvas (QTI)
# --------------------------------------------------------------------------- #
def read_canvas(data: bytes) -> Document:
    """A quiz or course export: a zip with one XML file for each quiz or bank."""
    out = Document()
    entries: list[str] = []
    with _open_zip(data) as archive:
        names = set(archive.namelist())
        known: dict[str, int] = {}

        def text_of(raw: str | None, folder: str) -> str:
            return _canvas_text(raw or "", lambda src: _canvas_picture(archive, names, known, out, src, folder))

        for name in sorted(names):
            if not name.lower().endswith((".xml", ".qti")) or name.endswith("imsmanifest.xml"):
                continue
            root = ET.fromstring(_xml(archive.read(name)))
            for node in root.iter():
                node.tag = node.tag.rsplit("}", 1)[-1]
            folder = posixpath.dirname(name)
            for section in root:
                title = section.get("title") or next(
                    (f.findtext("fieldentry") for f in root.iter("qtimetadatafield")
                     if f.findtext("fieldlabel") == "bank_title"), "") or ""
                for item in section.iter("item"):
                    entries.append(json.dumps(_canvas_item(item, title, lambda raw: text_of(raw, folder)), ensure_ascii=False))
            if root.tag == "assessmentItem":  # QTI 2: rarer and freer, so given as it is
                entries.append(ET.tostring(root, encoding="unicode"))
    block: list[str] = []
    for number, entry in enumerate(entries, 1):
        if block and sum(map(len, block)) + len(entry) > BLOCK_CHARS:
            out.blocks.append({"text": "\n".join(block), "clean": True})
            block = []
        block.append(f"{number}. {entry}")
    if block:
        out.blocks.append({"text": "\n".join(block), "clean": True})
    return out


def _canvas_item(item: ET.Element, quiz: str, text_of) -> dict:
    meta = {f.findtext("fieldlabel"): f.findtext("fieldentry") for f in item.iter("qtimetadatafield")}
    question = {"quiz": quiz, "type": meta.get("question_type"), "points": meta.get("points_possible"),
                "text": text_of(item.findtext("presentation/material/mattext"))}
    parts = []
    names: dict[str, str] = {}
    for response in item.iter("response_lid"):
        options = {}
        for label in response.iter("response_label"):
            options[label.get("ident")] = names[label.get("ident")] = text_of(label.findtext("material/mattext"))
        parts.append({"about": text_of(response.findtext("material/mattext")), "options": list(options.values())})
    if parts:
        question["parts"] = parts
    right, comments = [], []
    for condition in item.iter("respcondition"):
        rules = condition.find("conditionvar")
        gives_points = any((s.text or "0").strip() not in ("0", "0.0", "0.00") for s in condition.iter("setvar"))
        if rules is not None and gives_points:
            wrong = {id(v) for no in rules.iter("not") for v in no.iter("varequal")}
            right += [names.get(v.text or "", v.text or "") for v in rules.iter("varequal") if id(v) not in wrong]
            limits = [f"{v.tag[3:]} {v.text}" for v in rules.iter() if v.tag in ("vargte", "varlte", "vargt", "varlt")]
            if limits and not list(rules.iter("varequal")):
                right.append(" and ".join(limits))
    question["right answers"] = right
    for feedback in item.iter("itemfeedback"):
        comments.append(text_of(next((m.text for m in feedback.iter("mattext")), "")))
    if any(comments):
        question["comments"] = [c for c in comments if c]
    return question


def _canvas_text(raw: str, picture) -> str:
    raw = re.sub(r"<img\b[^>]*?src=[\"']([^\"']+)[\"'][^>]*>", lambda m: f" {picture(html.unescape(m[1]))} ", raw)
    raw = re.sub(r"<(/?)(strong|em)\b[^>]*>", lambda m: f"<{m[1]}{'b' if m[2] == 'strong' else 'i'}>", raw)
    raw = re.sub(r"<br\s*/?>|</(?:p|div|li|tr|h\d)>", "\n", raw)
    raw = re.sub(r"</t[dh]>", " | ", raw)
    raw = re.sub(r"<(?!/?(?:b|i|u|sub|sup)>)[^>]+>", "", raw)
    return re.sub(r"\n\s*\n+", "\n", html.unescape(raw)).strip()


def _canvas_picture(archive, names, known, out: Document, source: str, folder: str) -> str:
    from urllib.parse import unquote

    path = unquote(re.sub(r"^(\$|%24)IMS-CC-FILEBASE(\$|%24)/?", "", source).split("?")[0]).lstrip("/")
    for name in (path, f"web_resources/{path}", posixpath.normpath(posixpath.join(folder, path))):
        if name in names:
            if name not in known:
                try:
                    out.pictures.append(as_png(archive.read(name)))
                except Exception:
                    known[name] = 0
                else:
                    known[name] = len(out.pictures)
            if known[name]:
                return f"[picture {known[name]}]"
    return "[picture that cannot be read]"
