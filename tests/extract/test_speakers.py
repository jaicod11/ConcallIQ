"""Speaker turn parsing on clean paragraphs: the label styles seen in real transcripts."""

import pytest

from concalliq.extract.speakers import (
    UNKNOWN_SPEAKER,
    parse_label,
    parse_participants,
    split_turns,
)
from concalliq.models import CallSession, SpeakerRole

M, MGMT, A, U = (
    SpeakerRole.MODERATOR,
    SpeakerRole.MANAGEMENT,
    SpeakerRole.ANALYST,
    SpeakerRole.UNKNOWN,
)


def summary(paragraphs: list[str], company: str | None = "Acme Industries Limited"):
    split = split_turns(paragraphs, company_name=company)
    return [(t.speaker, t.role, t.organization, t.text) for t in split.turns]


def test_colon_labels_on_their_own_line_and_inline() -> None:
    turns = summary(
        [
            "Moderator:",
            "Ladies and gentlemen, welcome. I now hand over to Mr. Ravi Kumar, CFO.",
            "Ravi Kumar: Thank you. Revenue grew 8%.",
            "Margins improved too.",
        ]
    )
    assert [(speaker, text) for speaker, _, _, text in turns] == [
        ("Moderator", "Ladies and gentlemen, welcome. I now hand over to Mr. Ravi Kumar, CFO."),
        ("Ravi Kumar", "Thank you. Revenue grew 8%.\n\nMargins improved too."),
    ]


def test_without_any_announced_question_a_mentioned_speaker_stays_unknown() -> None:
    """Being named in the opening only counts once we can see where Q&A starts (an analyst
    could be thanked by name too), so with no Q&A at all the role stays unknown."""
    turns = summary(["Moderator: I now hand over to Mr. Ravi Kumar.", "Ravi Kumar: Thank you."])
    assert turns[1][:2] == ("Ravi Kumar", U)


def test_names_alone_on_a_line_with_participants_list() -> None:
    """Infosys style: no colons; the participants list says who is who."""
    turns = summary(
        [
            "CORPORATE PARTICIPANTS:",
            "Salil Parekh",
            "Chief Executive Officer and Managing Director",
            "Rishi Basu",
            "Head - Corporate Communications",
            "JOURNALISTS",
            "Meghna Sen",
            "CNBC-TV18",
            "Rishi Basu",
            "A very good evening, everyone. With me is Salil Parekh.",
            "Salil Parekh",
            "Thanks, Rishi.",
            "Meghna Sen",
            "My question is on guidance.",
        ],
        company="Infosys Ltd",
    )
    assert [(s, r, o) for s, r, o, _ in turns] == [
        ("Rishi Basu", MGMT, None),
        ("Salil Parekh", MGMT, None),
        ("Meghna Sen", A, "CNBC-TV18"),
    ]
    assert turns[2][3] == "My question is on guidance."


def test_all_caps_management_list_with_inline_heading() -> None:
    """HDFC Bank style: 'MANAGEMENT: MR. X – TITLE – COMPANY', entries running together."""
    participants, ranges = parse_participants(
        [
            "Q2 FY27 Earnings Conference Call",
            "MANAGEMENT: MR. SASHIDHAR JAGDISHAN – MANAGING DIRECTOR AND CHIEF EXECUTIVE OFFICER – "
            "HDFC BANK LIMITED MR. ANUP BAGCHI – ADDITIONAL DIRECTOR – HDFC BANK LIMITED",
            "MR. KAIZAD BHARUCHA – DEPUTY MANAGING DIRECTOR – HDFC BANK LIMITED",
            "Moderator:",
        ]
    )
    assert [(p.name, p.role) for p in participants] == [
        ("Sashidhar Jagdishan", MGMT),
        ("Anup Bagchi", MGMT),
        ("Kaizad Bharucha", MGMT),
    ]
    assert ranges == [range(1, 3)]


