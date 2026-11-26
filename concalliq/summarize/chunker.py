"""Split a transcript's speaker turns into chunks for the map step.

Rules:
  - never split inside a turn, unless a single turn is bigger than the whole budget (then at
    paragraph, and if needed sentence, boundaries);
  - keep an analyst's question together with management's answer(s) when it fits;
  - never mix sessions (a media call and the earnings call go to separate chunks);
  - repeat the end of the previous chunk's last turn as read-only CONTEXT, so an answer that
    starts a chunk can still be understood.
Token counts are estimated as characters / 4, which is close enough to budget with.
"""

import math
import re
from dataclasses import dataclass, field

from concalliq.models import CallSession, SpeakerRole, Turn

CHARS_PER_TOKEN = 4


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN)


@dataclass(frozen=True)
class NumberedTurn:
    number: int  # T1, T2, ... in prompts and evidence
    turn: Turn
    continued: bool = False  # a piece of a turn that was too big for one chunk

    def render(self) -> str:
        who = self.turn.speaker
        details = [self.turn.role.value] + (
            [self.turn.organization] if self.turn.organization else []
        )
        suffix = " (continued)" if self.continued else ""
        return f"[T{self.number}] {who} ({', '.join(details)}){suffix}: {self.turn.text}"


@dataclass
class Chunk:
    index: int
    session: CallSession
    turns: list[NumberedTurn] = field(default_factory=list)
    context: str = ""  # end of the previous chunk, for understanding only

    @property
    def text(self) -> str:
        return "\n\n".join(t.render() for t in self.turns)

    @property
    def tokens(self) -> int:
        return estimate_tokens(self.text)


def chunk_turns(
    turns: list[Turn], *, budget_tokens: int = 7000, overlap_chars: int = 600
) -> list[Chunk]:
    numbered = [NumberedTurn(i, t) for i, t in enumerate(turns, start=1)]
    chunks: list[Chunk] = []
    for session, session_turns in _by_session(numbered):
        for block in _qa_blocks(session_turns):
            for unit in _fit(block, budget_tokens):
                _add(chunks, session, unit, budget_tokens)
    for previous, chunk in zip(chunks, chunks[1:], strict=False):
        if previous.session == chunk.session and overlap_chars > 0:
            chunk.context = previous.turns[-1].render()[-overlap_chars:]
    for index, chunk in enumerate(chunks):
        chunk.index = index
    return chunks


def _by_session(turns: list[NumberedTurn]) -> list[tuple[CallSession, list[NumberedTurn]]]:
    groups: list[tuple[CallSession, list[NumberedTurn]]] = []
    for turn in turns:
        if groups and groups[-1][0] == turn.turn.session:
            groups[-1][1].append(turn)
        else:
            groups.append((turn.turn.session, [turn]))
    return groups


def _qa_blocks(turns: list[NumberedTurn]) -> list[list[NumberedTurn]]:
    """An analyst's turn starts a block that also holds the management answers after it;
    every other turn (moderator, opening remarks) is a block of its own."""
    blocks: list[list[NumberedTurn]] = []
    for turn in turns:
        role = turn.turn.role
        in_qa = bool(blocks) and blocks[-1][0].turn.role is SpeakerRole.ANALYST
        if role is SpeakerRole.MANAGEMENT and in_qa:
            blocks[-1].append(turn)
        else:
            blocks.append([turn])
    return blocks


def _fit(block: list[NumberedTurn], budget: int) -> list[list[NumberedTurn]]:
    """The block as one unit if it fits, else its turns one by one (huge turns split)."""
    if _tokens(block) <= budget:
        return [block]
    units: list[list[NumberedTurn]] = []
    for turn in block:
        if _tokens([turn]) <= budget:
            units.append([turn])
        else:
            units.extend([piece] for piece in _split_turn(turn, budget))
    return units


def _split_turn(turn: NumberedTurn, budget: int) -> list[NumberedTurn]:
    """A single turn bigger than the budget: split at paragraphs, then sentences."""
    max_chars = budget * CHARS_PER_TOKEN - 200  # room for the label
    parts = turn.turn.text.split("\n\n")
    pieces: list[str] = []
    for part in parts:
        if len(part) <= max_chars:
            pieces.append(part)
        else:
            pieces.extend(_split_sentences(part, max_chars))
    texts = _pack(pieces, max_chars, joiner="\n\n")
    return [
        NumberedTurn(turn.number, turn.turn.model_copy(update={"text": text}), continued=i > 0)
        for i, text in enumerate(texts)
    ]


def _split_sentences(text: str, max_chars: int) -> list[str]:
    sentences = re.split(r"(?<=[.?!])\s+", text)
    pieces = []
    for sentence in sentences:  # a sentence longer than the budget is cut by length
        pieces.extend(sentence[i : i + max_chars] for i in range(0, len(sentence), max_chars))
    return _pack(pieces, max_chars, joiner=" ")


def _pack(pieces: list[str], max_chars: int, *, joiner: str) -> list[str]:
    packed: list[str] = []
    for piece in pieces:
        if packed and len(packed[-1]) + len(joiner) + len(piece) <= max_chars:
            packed[-1] = packed[-1] + joiner + piece
        else:
            packed.append(piece)
    return packed


def _add(chunks: list[Chunk], session: CallSession, unit: list[NumberedTurn], budget: int) -> None:
    current = chunks[-1] if chunks else None
    if current and current.session == session and _tokens(current.turns + unit) <= budget:
        current.turns.extend(unit)
    else:
        chunks.append(Chunk(index=len(chunks), session=session, turns=list(unit)))


def _tokens(turns: list[NumberedTurn]) -> int:
    return estimate_tokens("\n\n".join(t.render() for t in turns))
