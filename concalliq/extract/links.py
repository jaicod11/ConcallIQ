"""Find links in a cover letter that may lead to the real transcript.

Some companies file only a one-page letter on the exchanges ("the transcript has been uploaded
on the Company's website at the below link"). We collect the letter's URLs, from both clickable
link annotations and plain text, because they can differ: Maruti's clickable link points to
".../company-reports" while the visible text says ".../company-updates".

A link is a transcript candidate if the URL or the text around it mentions a transcript / call,
or if it is a PDF on a domain the letter itself names (its letterhead website or email).
Exchange and regulator sites are never candidates: we already have their copy.
"""

import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import pymupdf

_URL_IN_TEXT = re.compile(r"(?:https?://|www\.)[^\s<>\"'()]+", re.I)
_EMAIL_DOMAIN = re.compile(r"@([a-z0-9.-]+\.[a-z]{2,})", re.I)
_TRANSCRIPT_WORDS = re.compile(
    r"transcript|earnings[\s_-]*call|conference[\s_-]*call|concall", re.I
)
_NOT_COMPANY_HOSTS = ("bseindia.com", "nseindia.com", "nseindia.in", "sebi.gov.in")
# Text before/after a link that is considered "nearby" (cover letters say "... at the below link:").
_CONTEXT_CHARS = 250


@dataclass(frozen=True)
class Link:
    url: str
    context: str  # text around the link


def find_links(pdf_path: Path) -> list[Link]:
    """All http(s) links in the PDF, clickable ones first, without duplicates."""
    found: dict[str, Link] = {}
    with pymupdf.open(pdf_path) as document:
        for page in document:
            text = page.get_text()
            for item in page.get_links():
                uri = item.get("uri")
                if uri and uri.lower().startswith(("http://", "https://")):
                    area = item["from"] + (-300, -60, 300, 60)  # grow the link's box
                    context = " ".join(page.get_textbox(area).split())
                    found.setdefault(_clean_url(uri), Link(_clean_url(uri), context))
            for match in _URL_IN_TEXT.finditer(text):
                url = _clean_url(match.group())
                if not url.lower().startswith("http"):
                    url = "https://" + url  # "www.example.com"
                start = max(0, match.start() - _CONTEXT_CHARS)
                context = " ".join(text[start : match.end() + 80].split())
                found.setdefault(url, Link(url, context))
    return list(found.values())


def transcript_candidates(links: list[Link], letter_text: str) -> list[Link]:
    """Links that may lead to the transcript, PDFs first."""
    own_domains = _company_domains(links, letter_text)
    candidates = []
    for link in links:
        host = (urlparse(link.url).hostname or "").lower()
        if not host or _is_exchange(host):
            continue
        mentions_transcript = bool(
            _TRANSCRIPT_WORDS.search(link.url) or _TRANSCRIPT_WORDS.search(link.context)
        )
        own_pdf = _is_pdf_url(link.url) and any(_same_site(host, d) for d in own_domains)
        if mentions_transcript or own_pdf:
            candidates.append(link)
    return sorted(candidates, key=lambda link: not _is_pdf_url(link.url))


def _company_domains(links: list[Link], letter_text: str) -> set[str]:
    """Domains the letter names as its own: its email addresses and its website (non-PDF)
    links. A PDF link alone doesn't make its host "the company's" domain."""
    hosts = {
        (urlparse(link.url).hostname or "").lower() for link in links if not _is_pdf_url(link.url)
    }
    hosts |= {domain.lower() for domain in _EMAIL_DOMAIN.findall(letter_text)}
    return {_registrable(host) for host in hosts if host and not _is_exchange(host)}


def _registrable(host: str) -> str:
    """'investors.larsentoubro.com' -> 'larsentoubro.com' (good enough for .com/.in/.co.in)."""
    parts = host.removeprefix("www.").split(".")
    keep = 3 if len(parts) >= 3 and parts[-2] in {"co", "com", "net", "org"} else 2
    return ".".join(parts[-keep:])


def _same_site(host: str, domain: str) -> bool:
    return _registrable(host) == domain


def _is_exchange(host: str) -> bool:
    return any(host == h or host.endswith("." + h) for h in _NOT_COMPANY_HOSTS)


def _is_pdf_url(url: str) -> bool:
    return urlparse(url).path.lower().endswith(".pdf")


def _clean_url(url: str) -> str:
    return url.strip().rstrip(".,;:)]'\"")