def test_analyst_firm_from_label_and_from_moderator_introduction() -> None:
    turns = summary(
        [
            "Moderator: The first question is from the line of Priya Shah from Example "
            "Securities. Please go ahead.",
            "Priya Shah: What drove margins?",
            "Ravi Kumar: Input costs eased.",
            "Moderator: The next question is from Arjun Mehta of Bank of America.",
            "Arjun Mehta: Thanks. One more on capex.",
            "Neha Gupta – Sample Capital: Can I squeeze in one?",
            "Ravi Kumar: Sure.",
        ]
    )
    roles = {speaker: (role, org) for speaker, role, org, _ in turns}
    assert roles["Priya Shah"] == (A, "Example Securities")
    assert roles["Arjun Mehta"] == (A, "Bank of America")
    assert roles["Neha Gupta"] == (A, "Sample Capital")
    assert roles["Moderator"] == (M, None)


def test_opening_speakers_are_management_when_there_is_no_list() -> None:
    """TCS style: no participants list, but the opening names the team before Q&A starts."""
    turns = summary(
        [
            "Moderator: Welcome. I now hand over to Ms. Nehal Shah, Head of Investor Relations.",
            "Nehal Shah: We have with us today Mr. K Krithivasan, CEO.",
            "K Krithivasan: Thank you, Nehal. Revenue grew.",
            "Moderator: The first question is from the line of Kumar Rakesh from BNP Paribas.",
            "Kumar Rakesh: Congratulations. On deal wins?",
            "K Krithivasan: Deal wins were strong.",
        ]
    )
    roles = {speaker: role for speaker, role, _, _ in turns}
    assert roles == {"Moderator": M, "Nehal Shah": MGMT, "K Krithivasan": MGMT, "Kumar Rakesh": A}


def test_cover_letter_and_title_become_front_matter() -> None:
    split = split_turns(
        [
            "Dear Sir/Madam,",
            "Sub: Transcript of the earnings call",
            "Registered Office: Mumbai",
            "Acme Industries Limited Q2 FY27 Earnings Call",
            "Moderator: Good day and welcome.",
            "Ravi Kumar: Thank you. Revenue grew. Over to Ravi Kumar.",
        ],
        company_name="Acme Industries Limited",
    )
    assert split.front_matter[0] == "Dear Sir/Madam,"
    assert len(split.front_matter) == 4
    assert [t.speaker for t in split.turns] == ["Moderator", "Ravi Kumar"]


def test_unknown_format_degrades_to_one_unknown_turn() -> None:
    split = split_turns(["Some text without any speaker labels.", "More text here."])
    assert [(t.speaker, t.role) for t in split.turns] == [(UNKNOWN_SPEAKER, U)]
    assert split.turns[0].text == "Some text without any speaker labels.\n\nMore text here."
    assert split.front_matter == []


@pytest.mark.parametrize(
    "paragraphs",
    [
        [],
        [""],
        [":", "::", ": : :"],
        ["Moderator:"],
        ["\u0000� weird \x07 bytes"],
        ["A" * 5000],
        ["Revenue: grew 8%", "Margin: up"],  # label-shaped but not people
    ],
)
def test_garbage_never_crashes(paragraphs: list[str]) -> None:
    split = split_turns(paragraphs, company_name=None)
    assert isinstance(split.turns, list)


def test_company_name_on_a_title_page_is_not_a_speaker() -> None:
    turns = summary(
        [
            "Moderator: Welcome to the media call.",
            "Ravi Kumar: Thanks. Ravi Kumar here.",
            "Acme Industries Limited",
            "Earnings call with analysts",
            "Acme Industries Limited",
            "Moderator: Welcome to the analyst call.",
        ]
    )
    assert "Acme Industries Limited" not in {speaker for speaker, *_ in turns}


@pytest.mark.parametrize(
    ("raw", "speaker", "organization"),
    [
        ("Mr. Ankur Rudra – JP Morgan", "Ankur Rudra", "JP Morgan"),
        ("Ankur Rudra (JP Morgan)", "Ankur Rudra", "JP Morgan"),
        ("K Krithivasan", "K Krithivasan", None),
        ("Moderator", "Moderator", None),
    ],
)
def test_parse_label(raw: str, speaker: str, organization: str | None) -> None:
    label = parse_label(raw)
    assert label is not None
    assert (label.speaker, label.organization) == (speaker, organization)


