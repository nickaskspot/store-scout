"""Scan ecommerce storefronts for platform and chat software signals."""

from __future__ import annotations

import argparse
import csv
import email.utils
import json
import re
import random
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
import time
from urllib.parse import urlparse

import requests

ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = ROOT / "config.json"
DEFAULT_SIGNATURES = ROOT / "signatures.json"
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
BROWSER_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    # This runtime has no Brotli decoder; advertise only encodings Requests can decode.
    "Accept-Encoding": "gzip, deflate",
    "Upgrade-Insecure-Requests": "1",
}
_thread_state = threading.local()

def load_signatures(path: Path = DEFAULT_SIGNATURES) -> dict:
    """Load vendor signatures by category from an editable JSON file."""
    data = json.loads(path.read_text(encoding="utf-8"))
    categories = data.get("categories")
    if not isinstance(categories, dict):
        raise ValueError('signatures.json must contain a "categories" object.')
    return categories


SIGNATURES = load_signatures()


def pattern_specs(definition) -> list[tuple[str, float]]:
    """Accept plain regex strings or {pattern, strength} entries."""
    specs = []
    if isinstance(definition, str):
        return [(definition, 1)]
    if isinstance(definition, list):
        for item in definition:
            if isinstance(item, str):
                specs.append((item, 1))
            elif isinstance(item, dict) and isinstance(item.get("pattern"), str):
                specs.append((item["pattern"], float(item.get("strength", 1))))
    return specs


def matched_patterns(text: str, signatures: dict[str, object]) -> dict[str, list[str]]:
    """Return each label and its specific matched regex signatures."""
    found = {}
    for label, definition in signatures.items():
        matched = [pattern for pattern, _strength in pattern_specs(definition)
                   if re.search(pattern, text, re.IGNORECASE)]
        if matched:
            found[label] = matched
    return found


def detect_signatures(text: str, signatures: dict[str, object]) -> list[str]:
    """Return all matching signature labels in configured order."""
    return list(matched_patterns(text, signatures))


def match_categories(text: str, signatures: dict) -> dict[str, dict[str, list[str]]]:
    """Scan every configured category, including categories added by users."""
    return {category: hits for category, vendors in signatures.items()
            if (hits := matched_patterns(text, vendors))}


def merge_category_matches(*matches: dict[str, dict[str, list[str]]]) -> dict[str, dict[str, list[str]]]:
    merged: dict[str, dict[str, list[str]]] = {}
    for source in matches:
        for category, vendors in source.items():
            category_hits = merged.setdefault(category, {})
            for vendor, patterns in vendors.items():
                bucket = category_hits.setdefault(vendor, [])
                bucket.extend(pattern for pattern in patterns if pattern not in bucket)
    return merged


def select_platform(html: str, platform_signatures: dict) -> tuple[str, list[str]]:
    details = matched_patterns(html, platform_signatures)
    if not details:
        return "other/unknown", []
    strengths = {
        vendor: max((strength for pattern, strength in pattern_specs(platform_signatures[vendor])
                     if pattern in matched), default=1)
        for vendor, matched in details.items()
    }
    selected = max(details, key=lambda vendor: strengths[vendor])
    return selected, list(details)


def detect_platform(html: str, signatures: dict | None = None) -> tuple[str, list[str]]:
    categories = signatures or SIGNATURES
    return select_platform(html, categories.get("platform", {}))


def matched_script_srcs(html: str, chat_signatures: dict | None = None) -> dict[str, list[str]]:
    """Return vendors whose signatures appear in a script's src URL, with those URLs."""
    chat_signatures = chat_signatures or SIGNATURES.get("chat", {})
    srcs = [next(group for group in match.groups() if group is not None)
            for match in re.finditer(r"<script\b[^>]*\bsrc\s*=\s*(?:\"([^\"]+)\"|'([^']+)')",
                                     html, re.IGNORECASE)]
    found: dict[str, list[str]] = {}
    for label, definition in chat_signatures.items():
        patterns = [pattern for pattern, _strength in pattern_specs(definition)]
        urls = [src for src in srcs if any(re.search(pattern, src, re.IGNORECASE) for pattern in patterns)]
        if urls:
            found[label] = urls
    return found


def detect_chat(html: str, signatures: dict | None = None) -> tuple[str, list[str]]:
    categories = signatures or SIGNATURES
    chat_signatures = categories.get("chat", {})
    matches = detect_signatures(html, chat_signatures)
    script_matches = list(matched_script_srcs(html, chat_signatures))
    selected = script_matches[0] if script_matches else (matches[0] if matches else "none found")
    return selected, matches


