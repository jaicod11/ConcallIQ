"""Split clean paragraphs into speaker turns: [{speaker, role, organization, text}].

Label styles seen in the real transcripts (and handled here):
  "Moderator:" on its own line         (HDFC Bank, TCS)
  "Srinivasan Vaidyanathan: Okay. ..."  label and text on one line (HDFC Bank, Sun Pharma)
  "Salil Parekh" alone on a line        (Infosys, no colon)
  "Ankur Rudra – JP Morgan:"            name with firm
  "Shashwat Sharma – Managing Director and CEO (Airtel India), Bharti Airtel Limited"
  "Vaidehi Sharma – Moderator"          name + designation/role on its own line (Bharti Airtel)
  "Soumen Ray - Group CFO, ... I won't"  that heading run into the text (seen once in Airtel's)
How a paragraph start is accepted as a speaker label (to avoid "Sub:", "Note:", headings):
  - a role word (Moderator, Operator, Management, ...), or
  - a name from the participants list at the start of the transcript, or
  - a person-shaped name (2-5 capitalised words) used as a label at least twice.
Everything before the first real turn (cover letter, title, participants, disclaimer) is
front matter. If no turns are found, the whole body becomes one "unknown" turn: an unusual
format degrades gracefully instead of crashing (the extract stage then decides what to do).

Roles, most reliable evidence first:
  1. role word in the label; 2. the participants list (management vs analysts/journalists);
  3. a firm in the label that isn't the company -> analyst; 4. introduced by the moderator
  ("The next question is from the line of X from Y") -> analyst at Y; 5. spoke before the
  first question was announced (opening remarks) -> management; 6. otherwise unknown.
"""

import re
from collections import Counter
from dataclasses import dataclass, field

from rapidfuzz import fuzz

from concalliq.extract.cleaning import looks_like_title_line
from concalliq.models import CallSession, SpeakerRole, Turn

UNKNOWN_SPEAKER = "unknown"

# Title lines that open a call inside the PDF: "Media Conference Call",
# "Q2 FY27 Earnings Conference Call", "Earnings conference call - Quarter ended ...".
_MEDIA_TITLE = re.compile(
    r"\bmedia\s+(?:conference\s+)?call\b|\bpress\s+conference\b|\bcall\s+with\s+(?:the\s+)?media\b"
    r"|\bmedia\s+interaction\b",
    re.I,
)
_EARNINGS_TITLE = re.compile(
    r"\bearnings\s+(?:conference\s+)?(?:call|webinar)\b|\banalysts?(?:\s+and\s+investors?)?\s+"
    r"(?:conference\s+)?call\b|\binvestors?'?\s+(?:conference\s+)?call\b",
    re.I,
)
_MAX_TITLE_WORDS = 16

