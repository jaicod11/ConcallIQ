"""Load and validate the watchlist YAML (the companies ConcallIQ monitors)."""

from pathlib import Path

import yaml
from pydantic import ValidationError

from concalliq.models import Company


class WatchlistError(ValueError):
    """The watchlist file is missing or invalid. The message says which entry and why."""


def load_watchlist(path: Path) -> list[Company]:
    """Parse `path` into companies, failing fast with a readable error on any problem.

    WHY fail fast: the service runs unattended. A silently-dropped company would just never get
    summaries, which is much harder to notice than a startup error.
    """
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise WatchlistError(f"watchlist not found: {path}") from exc
    except yaml.YAMLError as exc:
        raise WatchlistError(f"watchlist {path} is not valid YAML: {exc}") from exc

    if not isinstance(raw, dict) or not isinstance(raw.get("companies"), list):
        raise WatchlistError(f"watchlist {path} must be a mapping with a 'companies:' list")
    if not raw["companies"]:
        raise WatchlistError(f"watchlist {path} has an empty 'companies:' list")

    companies: list[Company] = []
    for index, entry in enumerate(raw["companies"]):
        if not isinstance(entry, dict):
            raise WatchlistError(f"watchlist entry #{index} must be a mapping, got {entry!r}")
        try:
            companies.append(Company.model_validate(entry))
        except ValidationError as exc:
            label = entry.get("name", f"#{index}")
            raise WatchlistError(f"watchlist entry {label!r} is invalid:\n{exc}") from exc

    _reject_duplicates(companies)
    return companies


def _reject_duplicates(companies: list[Company]) -> None:
    """Two entries with the same ISIN/symbol/scrip code would double-process every filing."""
    for field in ("isin", "nse_symbol", "bse_scrip_code"):
        seen: set[str] = set()
        for company in companies:
            value = getattr(company, field)
            if value is None:
                continue
            if value in seen:
                raise WatchlistError(f"duplicate {field} {value!r} in watchlist ({company.name})")
            seen.add(value)
