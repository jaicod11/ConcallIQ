from concalliq.models import CallSession, SpeakerRole, Turn
from concalliq.summarize.chunker import chunk_turns, estimate_tokens

M, MGMT, A = SpeakerRole.MODERATOR, SpeakerRole.MANAGEMENT, SpeakerRole.ANALYST


def turn(speaker: str, role: SpeakerRole, words: int, session=CallSession.EARNINGS_CALL) -> Turn:  # noqa: ANN001
    return Turn(speaker=speaker, role=role, session=session, text=" ".join(["word"] * words))


def numbers(chunk) -> list[int]:  # noqa: ANN001
    return [t.number for t in chunk.turns]


def test_budget_is_respected() -> None:
    turns = [turn(f"S{i}", MGMT, 300) for i in range(40)]  # ~375 tokens each
    chunks = chunk_turns(turns, budget_tokens=2000)

    assert len(chunks) > 1
    assert all(chunk.tokens <= 2000 for chunk in chunks)
    assert [n for c in chunks for n in numbers(c)] == list(range(1, 41))  # in order, none lost


def test_short_turns_are_never_split() -> None:
    turns = [turn(f"S{i}", MGMT, 200) for i in range(20)]
    chunks = chunk_turns(turns, budget_tokens=1500)
    for chunk in chunks:
        assert not any(t.continued for t in chunk.turns)
        for numbered in chunk.turns:
            assert numbered.turn == turns[numbered.number - 1]  # whole, unchanged


def test_question_stays_with_its_answers() -> None:
    turns = [
        turn("Moderator", M, 20),
        turn("Opening", MGMT, 700),
        turn("Analyst", A, 100),
        turn("CFO", MGMT, 300),
        turn("CEO", MGMT, 300),
    ]
    # Budget fits the Q&A block (~900 tokens with labels), but not opening + Q&A together.
    chunks = chunk_turns(turns, budget_tokens=1000)
    qa_chunk = next(c for c in chunks if 3 in numbers(c))
    assert numbers(qa_chunk)[-3:] == [3, 4, 5]


def test_single_giant_turn_is_split_into_pieces() -> None:
    paragraph = " ".join(["word"] * 900)  # ~1,125 tokens per paragraph
    giant = Turn(speaker="CEO", role=MGMT, text="\n\n".join([paragraph] * 6))
    chunks = chunk_turns([giant], budget_tokens=2000)

    assert len(chunks) >= 3
    assert all(c.tokens <= 2000 for c in chunks)
    pieces = [t for c in chunks for t in c.turns]
    assert pieces[0].continued is False and all(p.continued for p in pieces[1:])
    assert all(p.number == 1 for p in pieces)  # still turn T1
    assert sum(p.turn.text.count("word") for p in pieces) == 900 * 6  # nothing lost


def test_sessions_are_never_mixed() -> None:
    turns = [
        turn("Host", MGMT, 30, CallSession.MEDIA_CALL),
        turn("Journalist", A, 30, CallSession.MEDIA_CALL),
    ]
    turns += [turn("Moderator", M, 30), turn("CFO", MGMT, 30)]
    chunks = chunk_turns(turns, budget_tokens=7000)
    assert [(c.session, numbers(c)) for c in chunks] == [
        (CallSession.MEDIA_CALL, [1, 2]),
        (CallSession.EARNINGS_CALL, [3, 4]),
    ]
    assert chunks[1].context == ""  # no overlap across sessions


def test_next_chunk_gets_the_end_of_the_previous_turn_as_context() -> None:
    turns = [turn(f"S{i}", MGMT, 300) for i in range(10)]
    chunks = chunk_turns(turns, budget_tokens=1000, overlap_chars=200)
    assert chunks[0].context == ""
    assert len(chunks[1].context) == 200
    assert chunks[0].turns[-1].render().endswith(chunks[1].context)


def test_rendering_and_estimate() -> None:
    [chunk] = chunk_turns(
        [Turn(speaker="Ankur Rudra", role=A, organization="JP Morgan", text="Hi.")]
    )
    assert chunk.text == "[T1] Ankur Rudra (analyst, JP Morgan): Hi."
    assert estimate_tokens("abcd" * 10) == 10