_ROLE_WORDS = {
    "moderator": SpeakerRole.MODERATOR,
    "operator": SpeakerRole.MODERATOR,
    "coordinator": SpeakerRole.MODERATOR,
    "conference coordinator": SpeakerRole.MODERATOR,
    "host": SpeakerRole.MODERATOR,
    "management": SpeakerRole.MANAGEMENT,
    "participant": SpeakerRole.ANALYST,
    "analyst": SpeakerRole.ANALYST,
    "unidentified participant": SpeakerRole.ANALYST,
    "unidentified analyst": SpeakerRole.ANALYST,
    "unidentified speaker": SpeakerRole.UNKNOWN,
}
# Label-shaped things that are not people (mostly from cover letters and headers).
_NOT_NAMES = {
    "sub", "subject", "ref", "reference", "note", "tel", "fax", "email", "e-mail", "website",
    "cin", "date", "time", "venue", "registered office", "corporate office", "regd office",
    "scrip code", "scrip symbol", "symbol", "isin", "disclaimer", "agenda", "dear sir",
    "dear sirs", "dear madam", "thank you", "thanks", "okay", "ok", "yes", "sure", "hello",
    "good evening", "good morning", "good afternoon", "ladies and gentlemen", "kind regards",
    "yours faithfully", "yours truly", "thanking you", "participants", "q", "a",
}  # fmt: skip
_HONORIFIC = re.compile(r"^(?:mr|ms|mrs|dr|shri|smt|prof)\.?\s+", re.I)
_COLON_LABEL = re.compile(r"^(?P<label>[^:]{1,80}?)\s*:\s*(?P<rest>.*)$", re.S)
# ICICI Bank writes a heading instead of a label: "Mr. Bakhshi's opening remarks:".
_REMARKS_HEADING = re.compile(
    r"^(?P<name>[^:]{1,60}?)['’]s\s+(?:opening\s+|closing\s+|concluding\s+)?remarks\s*:?\s*$",
    re.I,
)
_NAME_WITH_ORG = [
    re.compile(r"^(?P<name>.+?)\s*\((?P<org>[^)]+)\)$"),  # Name (Firm)
    re.compile(r"^(?P<name>.+?)\s+[–—-]\s+(?P<org>.+)$"),  # Name – Firm
]
# A heading is either alone ("CORPORATE PARTICIPANTS:") or followed by a colon and the first
# entry ("MANAGEMENT: MR. SASHIDHAR JAGDISHAN - ..."), never part of a sentence.
_HEADING_TAIL = r"\s*(?::\s*(?P<rest>.*))?$"
_MANAGEMENT_HEADING = re.compile(
    r"^(?:corporate participants|company participants|company representatives|management"
    r"(?: team| participants| speakers)?|key management(?: personnel)?|speakers?)" + _HEADING_TAIL,
    re.I | re.S,
)
_QUESTIONER_HEADING = re.compile(
    r"^(?:analysts?|analyst participants|journalists?|media|media participants|investors|"
    r"conference call participants|call participants|participants)" + _HEADING_TAIL,
    re.I | re.S,
)
_ENTRY_SEPARATOR = re.compile(r"\s+[–—-]\s+|\s*:\s+|,\s+")
# Entries in an ALL-CAPS list can run together: "... HDFC BANK LIMITED MR. ANUP BAGCHI – ..."
_NEXT_ENTRY = re.compile(r"\s(?=(?:MR|MS|MRS|DR)\.?\s)")
_DETAIL_END_OK = re.compile(r"(?:ltd|inc|co|pvt|llp|plc|corp)\.$", re.I)
# A sentence break ("Thank you. Good evening") or a question: speech, not a list entry.
_SENTENCE_INSIDE = re.compile(r"[a-z][.?!]\s+[A-Z]|\?")
# "The next question is from the line of Ankur Rudra from JP Morgan."
_QUESTION_FROM = re.compile(
    r"questions?\s+(?:is\s+|comes\s+|will\s+be\s+)?(?:from|by)\s+(?:the\s+line\s+of\s+)?"
    r"(?:(?:Mr|Ms|Mrs|Dr)\.?\s+)?(?P<name>[A-Z][\w.'-]*(?:\s+[A-Z][\w.'-]*){0,4})"
    r"(?:\s+(?:from|of|with|at)\s+(?P<org>[A-Z][\w&.'-]*(?:\s+(?:of|and|&|[A-Z][\w&.'-]*)){0,5}))?"
)


@dataclass(frozen=True)
class Participant:
    name: str
    role: SpeakerRole
    organization: str | None


@dataclass(frozen=True)
class Label:
    speaker: str  # as written, without honorific
    organization: str | None
    key: str  # normalised, for matching


@dataclass
class SpeakerSplit:
    front_matter: list[str]
    body: list[str]
    turns: list[Turn]
    participants: list[Participant] = field(default_factory=list)


def normalise_name(name: str) -> str:
    name = _HONORIFIC.sub("", name.strip())
    name = re.sub(r"[.,'’]", " ", name.lower())
    return " ".join(name.split())


def parse_label(raw: str) -> Label | None:
    """Turn 'Mr. Ankur Rudra – JP Morgan' into a Label, or None if it isn't name-shaped."""
    text = raw.strip().strip("*").strip()
    name, organization = text, None
    for pattern in _NAME_WITH_ORG:
        match = pattern.match(text)
        if match:
            name, organization = match["name"], match["org"].strip()
            break
    name = _HONORIFIC.sub("", name).strip()
    if not _is_name_shaped(name):
        return None
    return Label(speaker=name, organization=organization, key=normalise_name(name))


def _is_name_shaped(name: str) -> bool:
    words = name.split()
    if not 1 <= len(words) <= 5 or any(char.isdigit() for char in name):
        return False
    if normalise_name(name) in _NOT_NAMES:
        return False
    return all(word[0].isupper() for word in words)