@pytest.mark.parametrize("raw", ["Sub", "Registered Office", "revenue grew", "Q2 FY27 Results", ""])
def test_parse_label_rejects_non_names(raw: str) -> None:
    assert parse_label(raw) is None


def test_name_dash_designation_lines_as_labels() -> None:
    """Bharti Airtel style: 'Name – Designation, Company' or 'Name – Moderator' on its own line."""
    turns = summary(
        [
            "CORPORATE PARTICIPANTS",
            "Mr. Shashwat Sharma",
            "Managing Director and Chief Executive Officer (Airtel India), Bharti Airtel Limited",
            "Vaidehi Sharma – Moderator",
            "The first question comes from Mr. Manish Adukia. Please unmute.",
            "Manish Adukia - Goldman Sachs",
            "Thank you for taking my question. What about pricing?",
            "Shashwat Sharma – Managing Director and Chief Executive Officer (Airtel India), "
            "Bharti Airtel Limited",
            "Look, when we speak about pricing architecture, we think long term.",
        ],
        company="Bharti Airtel Ltd",
    )
    assert [(speaker, role, org) for speaker, role, org, _ in turns] == [
        ("Vaidehi Sharma", M, None),
        ("Manish Adukia", A, "Goldman Sachs"),
        ("Shashwat Sharma", MGMT, None),
    ]
    assert turns[2][3] == "Look, when we speak about pricing architecture, we think long term."


def test_dash_heading_run_into_its_paragraph_still_starts_a_turn() -> None:
    """Bharti Airtel's PDF once joined the heading and the answer into one paragraph."""
    cfo = "Soumen Ray - Group Chief Financial Officer, Bharti Airtel Limited"
    turns = summary(
        [
            "Vaidehi Sharma – Moderator",
            "Welcome. Over to Mr. Soumen Ray.",
            cfo,
            "Thanks, Vaidehi. Good afternoon, everyone.",
            "The next question comes from Mr. Aditya Bansal. Please unmute.",
            "Aditya Bansal - Motilal Oswal",
            "Any quantification of the ARPU from voice-only plans?",
            f"{cfo} I won't say too much because this cohort is very small.",
        ],
        company="Bharti Airtel Ltd",
    )
    assert [speaker for speaker, *_ in turns] == [
        "Vaidehi Sharma",
        "Soumen Ray",
        "Aditya Bansal",
        "Soumen Ray",
    ]
    assert turns[2][3] == "Any quantification of the ARPU from voice-only plans?"
    assert turns[3][3] == "I won't say too much because this cohort is very small."


def test_one_word_label_counts_when_the_moderator_announced_that_name() -> None:
    """HDFC Bank: "Chintan:" (no surname) after "the line of Chintan from Autonomous"."""
    turns = summary(
        [
            "Moderator: Thank you. Next question is from the line of Chintan from Autonomous.",
            "Chintan:",
            "Is the industry able to make an ROE above its cost of equity?",
            "Revenue:",
            "Moderator: Thank you. That was the last question.",
        ]
    )
    assert [(speaker, org) for speaker, _, org, _ in turns] == [
        ("Moderator", None),
        ("Chintan", "Autonomous"),
        ("Moderator", None),
    ]
    assert turns[1][3].endswith("Revenue:")  # an unannounced single word stays text


def test_dash_heading_is_not_a_speaker() -> None:
    """'Key Highlights – Q2 FY27' has the same shape but no evidence of being a person."""
    turns = summary(
        [
            "Moderator: Welcome. Over to Mr. Ravi Kumar.",
            "Ravi Kumar: Thank you.",
            "Key Highlights – Strong Quarter",
            "Revenue grew 8% and margins improved.",
        ]
    )
    assert [speaker for speaker, *_ in turns] == ["Moderator", "Ravi Kumar"]
    assert "Key Highlights – Strong Quarter" in turns[1][3]


