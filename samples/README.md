# Sample outputs

Real output of the pipeline: the latest earnings call of every watchlist company that filed a
transcript PDF on NSE/BSE. Generated from the database by `make samples`
(`scripts/make_samples.py`). Each folder holds:

| File | What it is |
|---|---|
| `transcript.pdf` | the PDF as downloaded from the exchange (`source_url.txt` if over 5 MB) |
| `transcript.txt` | the cleaned text the summary was built from, and checked against |
| `summary.json` | the summary in the assignment's schema, with evidence quotes per item |
| `summary.md` | the same summary as Markdown, as served by `GET /api/summaries/{id}/markdown` |

| Company | Sector | Quarter | Call date | Model | Kept / flagged / dropped | Files |
|---|---|---|---|---|---|---|
| Bharti Airtel Ltd | Telecom | Q2 FY27 | 2026-11-06 | gemini-3.6-flash | 41 / 9 / 1 | [md](BHARTIARTL/summary.md) · [json](BHARTIARTL/summary.json) · [text](BHARTIARTL/transcript.txt) · [pdf](BHARTIARTL/transcript.pdf) |
| HDFC Bank Ltd | Banking | Q2 FY27 | 2026-10-17 | gemini-3.6-flash | 29 / 7 / 7 | [md](HDFCBANK/summary.md) · [json](HDFCBANK/summary.json) · [text](HDFCBANK/transcript.txt) · [pdf](HDFCBANK/transcript.pdf) |
| ICICI Bank Ltd | Banking | Q2 FY27 | 2026-10-17 | gemini-3.6-flash | 38 / 4 / 1 | [md](ICICIBANK/summary.md) · [json](ICICIBANK/summary.json) · [text](ICICIBANK/transcript.txt) · [pdf](ICICIBANK/transcript.pdf) |
| Infosys Ltd | IT Services | Q2 FY27 | 2026-10-23 | gemini-3.6-flash | 45 / 11 / 1 | [md](INFY/summary.md) · [json](INFY/summary.json) · [text](INFY/transcript.txt) · [pdf](INFY/transcript.pdf) |
| Sun Pharmaceutical Industries Ltd | Pharmaceuticals | Q2 FY27 | 2026-10-30 | gemini-3.6-flash | 39 / 2 / 2 | [md](SUNPHARMA/summary.md) · [json](SUNPHARMA/summary.json) · [text](SUNPHARMA/transcript.txt) · [pdf](SUNPHARMA/transcript.pdf) |
| Tata Consultancy Services Ltd | IT Services | Q2 FY27 | 2026-10-08 | gemini-3.6-flash | 37 / 7 / 1 | [md](TCS/summary.md) · [json](TCS/summary.json) · [text](TCS/transcript.txt) · [pdf](TCS/transcript.pdf) |

**Kept / flagged / dropped** is the result of the grounding check, which runs in code, not in
the LLM. Every item must carry verbatim quotes that are found in `transcript.txt`, and every
number in the item's own words must appear in those quotes; a fact (key metric, guidance,
management commentary) also needs a quote from someone other than a questioner. Otherwise the
item is **dropped**. A kept item is **flagged** (⚠ with the reason, in the Markdown and the UI)
when its paraphrase uses a key term, or its metric/segment name a word, that its quotes don't
contain, when a quote matched only approximately, or when the speaker differs. Flagged items
are counted in kept.

**Models.** Only summaries written by a full Flash model (gemini-3.6-flash, gemini-3.8-flash)
are used here, never the lite fallback. The model that answered each call is in the footer of
every `summary.md` and in `meta.calls`. Prompt version: v3.

**Not here:**
- Larsen & Toubro Ltd: skipped, transcript only on company website: https://investors.larsentoubro.com/Transcripts-Archives.aspx (https://investors.larsentoubro.com/Transcripts-Archives.aspx: HTML page with no transcript PDF link(s) for Q2 FY27 / October 2026 (0 same-site PDF links in its HTML))
- Maruti Suzuki India Ltd: skipped, transcript only on company website: https://www.marutisuzuki.com/corporate/investors/company-reports (https://www.marutisuzuki.com/corporate/investors/company-reports: HTML page with no transcript PDF link(s) for Q2 FY27 / October 2026 (0 same-site PDF links in its HTML); https://www.marutisuzuki.com/corporate/investors/company-updates: HTML page with no transcript PDF link(s) for Q2 FY27 / October 2026 (0 same-site PDF links in its HTML))
