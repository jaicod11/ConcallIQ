# Sample outputs

Real output of the pipeline for the Q2 FY27 earnings calls of the six watchlist companies that
filed a transcript PDF on NSE/BSE. Each folder holds:

| File | What it is |
|---|---|
| `transcript.pdf` | the PDF as downloaded from the exchange |
| `transcript.txt` | the cleaned text the summary was built from (and checked against) |
| `summary.json` | the summary in the assignment's schema, with evidence quotes per item |
| `summary.md` | the same summary as Markdown, as served by `GET /api/summaries/{id}/markdown` |

| Company | Sector | Quarter | Call date | Model | Kept / flagged / dropped | Files |
|---|---|---|---|---|---|---|
| Bharti Airtel Ltd | Telecom | Q2 FY27 | 2026-11-06 | gemini-3.6-flash | 41 / 9 / 1 | [md](BHARTIARTL/summary.md) · [json](BHARTIARTL/summary.json) · [text](BHARTIARTL/transcript.txt) · [pdf](BHARTIARTL/transcript.pdf) |
| HDFC Bank Ltd | Banking | Q2 FY27 | 2026-10-17 | gemini-3.6-flash | 33 / 8 / 3 | [md](HDFCBANK/summary.md) · [json](HDFCBANK/summary.json) · [text](HDFCBANK/transcript.txt) · [pdf](HDFCBANK/transcript.pdf) |
| ICICI Bank Ltd | Banking | Q2 FY27 | 2026-10-17 | gemini-3.6-flash | 38 / 4 / 1 | [md](ICICIBANK/summary.md) · [json](ICICIBANK/summary.json) · [text](ICICIBANK/transcript.txt) · [pdf](ICICIBANK/transcript.pdf) |
| Infosys Ltd | IT Services | Q2 FY27 | 2026-10-23 | gemini-3.6-flash | 45 / 11 / 1 | [md](INFY/summary.md) · [json](INFY/summary.json) · [text](INFY/transcript.txt) · [pdf](INFY/transcript.pdf) |
| Sun Pharmaceutical Industries Ltd | Pharmaceuticals | Q2 FY27 | 2026-10-30 | gemini-3.6-flash | 39 / 2 / 2 | [md](SUNPHARMA/summary.md) · [json](SUNPHARMA/summary.json) · [text](SUNPHARMA/transcript.txt) · [pdf](SUNPHARMA/transcript.pdf) |
| Tata Consultancy Services Ltd | IT Services | Q2 FY27 | 2026-10-08 | gemini-3.6-flash | 37 / 7 / 1 | [md](TCS/summary.md) · [json](TCS/summary.json) · [text](TCS/transcript.txt) · [pdf](TCS/transcript.pdf) |

**Kept / flagged / dropped** is the result of the grounding check, which runs in code, not in
the LLM. Every item must carry verbatim quotes that are found in `transcript.txt`, and every
number in the item's own words must appear in those quotes; otherwise the item is **dropped**.
A kept item is **flagged** (⚠ with the reason, in the Markdown and the UI) when its paraphrase
uses a key term, or its metric/segment name uses a word, that its quotes don't contain, when the
quote matched only approximately, or when the speaker differs. Flagged counts are part of kept.

**Model.** All six were written by gemini-3.6-flash, the full Flash model in the fallback
chain (`gemini-3.8-flash` → `gemini-3.6-flash` → `gemini-3.5-flash-lite`). The primary,
gemini-3.8-flash, answered every request on 27 Nov 2026 with 503/504 (overloaded). The pipeline
records the model per call (footer of each `summary.md`, `meta.calls` in the JSON) and keeps an
upgrade to gemini-3.8-flash queued for the next free-tier quota reset. Lite summaries are never
used as samples. All six used prompt version v3.

**Not here:** Maruti Suzuki and Larsen & Toubro. Their exchange filings are cover letters that
link to an HTML page on the company website instead of a transcript PDF; the pipeline records
them as SKIPPED "transcript only on company website: <url>" and does not crawl websites.
