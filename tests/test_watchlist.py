from pathlib import Path

import pytest

from concalliq.watchlist import WatchlistError, load_watchlist

REPO_WATCHLIST = Path(__file__).resolve().parents[1] / "config" / "watchlist.yaml"

VALID_ENTRY = """
  - name: Infosys Ltd
    nse_symbol: INFY
    bse_scrip_code: "500209"
    isin: INE009A01021
    sector: IT Services
"""


def write(tmp_path: Path, content: str) -> Path:
    path = tmp_path / "watchlist.yaml"
    path.write_text(content)
    return path


def test_shipped_watchlist_loads() -> None:
    companies = load_watchlist(REPO_WATCHLIST)

    assert len(companies) == 8
    symbols = {c.nse_symbol for c in companies}
    assert symbols == {
        "HDFCBANK",
        "ICICIBANK",
        "INFY",
        "TCS",
        "MARUTI",
        "SUNPHARMA",
        "LT",
        "BHARTIARTL",
    }
    assert all(c.isin and c.bse_scrip_code and c.sector for c in companies)
    assert len({c.sector for c in companies}) >= 5  # spread across sectors


def test_valid_file_is_parsed_and_normalised(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        """
companies:
  - name: Infosys Ltd
    nse_symbol: " infy "
    bse_scrip_code: 500209
    isin: ine009a01021
    sector: IT Services
""",
    )

    [company] = load_watchlist(path)

    assert company.nse_symbol == "INFY"
    assert company.bse_scrip_code == "500209"  # unquoted YAML int becomes a string
    assert company.isin == "INE009A01021"
    assert company.id is None  # not saved yet


def test_company_listed_on_only_one_exchange_is_fine(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        """
companies:
  - name: BSE-only Co
    bse_scrip_code: "500209"
    isin: INE009A01021
    sector: Misc
""",
    )
    [company] = load_watchlist(path)
    assert company.nse_symbol is None


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(WatchlistError, match="not found"):
        load_watchlist(tmp_path / "nope.yaml")


def test_invalid_yaml_syntax(tmp_path: Path) -> None:
    path = write(tmp_path, "companies:\n  - name: [unclosed\n")
    with pytest.raises(WatchlistError, match="not valid YAML"):
        load_watchlist(path)


@pytest.mark.parametrize(
    "content",
    [
        "",  # empty file -> None
        "- just a list\n",
        "companies: INFY\n",
        "other_key: []\n",
    ],
)
def test_wrong_top_level_shape(tmp_path: Path, content: str) -> None:
    with pytest.raises(WatchlistError, match="'companies:' list"):
        load_watchlist(write(tmp_path, content))


def test_empty_company_list(tmp_path: Path) -> None:
    with pytest.raises(WatchlistError, match="empty"):
        load_watchlist(write(tmp_path, "companies: []\n"))


def test_entry_that_is_not_a_mapping(tmp_path: Path) -> None:
    with pytest.raises(WatchlistError, match="#0 must be a mapping"):
        load_watchlist(write(tmp_path, "companies:\n  - INFY\n"))


@pytest.mark.parametrize(
    ("bad_line", "replacement", "error_fragment"),
    [
        ("isin: INE009A01021", "isin: INE009A01022", "check digit"),
        ("isin: INE009A01021", "isin: INE009", "ISIN"),
        ('bse_scrip_code: "500209"', 'bse_scrip_code: "5002"', "6 digits"),
        ("sector: IT Services", "", "sector"),
        ("sector: IT Services", "sector: IT\n    ceo: someone", "ceo"),  # unknown key
    ],
)
def test_invalid_entry_names_the_company(
    tmp_path: Path, bad_line: str, replacement: str, error_fragment: str
) -> None:
    content = "companies:" + VALID_ENTRY.replace(bad_line, replacement)
    with pytest.raises(WatchlistError, match="Infosys Ltd") as exc_info:
        load_watchlist(write(tmp_path, content))
    assert error_fragment in str(exc_info.value)


def test_entry_without_any_exchange_code(tmp_path: Path) -> None:
    content = "companies:" + VALID_ENTRY.replace("nse_symbol: INFY", "").replace(
        'bse_scrip_code: "500209"', ""
    )
    with pytest.raises(WatchlistError, match="at least one of"):
        load_watchlist(write(tmp_path, content))


def test_duplicate_companies_are_rejected(tmp_path: Path) -> None:
    content = "companies:" + VALID_ENTRY + VALID_ENTRY
    with pytest.raises(WatchlistError, match="duplicate isin"):
        load_watchlist(write(tmp_path, content))


def test_duplicate_symbol_with_different_isin_is_rejected(tmp_path: Path) -> None:
    second = VALID_ENTRY.replace("INE009A01021", "INE467B01029").replace('"500209"', '"532540"')
    with pytest.raises(WatchlistError, match="duplicate nse_symbol 'INFY'"):
        load_watchlist(write(tmp_path, "companies:" + VALID_ENTRY + second))