def _role_word(label: Label) -> SpeakerRole | None:
    """Moderator / Management / ... either as the label itself or after the dash
    ("Vaidehi Sharma – Moderator")."""
    return _ROLE_WORDS.get(label.key) or _ROLE_WORDS.get(normalise_name(label.organization or ""))


def _is_company(label: Label, company_name: str | None) -> bool:
    if not company_name:
        return False

    def strip_suffix(name: str) -> str:
        return re.sub(r"\b(?:limited|ltd)\b", "", normalise_name(name)).strip()

    return strip_suffix(label.speaker) == strip_suffix(company_name)


# ---------------------------------------------------------------------- participants list


def parse_participants(paragraphs: list[str]) -> tuple[list[Participant], list[range]]:
    """Read "Corporate Participants" / "Analysts" style lists anywhere in the document (one PDF
    can hold two calls, each with its own list). Returns the participants and the paragraph
    ranges the lists occupy, so those paragraphs are never mistaken for speech."""
    participants: list[Participant] = []
    ranges: list[range] = []
    index = 0
    while index < len(paragraphs):
        heading = _heading(paragraphs[index])
        if heading is None:
            index += 1
            continue
        list_start = index
        role, rest = heading
        entries = _NEXT_ENTRY.split(rest) if rest else []
        index += 1
        # Entries follow until the next heading or something that isn't a list entry.
        while index < len(paragraphs) and _heading(paragraphs[index]) is None:
            paragraph = paragraphs[index]
            label = _label_at_start(paragraph)
            if label and _role_word(label[0]):
                break  # "Moderator: Ladies and gentlemen..." - the call has started
            if _split_entry(paragraph):
                entries.extend(_NEXT_ENTRY.split(paragraph))
                index += 1
            elif (
                _is_name_shaped(_HONORIFIC.sub("", paragraph))
                and index + 1 < len(paragraphs)
                and _is_detail(paragraphs[index + 1])
            ):
                entries.append(f"{paragraph} – {paragraphs[index + 1]}")  # name, then detail
                index += 2
            else:
                break
        for entry in entries:
            participant = _participant_from_entry(entry, role)
            if participant:
                participants.append(participant)
        ranges.append(range(list_start, index))
    return participants, ranges


def _heading(paragraph: str) -> tuple[SpeakerRole, str] | None:
    if len(paragraph.split()) > 40:
        return None
    for pattern, role in (
        (_MANAGEMENT_HEADING, SpeakerRole.MANAGEMENT),
        (_QUESTIONER_HEADING, SpeakerRole.ANALYST),
    ):
        match = pattern.match(paragraph)
        if match:
            return role, (match["rest"] or "").strip()
    return None


def _split_entry(paragraph: str) -> tuple[str, str] | None:
    """'Name – detail' / 'Name: detail' / 'Name, detail' -> (name, detail)."""
    if len(paragraph.split()) > 40:
        return None
    parts = _ENTRY_SEPARATOR.split(paragraph, maxsplit=1)
    if len(parts) != 2 or not _is_name_shaped(_HONORIFIC.sub("", parts[0])):
        return None
    if _SENTENCE_INSIDE.search(parts[1]):
        return None  # "Anita Rao: Thank you. Good evening..." is speech, not a designation
    return parts[0], parts[1]


def _is_detail(paragraph: str) -> bool:
    """A designation or firm line: short, and not a sentence (so not the first speech)."""
    if len(paragraph.split()) > 15:
        return False
    return not re.search(r"[.?!]$", paragraph) or bool(_DETAIL_END_OK.search(paragraph))


def _participant_from_entry(entry: str, role: SpeakerRole) -> Participant | None:
    split = _split_entry(entry.strip())
    if split is None:
        name, detail = entry.strip(), None
    else:
        name, detail = split
    name = _HONORIFIC.sub("", name).strip()
    if not _is_name_shaped(name):
        return None
    if name.isupper():
        name = name.title()  # "SASHIDHAR JAGDISHAN" -> "Sashidhar Jagdishan"
    # For analysts the detail is their firm; for management it is their title.
    organization = (
        detail.split(" – ")[-1].strip() if (detail and role is SpeakerRole.ANALYST) else None
    )
    return Participant(name=name, role=role, organization=organization)


