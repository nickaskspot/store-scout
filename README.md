# store-scout

**Demo (90 s):** https://drive.google.com/file/d/1_vJDlNsGYx7qsCJPwSmGfDFcT8lC247G/view

Built at the Codex for GTM Engineering Hackathon, Warsaw, 19 Dec 2026.

## The GTM workflow

**Who needs it.** SDRs and outbound teams that sell to online stores. We sell an AI chat agent to EU e-commerce stores (AskSpot), so before any cold campaign we must know two things about every store: which platform it runs on, and whether it already has a website chat, and which one. The email copy depends on it.

**What we do today.** Apollo's technology data was wrong about half the time when we checked it, so we stopped using it. Instead, an AI agent (Claude Haiku) opens every store in a real Chrome tab and runs a probe script. Measured in our pipeline: about 30 seconds and about 70,000 tokens per store, 4 agents in parallel. 1,000 stores take about 2 hours of agent time.

**What works now.** `python store_scout.py stores.csv` reads a CSV of domains and writes `results.csv`, ready to import into Instantly: platform, chat vendor, a lead score and a personalized first line. No browser and no AI tokens: it downloads each homepage plus its Google Tag Manager containers and matches them against the signatures in `signatures.json`. Pages it cannot read (bot protection, errors) are marked `could not check` and never get a made-up "no chat" line; those go to the browser agent.

## Business impact

Measured on a holdout set of 100 stores that our agents had checked by hand and that we never tuned on (`test_stores_100_b.csv`, run `python evaluate.py test_stores_100_b.csv --no-scan` to reproduce the summary from saved results):

| Metric | Result |
|---|---|
| Pages it could read | 79 / 100 |
| Correct chat result on readable pages | 72 / 79 (91.1%) |
| Precision when it names a chat vendor | 43 / 45 (95.6%) |
| Precision of "no chat found" | 29 / 34 (85.3%) |
| Speed (demo run, measured) | 20 stores in 20 s, about 1 s per store |
| AI tokens | 0 |

Estimated for a 1,000-store list (from the numbers above): about 17 minutes instead of about 2 hours, and the browser agent only runs on the ~21% of stores the script cannot read, which cuts its token use by roughly 80% (about 55M of ~70M tokens).

## How we built it

- **Codex** wrote the CLI, the signature matching, the scoring, the retry and rate-limit logic, the unit tests (19) and the evaluation harness, from plain-language prompts.
- **Original part:** the ground truth. We used stores our own browser agents had already checked, tuned on one set of 100 (`test_stores_100.csv`) and report results on a second, unseen set of 100. The idea of scanning the GTM container comes from our internal browser probe (not included in this repo).
- **Bugs found by testing:** HTTP 429 rate limits from Shopify (fixed with 1-2 s pauses and a deferred retry), Brotli-encoded pages read as garbage (fixed), a PrestaShop signature firing on Shopify pages (fixed), a too-generic LiveChat signature (fixed).

**What survives a restart and how to trace it.** Every domain is appended to `run_log.jsonl` with a timestamp, HTTP status, which signatures matched and where (`html` or `gtm`), and why the lead got its score. Re-running the same command skips domains already in the log, so an interrupted run continues where it stopped.

**Missing before deployment.** A headless-browser fallback for chats injected only by JavaScript (most of the remaining misses, e.g. Intercom); a path for bot-protected sites; pushing results straight to Instantly via its API; signature upkeep as vendors change their scripts.

**Data.** Only public store homepages. No customer data, passwords or API keys.

A small Python CLI that checks e-commerce homepages for platform and chat-widget signatures, scores leads, and writes an Instantly-ready CSV plus an append-only JSONL run log.

## Requirements

- Python 3.10 or newer
- `requests` (installed from `requirements.txt`)

## Run on Windows

From Command Prompt or PowerShell in this folder:

```powershell
python -m pip install -r requirements.txt
python store_scout.py sample_input.csv
```

The command writes `results.csv` and appends to `run_log.jsonl`. Provide a different CSV with a `domain` header as the first argument. It scans the page and up to two referenced Google Tag Manager containers for chat signatures. When multiple chat vendors match, script `src` URL matches are preferred and every match is logged with its source (`html` or `gtm`). Optional paths:

```powershell
python store_scout.py prospects.csv --output results.csv --log run_log.jsonl --config config.json
```

Homepage requests run concurrently (4 workers by default) with a 1-2 second random pause before each request. Each worker reuses its own `requests.Session` and sends browser-like `Accept`, `Accept-Language`, `Accept-Encoding`, and `User-Agent` headers. HTTP 503 responses are retried up to twice, waiting 5 then 15 seconds unless the server supplies `Retry-After`. HTTP 429 domains are collected and retried once after a 60-second end-of-run pause. HTTP errors, network failures, and detected bot blocks produce `chat_vendor=could not check`, an empty score, and an empty first line. Unknown platforms are omitted from generated first lines.

To install the `store-scout` command itself, run `python -m pip install -e .`; then use `store-scout sample_input.csv`.

To retry a domain, remove its line from `run_log.jsonl` (or use a new log path). Previously logged domains are skipped; their saved result is included in the output CSV. The log records the UTC timestamp, response status, matched signatures, score explanation, and result. Requests use a 15 second timeout, follow redirects, and send a browser-like User-Agent.

## Scoring and personalization

Edit `config.json` to adjust the base score, platform points, chat points, basic chat list, and first-line templates. All detection signatures are in `signatures.json`; platform selection uses each signal's optional strength to resolve conflicting matches. Scores are clamped to 0-100. These are heuristic signals from public homepage HTML, not proof of a site's complete technology stack.

## Use it for your own ICP

Add categories and vendor patterns to the categories object in signatures.json. Patterns are case-insensitive regular expressions, and custom categories are scanned and written to the run log without Python changes. For example, add a reviews category with Judge.me patterns to find review tools, or add payments and email marketing categories for your own stack signals. Add pattern and strength fields when platform signals need priority weights.

## Tests

```powershell
python -m unittest discover -s tests -v
```

The sample input contains ten public storefront domains. Network availability and each site's markup may affect scan results.

## Evaluate chat detection

With `test_stores_100.csv` in the folder, run:

```powershell
python evaluate.py
```

Pass another labeled CSV as the first argument to evaluate a holdout set. Evaluation performs a fresh scan with four workers by default, writes `evaluation_results.csv` and `evaluation_run_log.jsonl`, and prints accuracy, vendor precision, `none found` precision, coverage, per-vendor recall, false no-chat/vendor counts, mismatch examples, and total run time. To retry just the domains currently marked `none found` in the output CSV and reuse all other results, add `--retry-none`.

