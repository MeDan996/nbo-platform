"""What the image model is asked when an author edits a figure (issue 44)."""
from __future__ import annotations

from app.services.translation import LANGUAGE_NAMES

MAX_PROMPT = 2000
# The formats the model accepts.
EDITABLE_TYPES = ("image/png", "image/jpeg", "image/webp")

_INTRO = "This is a figure from a biology olympiad question."
_KEEP = (
    "Keep the drawing, photographs, data points, lines, colours, layout, "
    "proportions and lettering style exactly as they are. Do not crop the figure "
    "or add anything to it."
)


def build_prompt(mode: str, source: str, target: str, note: str) -> str:
    if mode == "translate":
        parts = [
            _INTRO,
            f"Translate every piece of text in it from {LANGUAGE_NAMES[source]} into "
            f"{LANGUAGE_NAMES[target]}: titles, axis labels, legends and annotations. "
            f"Use the standard terms of {LANGUAGE_NAMES[target]} biology textbooks, "
            "spelled correctly. Leave Latin species names, gene and protein symbols, "
            "formulas, numbers, units and the letters or numbers that label panels "
            "as they are.",
            "Change nothing but the language. " + _KEEP,
        ]
        if note:
            parts.append("The author adds: " + note)
    else:
        parts = [
            _INTRO,
            "Make only this change: " + note,
            "Everything the change does not concern stays as it is, including the "
            "language of the text. " + _KEEP,
        ]
    return "\n\n".join(parts)