def _find_participant(label: Label, participants: list[Participant]) -> Participant | None:
    for participant in participants:
        key = normalise_name(participant.name)
        if key == label.key or fuzz.token_sort_ratio(key, label.key) >= 90:
            return participant
    return None


# ---------------------------------------------------------------------- turns


def split_turns(paragraphs: list[str], *, company_name: str | None = None) -> SpeakerSplit:
    participants, list_ranges = parse_participants(paragraphs)
    in_list = {i for r in list_ranges for i in r}
    after_lists = list_ranges[0].stop if list_ranges else 0
    candidates = [None if i in in_list else _label_at_start(p) for i, p in enumerate(paragraphs)]
    _find_run_in_headings(paragraphs, candidates, in_list)
    repeated = Counter(c[0].key for c in candidates if c is not None)
    # "<Name>'s opening remarks:" headings: an explicit speaker change, as strong as a label.
    headings: set[int] = set()
    for index, paragraph in enumerate(paragraphs):
        match = None if index in in_list else _REMARKS_HEADING.match(paragraph)
        if match:
            label = _resolve_short_name(match["name"], participants, candidates, paragraphs)
            if label is not None:
                candidates[index] = (label, "")
                headings.add(index)
    announced = _announced_questioners(paragraphs)
    # How often each name appears in the text at all; more often than it is used as a label
    # means someone else mentioned it ("I now hand over to Ms. Anita Rao").
    all_text = normalise_name(" ".join(paragraphs))

    def accepted(index: int) -> bool:
        candidate = candidates[index]
        if candidate is None:
            return False
        label = candidate[0]
        if index in headings:
            return True
        if _is_company(label, company_name):
            return False  # "ICICI Bank Limited" on a title page is not a speaker
        if _role_word(label) or _find_participant(label, participants):
            return True
        if len(label.key.split()) < 2:
            # Single words ("Revenue:") need a role word or the participants list, or the
            # moderator announcing exactly that name ("the line of Chintan from Autonomous").
            return label.key in announced
        if label.organization and _COLON_LABEL.match(paragraphs[index]):
            return True  # "Neha Gupta – Sample Capital: ..." is the classic analyst label
        if repeated[label.key] >= 2 or _matches_any(label.key, announced):
            return True
        return all_text.count(label.key) > repeated[label.key]  # mentioned by someone else

    # The first turn is the first label backed by strong evidence (role word or participant),
    # after any participants list; weaker "repeated name" labels only count after that point.
    start = next(
        (
            i
            for i in range(after_lists, len(paragraphs))
            if candidates[i] is not None
            and (
                i in headings
                or _role_word(candidates[i][0])
                or _find_participant(candidates[i][0], participants)
            )
        ),
        None,
    )
    if start is None:
        start = next((i for i in range(after_lists, len(paragraphs)) if accepted(i)), None)
    if start is None:
        return SpeakerSplit(
            front_matter=[],
            body=paragraphs,
            turns=[
                Turn(
                    speaker=UNKNOWN_SPEAKER, role=SpeakerRole.UNKNOWN, text="\n\n".join(paragraphs)
                )
            ]
            if paragraphs
            else [],
            participants=participants,
        )

    sessions = _sessions_by_paragraph(paragraphs)
    raw_turns: list[tuple[Label, list[str]]] = []
    turn_sessions: list[CallSession] = []
    in_title_page = False  # between a new call's title line and its first speaker
    for index in range(start, len(paragraphs)):
        if index in in_list:
            continue  # e.g. the second call's participants list inside the same PDF
        if sessions[index] != sessions[index - 1] and _session_title(paragraphs[index]):
            in_title_page = True  # the next call's title page: structure, not speech
            # A title page usually starts with the company name line just above the title.
            previous_texts = raw_turns[-1][1] if raw_turns else []
            if len(previous_texts) > 1 and looks_like_title_line(previous_texts[-1]):
                previous_texts.pop()
        candidate = candidates[index]
        if candidate is not None and accepted(index):
            in_title_page = False
            label, rest = candidate
            raw_turns.append((label, [rest] if rest else []))
            turn_sessions.append(sessions[index])
        elif not in_title_page:
            raw_turns[-1][1].append(paragraphs[index])

    turns = [
        turn.model_copy(update={"session": session})
        for turn, session in zip(
            _assign_roles(raw_turns, participants, company_name), turn_sessions, strict=True
        )
    ]
    return SpeakerSplit(
        front_matter=paragraphs[:start],
        body=paragraphs[start:],
        turns=turns,
        participants=participants,
    )