def retry_after_seconds(response: requests.Response, retry_index: int) -> float:
    """Use Retry-After when valid; otherwise use the 5s, then 15s backoff."""
    value = response.headers.get("Retry-After", "").strip()
    if value:
        try:
            return max(0.0, float(value))
        except ValueError:
            try:
                retry_time = email.utils.parsedate_to_datetime(value)
                if retry_time.tzinfo is None:
                    retry_time = retry_time.replace(tzinfo=timezone.utc)
                return max(0.0, (retry_time - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                pass
    return (5.0, 15.0)[min(retry_index, 1)]


def worker_session() -> requests.Session:
    """Get a persistent requests session owned by the current worker thread."""
    session = getattr(_thread_state, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update(BROWSER_HEADERS)
        _thread_state.session = session
    return session


def fetch_homepage(url: str, timeout: int = 15, max_503_retries: int = 2) -> requests.Response:
    """Fetch politely; defer 429 handling to the end-of-run retry batch."""
    session = worker_session()
    retry_index = 0
    for retry_index in range(max_503_retries + 1):
        time.sleep(random.uniform(1.0, 2.0))
        response = session.get(url, timeout=timeout, allow_redirects=True)
        if response.status_code == 429:
            return response
        if response.status_code != 503 or retry_index >= max_503_retries:
            return response
        time.sleep(retry_after_seconds(response, retry_index))
    raise AssertionError("unreachable")


def extract_gtm_ids(html: str, limit: int = 2) -> list[str]:
    """Find unique Google Tag Manager container IDs referenced by the HTML."""
    ids = re.findall(r"\bGTM-[A-Z0-9]{4,9}\b", html, re.IGNORECASE)
    return list(dict.fromkeys(value.upper() for value in ids))[:limit]


def fetch_gtm_scripts(html: str) -> tuple[dict[str, str], list[dict], bool]:
    """Fetch referenced GTM containers; return source text, fetch log, and 429 flag."""
    sources: dict[str, str] = {}
    fetch_log: list[dict] = []
    deferred_429 = False
    for container_id in extract_gtm_ids(html):
        url = f"https://www.googletagmanager.com/gtm.js?id={container_id}"
        try:
            response = fetch_homepage(url, timeout=15, max_503_retries=2)
            fetch_log.append({"id": container_id, "url": url, "http_status": response.status_code})
            if response.status_code == 429:
                deferred_429 = True
            elif response.ok:
                sources[container_id] = response.text
        except requests.RequestException as exc:
            fetch_log.append({"id": container_id, "url": url, "error": type(exc).__name__})
    return sources, fetch_log, deferred_429


def score_lead(platform: str, chat: str, config: dict) -> tuple[int, list[str]]:
    scoring = config["scoring"]
    reasons: list[str] = []
    score = scoring["base"]
    platform_points = scoring["platform_points"].get(platform, scoring["unknown_platform_points"])
    score += platform_points
    reasons.append(f"platform {platform}: +{platform_points}")
    if chat == "none found":
        points = scoring["no_chat_points"]
        reasons.append(f"no chat detected: +{points}")
    elif chat in scoring["basic_chats"]:
        points = scoring["basic_chat_points"]
        reasons.append(f"basic chat {chat}: +{points}")
    else:
        points = scoring["other_chat_points"]
        reasons.append(f"chat {chat}: +{points}")
    score += points
    score = max(0, min(100, score))
    reasons.append(f"clamped to 0-100; final score: {score}")
    return score, reasons


def matched_block_markers(html: str, signatures: dict | None = None) -> list[str]:
    """Only treat explicit access-denial/challenge phrases as blocks.

    Generic mentions of cookies, JavaScript, or CAPTCHA are common in consent
    dialogs and site scripts, so they are intentionally not sufficient.
    """
    categories = signatures or SIGNATURES
    hits = matched_patterns(html, categories.get("access_block", {}))
    return [pattern for patterns in hits.values() for pattern in patterns]


def page_is_blocked(html: str, signatures: dict | None = None) -> bool:
    return bool(matched_block_markers(html, signatures))


def normalized_url(domain: str) -> str:
    domain = domain.strip()
    if not domain:
        raise ValueError("empty domain")
    if not re.match(r"^https?://", domain, re.IGNORECASE):
        domain = "https://" + domain
    parsed = urlparse(domain)
    if not parsed.netloc:
        raise ValueError(f"invalid domain: {domain}")
    return domain


def load_config(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def scan_domain(domain: str, config: dict, signatures: dict | None = None) -> dict:
    signatures = signatures or SIGNATURES
    record: dict = {
        "timestamp": datetime.now(timezone.utc).isoformat(), "domain": domain,
        "http_status": None, "final_url": None, "platform_matches": [],
        "chat_matches": [], "chat_signature_matches": {}, "category_matches_by_source": {},
        "gtm_ids": [], "gtm_fetches": [], "score_reasons": [],
    }
    try:
        response = fetch_homepage(normalized_url(domain), timeout=15, max_503_retries=2)
        record["http_status"] = response.status_code
        record["final_url"] = response.url
        if not response.ok:
            result = {"domain": domain, "platform": "other/unknown", "chat_vendor": "could not check",
                      "score": "", "first_line": "", "status": f"http_{response.status_code}"}
            record["score_reasons"] = [f"HTTP {response.status_code}; page could not be checked"]
        elif matched_block_markers(response.text, signatures):
            block_signatures = matched_block_markers(response.text, signatures)
            result = {"domain": domain, "platform": "other/unknown", "chat_vendor": "could not check",
                      "score": "", "first_line": "", "status": "blocked"}
            record["blocked_signatures"] = block_signatures
            record["score_reasons"] = [f"explicit access-block marker matched: {marker}" for marker in block_signatures]
        else:
            gtm_ids = extract_gtm_ids(response.text)
            gtm_sources, gtm_fetches, gtm_429 = fetch_gtm_scripts(response.text)
            html_category_matches = match_categories(response.text, signatures)
            gtm_category_matches = merge_category_matches(
                *(match_categories(text, signatures) for text in gtm_sources.values()))
            all_category_matches = merge_category_matches(html_category_matches, gtm_category_matches)
            platform, platform_matches = select_platform(
                response.text, signatures.get("platform", {}))
            html_chat_matches = html_category_matches.get("chat", {})
            gtm_chat_matches = gtm_category_matches.get("chat", {})
            chat_matches = list(all_category_matches.get("chat", {}))
            html_script_matches = matched_script_srcs(response.text, signatures.get("chat", {}))
            gtm_script_matches: dict[str, list[str]] = {}
            for text in gtm_sources.values():
                for vendor, urls in matched_script_srcs(text, signatures.get("chat", {})).items():
                    gtm_script_matches.setdefault(vendor, []).extend(url for url in urls
                                                                     if url not in gtm_script_matches.get(vendor, []))
            if html_script_matches:
                chat = next(iter(html_script_matches))
                selection_source = "html_script_src"
            elif gtm_script_matches:
                chat = next(iter(gtm_script_matches))
                selection_source = "gtm_script_src"
            elif html_chat_matches:
                chat = next(iter(html_chat_matches))
                selection_source = "html"
            elif gtm_chat_matches:
                chat = next(iter(gtm_chat_matches))
                selection_source = "gtm"
            else:
                chat = "none found"
                selection_source = "none"
            score, reasons = score_lead(platform, chat, config)
            if chat == "none found":
                if platform == "other/unknown":
                    template = config["templates"].get("no_chat_unknown_platform", "I couldn't spot a chat widget on {domain}; curious how you're handling shopper questions before checkout.")
                    first_line = template.format(domain=domain, platform=platform, chat_vendor=chat)
                else:
                    first_line = config["templates"]["no_chat"].format(domain=domain, platform=platform, chat_vendor=chat)
            elif platform == "other/unknown":
                template = config["templates"].get("chat_found_unknown_platform", "I noticed {domain} uses {chat_vendor} for chat—curious how you're handling shopper questions before checkout.")
                first_line = template.format(domain=domain, platform=platform, chat_vendor=chat)
            else:
                first_line = config["templates"]["chat_found"].format(domain=domain, platform=platform, chat_vendor=chat)
            chat_signature_sources: dict[str, dict[str, list[str]]] = {}
            for source_name, source_matches in (("html", html_chat_matches), ("gtm", gtm_chat_matches)):
                for vendor, patterns in source_matches.items():
                    chat_signature_sources.setdefault(vendor, {})[source_name] = patterns
            additional_matches = {category: vendors for category, vendors in all_category_matches.items()
                                  if category not in {"platform", "chat"}}
            record.update(platform_matches=platform_matches, chat_matches=chat_matches,
                          chat_signature_matches=all_category_matches.get("chat", {}),
                          chat_signature_sources=chat_signature_sources,
                          category_matches_by_source={"html": html_category_matches,
                                                      "gtm": gtm_category_matches},
                          additional_category_matches=additional_matches,
                          gtm_ids=gtm_ids, gtm_fetches=gtm_fetches,
                          script_src_chat_matches=html_script_matches,
                          chat_match_status="multiple" if len(chat_matches) > 1 else ("single" if chat_matches else "none"),
                          chat_vendor_sources={vendor: list(sources) for vendor, sources in chat_signature_sources.items()},
                          chat_selection_source=selection_source,
                          score_reasons=reasons)
            if gtm_429:
                record["_deferred_429_retry"] = True
            result = {"domain": domain, "platform": platform, "chat_vendor": chat,
                      "score": score, "first_line": first_line, "status": "ok"}
    except requests.RequestException as exc:
        result = {"domain": domain, "platform": "other/unknown", "chat_vendor": "could not check",
                  "score": "", "first_line": "", "status": f"error: {type(exc).__name__}"}
        record["error"] = str(exc)
        record["score_reasons"] = ["request failed; chat and lead score could not be determined"]
    except ValueError as exc:
        result = {"domain": domain, "platform": "other/unknown", "chat_vendor": "could not check",
                  "score": "", "first_line": "", "status": f"error: {exc}"}
        record["error"] = str(exc)
        record["score_reasons"] = ["invalid domain; page could not be checked"]
    record["result"] = result
    return record


def run(input_csv: Path, output_csv: Path, log_path: Path, config_path: Path,
        workers: int = 4, resume: bool = True,
        signatures_path: Path = DEFAULT_SIGNATURES) -> None:
    config = load_config(config_path)
    signatures = load_signatures(signatures_path)
    previous: dict[str, dict] = {}
    if resume and log_path.exists():
        for line in log_path.read_text(encoding="utf-8").splitlines():
            try:
                item = json.loads(line)
                result = item.get("result", {})
                # Older logs may have treated HTTP errors as a successful "none found" result.
                if item.get("domain") and result.get("status") == "ok" and result.get("chat_vendor") != "could not check":
                    previous[item["domain"].strip().lower()] = item
            except json.JSONDecodeError:
                continue

    with input_csv.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames or "domain" not in reader.fieldnames:
            raise ValueError('Input CSV must contain a "domain" column.')
        domains = [row.get("domain", "").strip() for row in reader if row.get("domain", "").strip()]

    results_by_domain: dict[str, dict] = {}
    to_scan: list[str] = []
    for domain in domains:
        key = domain.lower()
        if key in previous:
            results_by_domain[key] = previous[key]["result"]
            print(f"Skip {domain} (already in run log)")
            continue
        to_scan.append(domain)

    log_path.parent.mkdir(parents=True, exist_ok=True)
    deferred_429: list[str] = []

    def save_record(record: dict) -> None:
        record.pop("_deferred_429_retry", None)
        result = record["result"]
        results_by_domain[record["domain"].lower()] = result
        with log_path.open("a", encoding="utf-8") as log:
            log.write(json.dumps(record, ensure_ascii=False) + "\n")
        print(f"Scanned {record['domain']}: {result['status']}")

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(scan_domain, domain, config, signatures): domain for domain in to_scan}
        for future in as_completed(futures):
            record = future.result()
            if record["result"]["status"] == "http_429" or record.get("_deferred_429_retry"):
                deferred_429.append(record["domain"])
                print(f"Queued {record['domain']} for the end-of-run 429 retry")
            else:
                save_record(record)

        if deferred_429:
            print(f"Waiting 60 seconds before retrying {len(deferred_429)} rate-limited domains")
            time.sleep(60)
            retry_futures = {pool.submit(scan_domain, domain, config, signatures): domain for domain in deferred_429}
            for future in as_completed(retry_futures):
                record = future.result()
                record["deferred_429_retry"] = {"initial_status": 429, "pause_seconds": 60,
                                                "retried_once": True}
                save_record(record)

    results = [results_by_domain[domain.lower()] for domain in domains]

    with output_csv.open("w", newline="", encoding="utf-8-sig") as f:
        fields = ["domain", "platform", "chat_vendor", "score", "first_line", "status"]
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(results)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Identify ecommerce platforms and chat widgets from storefront homepages.")
    parser.add_argument("input", nargs="?", default="sample_input.csv", help="CSV containing a domain column")
    parser.add_argument("--output", default="results.csv")
    parser.add_argument("--log", default="run_log.jsonl")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--signatures", default=str(DEFAULT_SIGNATURES), help="JSON signature categories file")
    parser.add_argument("--workers", type=int, default=4, help="Concurrent homepage requests (default: 4)")
    args = parser.parse_args(argv)
    try:
        run(Path(args.input), Path(args.output), Path(args.log), Path(args.config),
            workers=args.workers, signatures_path=Path(args.signatures))
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
