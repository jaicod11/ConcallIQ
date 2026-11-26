"""Unicode clean-up shared by the extract stage (cleaning) and the summarize stage (grounding).

Both must normalise text the same way: summaries are verified against the cleaned transcript,
so an evidence quote only matches if it went through the same normalisation.
"""

import re
import unicodedata

# A broken font maps the "ff" ligature to U+01AF. Every case in the TCS transcript fits:
# "O\u01afcer" = Officer, "e\u01aficiency" = efficiency, "o\u01af" = off.
_BROKEN_FF = re.compile("(?<=[A-Za-z])\u01af|\u01af(?=[a-z])")
# The "Rupee Foradian" font (Infosys) draws the rupee sign as a backtick: "EPS ... at `19.32".
# A backtick right before a digit is never anything else in a transcript.
_RUPEE_AS_BACKTICK = re.compile(r"`(?=\d)")

# Escapes, not literal characters, so every entry is visible when reading the code.
_CHARACTER_FIXES = str.maketrans(
    {
        "\u2018": "'",  # left single quote
        "\u2019": "'",  # right single quote / apostrophe
        "\u201a": "'",
        "\u201b": "'",
        "\u201c": '"',  # left double quote
        "\u201d": '"',  # right double quote
        "\u201e": '"',
        "\u00ad": "",  # soft hyphen: only marks where a word *may* break
        "\u200b": "",  # zero-width space / non-joiner / joiner, byte-order mark
        "\u200c": "",
        "\u200d": "",
        "\ufeff": "",
        "\uf0b7": "\u2022",  # private-use bullet from the Symbol font -> normal bullet
    }
)


def normalise_text(text: str) -> str:
    """Unicode clean-up of a piece of text; no words are added, removed or reordered."""
    text = unicodedata.normalize("NFKC", text)  # ligatures, non-breaking spaces, "..." char
    text = _BROKEN_FF.sub("ff", text)
    text = _RUPEE_AS_BACKTICK.sub("\u20b9", text)  # -> ₹
    text = text.translate(_CHARACTER_FIXES)
    return " ".join(text.split())


def normalise_for_matching(text: str) -> str:
    """normalise_text + lower case: for comparing an LLM's quote with the transcript."""
    return normalise_text(text).lower()