def _find_run_in_headings(
    paragraphs: list[str], candidates: list[tuple[Label, str] | None], in_list: set[int]
) -> None:
    """A heading the PDF ran into its paragraph ("Soumen Ray - Group Chief Financial Officer,
    Bharti Airtel Limited I won't say too much ..." in Bharti Airtel's call): a paragraph that
    starts with, word for word, a "Name – designation" heading standing on its own line
    elsewhere in the transcript is that heading plus text. Fills in `candidates`."""
    standalone = {
        paragraphs[i]: candidate[0]
        for i, candidate in enumerate(candidates)
        if candidate is not None and not candidate[1] and _is_name_dash_detail(paragraphs[i])
    }
    for index, paragraph in enumerate(paragraphs):
        if candidates[index] is not None or index in in_list:
            continue
        for heading, label in standalone.items():
            if paragraph.startswith(heading + " "):
                candidates[index] = (label, paragraph[len(heading) :].strip())
                break


def _resolve_short_name(
    raw: str,
    participants: list[Participant],
    candidates: list[tuple[Label, str] | None],
    paragraphs: list[str],
) -> Label | None:
    """The full name behind a heading's short one ("Mr. Bakhshi" -> "Sandeep Bakhshi"): from the
    participants list, else another speaker label ("Anindya Banerjee:"), else a mention in the
    text ("I now hand the conference over to Mr. Sandeep Bakhshi"), else the short name."""
    short = parse_label(raw)
    if short is None:
        return None
    words = set(short.key.split())
    for participant in participants:
        if words <= set(normalise_name(participant.name).split()):
            return parse_label(participant.name) or short
    for candidate in candidates:
        if candidate is not None and words < set(candidate[0].key.split()):
            return candidate[0]
    # A capitalised name of 2-3 words that contains the short name.
    name = re.escape(short.speaker)
    mention = re.compile(rf"\b((?:[A-Z][a-z]+\s+){{1,2}}{name}|{name}(?:\s+[A-Z][a-z]+){{1,2}})\b")
    for paragraph in paragraphs:
        match = mention.search(paragraph)
        if match:
            return parse_label(match.group(1)) or short
    return short


def _announced_questioners(paragraphs: list[str]) -> dict[str, str | None]:
    """Names (and firms) the moderator announces: 'question is from the line of X from Y'."""
    announced: dict[str, str | None] = {}
    for paragraph in paragraphs:
        for match in _QUESTION_FROM.finditer(paragraph):
            announced.setdefault(normalise_name(match["name"]), _clean_org(match["org"]))
    return announced


def _matches_any(key: str, names: dict[str, str | None]) -> bool:
    return any(name == key or fuzz.token_sort_ratio(name, key) >= 90 for name in names)


def _session_title(paragraph: str) -> CallSession | None:
    """MEDIA_CALL / EARNINGS_CALL if the paragraph is a call's title line, else None.

    Title lines are short and carry no URL: cover letters list both calls with their links
    ("Transcript of the Earnings Call with Analysts https://..."), which are not boundaries.
    """
    if len(paragraph.split()) > _MAX_TITLE_WORDS or re.search(r"https?://|www\.", paragraph):
        return None
    if re.search(r"[.?!]$", paragraph.strip()):
        return None  # a sentence ("Thanks for the earnings call.") is speech, not a title
    if _MEDIA_TITLE.search(paragraph):
        return CallSession.MEDIA_CALL
    if _EARNINGS_TITLE.search(paragraph):
        return CallSession.EARNINGS_CALL
    return None


def _sessions_by_paragraph(paragraphs: list[str]) -> list[CallSession]:
    """The session each paragraph belongs to: that of the latest call title before it.

    Paragraphs before the first title take the first title's session (the title page usually
    comes after a cover letter), and with no title at all everything is UNKNOWN.
    """
    titles = [_session_title(p) for p in paragraphs]
    first = next((t for t in titles if t is not None), CallSession.UNKNOWN)
    sessions: list[CallSession] = []
    current = first
    for title in titles:
        current = title or current
        sessions.append(current)
    return sessions


