# store-scout

A small Python CLI that scans e-commerce homepages for platform and chat-widget signatures, scores leads using editable rules, and writes an Instantly-friendly CSV plus an append-only JSONL run log.

## Requirements

- Python 3.10 or newer
- `requests` (installed from `requirements.txt`)

## Run on Windows

From Command Prompt or PowerShell in this folder:

```powershell
python -m pip install -r requirements.txt
python store_scout.py sample_input.csv
```

The command writes `results.csv` and appends to `run_log.jsonl`. Provide a different CSV with a `domain` header as the first argument. When multiple chat vendors match, script `src` URL matches are preferred and all matches are recorded in the log. Optional paths:

```powershell
python store_scout.py prospects.csv --output results.csv --log run_log.jsonl --config config.json
```

Homepage requests run concurrently (4 workers by default) with a 1–2 second random pause before each request. Each worker reuses its own `requests.Session` and sends browser-like `Accept`, `Accept-Language`, `Accept-Encoding`, and `User-Agent` headers. HTTP 503 responses are retried up to twice, waiting 5 then 15 seconds unless the server supplies `Retry-After`. HTTP 429 domains are collected and retried once after a 60-second end-of-run pause. HTTP errors, network failures, and detected bot blocks produce `chat_vendor=could not check`, an empty score, and an empty first line. Unknown platforms are omitted from generated first lines.

To install the `store-scout` command itself, run `python -m pip install -e .`; then use `store-scout sample_input.csv`.

To retry a domain, remove its line from `run_log.jsonl` (or use a new log path). Previously logged domains are skipped; their saved result is included in the output CSV. The log records the UTC timestamp, response status, matched signatures, score explanation, and result. Requests use a 15 second timeout, follow redirects, and send a browser-like User-Agent.

## Scoring and personalization

Edit `config.json` to adjust the base score, platform points, chat points, basic chat list, and first-line templates. Platform and chat detections use signature lists in `store_scout.py`; the first matching vendor is reported and all matches are recorded in the log. Scores are clamped to 0–100. These are heuristic signals from public homepage HTML, not proof of a site's complete technology stack.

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
