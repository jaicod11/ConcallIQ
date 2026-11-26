"""A small earnings call used across the summarize tests, and canned LLM answers for it."""

import json

from concalliq.models import (
    CallSession,
    ExtractedTranscript,
    SpeakerRole,
    Turn,
)
from tests.factories import make_transcript

M, MGMT, A = SpeakerRole.MODERATOR, SpeakerRole.MANAGEMENT, SpeakerRole.ANALYST

OPENING = (
    "Revenue for the quarter grew 8% year-on-year to ₹1,234 crore, and EBITDA margin improved by "
    "40 bps to 18.5%. We expect demand to stay strong in the second half, and we are maintaining "
    "our guidance of 10% to 12% revenue growth for FY27."
)
MARGIN_ANSWER = (
    "The margin improvement came mainly from lower input costs and better operating leverage in "
    "our domestic business."
)
RISK_ANSWER = (
    "The main risk is a slowdown in export markets, which could weigh on volumes in the coming "
    "quarters."
)


def call_turns(session: CallSession = CallSession.EARNINGS_CALL) -> list[Turn]:
    def turn(speaker: str, role: SpeakerRole, text: str, org: str | None = None) -> Turn:
        return Turn(speaker=speaker, role=role, organization=org, session=session, text=text)

    return [
        turn(
            "Moderator", M, "Ladies and gentlemen, good day and welcome to the Acme Q2 FY27 call."
        ),
        turn("Ravi Kumar", MGMT, OPENING),
        turn(
            "Moderator",
            M,
            "The first question is from the line of Priya Shah from Example Securities.",
        ),
        turn(
            "Priya Shah",
            A,
            "Could you explain what drove the margin improvement this quarter?",
            "Example Securities",
        ),
        turn("Ravi Kumar", MGMT, MARGIN_ANSWER),
        turn(
            "Moderator", M, "The next question is from the line of Arjun Mehta from Sample Capital."
        ),
        turn(
            "Arjun Mehta", A, "What are the key risks to the second half outlook?", "Sample Capital"
        ),
        turn("Ravi Kumar", MGMT, RISK_ANSWER),
    ]


def call_transcript(filing_id: int) -> ExtractedTranscript:
    turns = call_turns()
    text = "Acme Industries Limited Q2 FY27 Earnings Conference Call\n\n" + "\n\n".join(
        f"{t.speaker}: {t.text}" for t in turns
    )
    return make_transcript(filing_id, turns=turns, text=text, char_count=len(text))


def ev(quote: str, speaker: str = "Ravi Kumar") -> dict[str, str]:
    return {"quote": quote, "speaker": speaker}


def map_answer() -> str:
    """What a well-behaved model might extract from the sample call."""
    return json.dumps(
        {
            "management_commentary": [
                {
                    "text": "Demand is expected to stay strong in the second half.",
                    "evidence": [ev("We expect demand to stay strong in the second half")],
                },
            ],
            "guidance": [
                {
                    "text": "FY27 revenue growth guidance of 10% to 12% maintained.",
                    "evidence": [
                        ev("we are maintaining our guidance of 10% to 12% revenue growth for FY27")
                    ],
                },
            ],
            "segment_performance": [],
            "key_metrics": [
                {
                    "metric": "Revenue",
                    "value": "₹1,234 crore",
                    "period": "Q2 FY27",
                    "unit": "₹ crore",
                    "context": "up 8% YoY",
                    "evidence": [
                        ev("Revenue for the quarter grew 8% year-on-year to ₹1,234 crore")
                    ],
                },
            ],
            "notable_qa": [],
            "risks": [],
        }
    )


def reduce_answer(**extra_items: list) -> str:
    """A merged summary: good items, plus whatever bad items a test wants to slip in."""
    data = {
        "management_commentary": [
            {
                "id": "mc1",
                "text": "Demand is expected to stay strong in the second half.",
                "evidence": [ev("We expect demand to stay strong in the second half")],
            },
        ],
        "guidance": [
            {
                "id": "g1",
                "text": "FY27 revenue growth guidance of 10% to 12% maintained.",
                "evidence": [
                    ev("we are maintaining our guidance of 10% to 12% revenue growth for FY27")
                ],
            },
        ],
        "segment_performance": [
            {
                "id": "seg1",
                "segment": "Domestic",
                "notes": "Operating leverage helped margins.",
                "evidence": [ev("better operating leverage in our domestic business")],
            },
        ],
        "key_metrics": [
            {
                "id": "km1",
                "metric": "Revenue",
                "value": "₹1,234 crore",
                "period": "Q2 FY27",
                "unit": "₹ crore",
                "context": "up 8% YoY",
                "evidence": [ev("Revenue for the quarter grew 8% year-on-year to ₹1,234 crore")],
            },
            {
                "id": "km2",
                "metric": "EBITDA margin",
                "value": "18.5%",
                "period": "Q2 FY27",
                "unit": "%",
                "context": "up 40 bps",
                "evidence": [ev("EBITDA margin improved by 40 bps to 18.5%")],
            },
        ],
        "notable_qa": [
            {
                "id": "qa1",
                "question": "What drove the margin improvement?",
                "answer": "Lower input costs and better operating leverage.",
                "asked_by": "Priya Shah (Example Securities)",
                "session": "earnings_call",
                "evidence": [
                    ev("what drove the margin improvement this quarter", "Priya Shah"),
                    ev("came mainly from lower input costs and better operating leverage"),
                ],
            },
        ],
        "risks": [
            {
                "id": "r1",
                "text": "An export slowdown could weigh on volumes.",
                "evidence": [ev("The main risk is a slowdown in export markets")],
            },
        ],
        "tldr": [
            {
                "text": "Revenue grew 8% YoY to ₹1,234 crore; EBITDA margin rose to 18.5%.",
                "based_on": ["km1", "km2"],
            },
            {"text": "FY27 growth guidance of 10% to 12% maintained.", "based_on": ["g1"]},
        ],
        "tone": {
            "label": "positive",
            "score": 0.5,
            "rationale": "Growth, margins and guidance held up.",
        },
    }
    for section, items in extra_items.items():
        data[section] = data.get(section, []) + items
    return json.dumps(data)