def _label_at_start(paragraph: str) -> tuple[Label, str] | None:
    """(label, text after the label) if the paragraph starts with a speaker label."""
    match = _COLON_LABEL.match(paragraph)
    if match:
        label = parse_label(match["label"])
        if label:
            return label, match["rest"].strip()
    if looks_like_title_line(paragraph) or _is_name_dash_detail(paragraph):
        label = parse_label(paragraph)  # a name (with designation) alone on its line
        if label:
            return label, ""
    return None


def _is_name_dash_detail(paragraph: str) -> bool:
    """'Shashwat Sharma – Managing Director and CEO (Airtel India), Bharti Airtel Limited':
    a short line with a dash after the name and no sentence in it."""
    return (
        len(paragraph.split()) <= 30
        and bool(re.search(r"\s[–—-]\s", paragraph))
        and not _SENTENCE_INSIDE.search(paragraph)
        and not re.search(r"[.?!]$", paragraph)
    )


def _assign_roles(
    raw_turns: list[tuple[Label, list[str]]],
    participants: list[Participant],
    company_name: str | None,
) -> list[Turn]:
    # Questioners announced in the call ("question is from X from Y"), and when Q&A begins.
    announced: dict[str, str | None] = {}
    first_question_turn: int | None = None
    for index, (_, texts) in enumerate(raw_turns):
        for match in _QUESTION_FROM.finditer(" ".join(texts)):
            announced.setdefault(normalise_name(match["name"]), _clean_org(match["org"]))
            if first_question_turn is None:
                first_question_turn = index

    first_turn_of: dict[str, int] = {}
    for index, (label, _) in enumerate(raw_turns):
        first_turn_of.setdefault(label.key, index)
    # The opening remarks ("We have with us today Mr. K Krithivasan, CEO, ...") name the
    # management team; analysts are only named once Q&A starts.
    opening_end = first_question_turn if first_question_turn is not None else 0
    opening_text = normalise_name(" ".join(" ".join(t) for _, t in raw_turns[:opening_end]))

    turns = []
    for label, texts in raw_turns:
        role, organization = _role_for(
            label, participants, announced, first_turn_of, first_question_turn, company_name
        )
        if (
            role is SpeakerRole.UNKNOWN
            and len(label.key.split()) >= 2
            and label.key in opening_text
        ):
            role = SpeakerRole.MANAGEMENT
        turns.append(
            Turn(
                speaker=label.speaker, role=role, organization=organization, text="\n\n".join(texts)
            )
        )
    return turns


def _clean_org(org: str | None) -> str | None:
    """'Fort Capital. Please go ahead' -> 'Fort Capital'."""
    if not org:
        return None
    org = re.split(r"\.\s|,|\s+please\b", org, maxsplit=1, flags=re.I)[0]
    return org.rstrip(".").strip() or None


def _role_for(
    label: Label,
    participants: list[Participant],
    announced: dict[str, str | None],
    first_turn_of: dict[str, int],
    first_question_turn: int | None,
    company_name: str | None,
) -> tuple[SpeakerRole, str | None]:
    role = _role_word(label)
    if role:
        return role, None
    participant = _find_participant(label, participants)
    if participant:
        if participant.role is SpeakerRole.MANAGEMENT:
            return SpeakerRole.MANAGEMENT, None  # the dash part is their job title, not a firm
        return participant.role, participant.organization or label.organization
    if label.organization:
        if (
            company_name
            and fuzz.partial_ratio(label.organization.lower(), company_name.lower()) >= 85
        ):
            return SpeakerRole.MANAGEMENT, None
        return SpeakerRole.ANALYST, label.organization
    for name, organization in announced.items():
        if name == label.key or fuzz.token_sort_ratio(name, label.key) >= 90:
            return SpeakerRole.ANALYST, organization
    if first_question_turn is not None and first_turn_of[label.key] < first_question_turn:
        return SpeakerRole.MANAGEMENT, None  # spoke in the opening remarks, before any question
    return SpeakerRole.UNKNOWN, None