def test_media_call_then_earnings_call_split_like_icici_bank() -> None:
    """ICICI Bank files both calls in one PDF: the media call first (journalists from news
    outlets), then the earnings call (analysts from brokerages). Each call opens with its own
    title line, and the questioners must land in the right session."""
    split = split_turns(
        [
            "Media conference call for quarter ended September 30, 2026",
            "Moderator: We welcome you all to ICICI Bank's results conference call with "
            "Mr. Sandeep Batra.",
            "Sandeep Batra: Good evening. Profit after tax grew 20.1%.",
            "Moderator: The first question is from Ashish Agashe from PTI.",
            "Ashish Agashe: What about deposit growth?",
            "Sandeep Batra: Deposits grew well.",
            "Moderator: Thank you. This brings the conference call to an end.",
            "Earnings conference call - Quarter ended September 30, 2026 (Q2-2027)",
            "Moderator: Ladies and gentlemen, welcome to ICICI Bank Limited Q2 FY27 Earnings "
            "Conference Call.",
            "Sandeep Batra: Thank you. Let me take you through the results.",
            "Moderator: We'll take our first question from the line of Mahrukh Adajania from "
            "Tara Capital.",
            "Mahrukh Adajania: On corporate growth, is it temporary?",
            "Sandeep Batra: No, it is broad based.",
        ],
        company_name="ICICI Bank Ltd",
    )
    sessions = {(t.speaker, t.organization): t.session for t in split.turns if t.role is A}
    assert sessions == {
        ("Ashish Agashe", "PTI"): CallSession.MEDIA_CALL,
        ("Mahrukh Adajania", "Tara Capital"): CallSession.EARNINGS_CALL,
    }
    media = [t for t in split.turns if t.session is CallSession.MEDIA_CALL]
    assert media[-1].text == "Thank you. This brings the conference call to an end."


def test_opening_remarks_headings_like_icici_bank() -> None:
    """ICICI Bank: no "Sandeep Bakhshi:" label anywhere, just a heading before his speech. The
    full name comes from the moderator's hand-over, "Anindya" from his later Q&A labels."""
    paragraphs = [
        "Moderator: Ladies and gentlemen, good day, and welcome to ICICI Bank Limited Q2 FY27 "
        "Earnings Conference Call.",
        "I now hand the conference over to Mr. Sandeep Bakhshi, Managing Director and Chief "
        "Executive Officer of ICICI Bank. Thank you, and over to you, sir.",
        "Mr. Bakhshi's opening remarks:",
        "Thank you. Good evening to all of you and welcome to the ICICI Bank Earnings Call.",
        "I now hand the call over to Anindya.",
        "Anindya's opening remarks:",
        "Thank you, Sandeep. I will talk about loan growth and credit quality.",
        "Moderator: Thank you. The first question is from the line of Kunal Shah from Citi.",
        "Kunal Shah: What drove the margin?",
        "Anindya Banerjee: Mainly the deposit mix.",
        "Kunal Shah: And credit costs?",
        "Anindya Banerjee: Stable.",
    ]
    turns = split_turns(paragraphs, company_name="ICICI Bank Limited").turns
    assert [(t.speaker, t.role) for t in turns] == [
        ("Moderator", SpeakerRole.MODERATOR),
        ("Sandeep Bakhshi", SpeakerRole.MANAGEMENT),
        ("Anindya Banerjee", SpeakerRole.MANAGEMENT),
        ("Moderator", SpeakerRole.MODERATOR),
        ("Kunal Shah", SpeakerRole.ANALYST),
        ("Anindya Banerjee", SpeakerRole.MANAGEMENT),
        ("Kunal Shah", SpeakerRole.ANALYST),
        ("Anindya Banerjee", SpeakerRole.MANAGEMENT),
    ]
    assert turns[1].text.startswith("Thank you. Good evening")  # the heading itself is not text
    assert "opening remarks" not in turns[0].text
