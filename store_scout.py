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

PLATFORM_SIGNATURES = {
    "Shopify": [r"cdn\.shopify\.com", r"Shopify\.theme", r"shopify-section", r"myshopify\.com"],
    "WooCommerce": [r"woocommerce", r"wp-content/plugins/woocommerce", r"wc-ajax"],
    "PrestaShop": [
        r"(?:window\s*\.\s*)?\bprestashop\s*=\s*\{",
        r"/modules/ps_[^/\"'?#]+/",
        r"<meta\b(?=[^>]*\bname\s*=\s*['\"]generator['\"])(?=[^>]*\bcontent\s*=\s*['\"][^'\"]*prestashop)[^>]*>",
        r"<meta\b(?=[^>]*\bcontent\s*=\s*['\"][^'\"]*prestashop)(?=[^>]*\bname\s*=\s*['\"]generator['\"])[^>]*>",
    ],
    "Magento": [r"mage/cookies", r"Magento_", r"static/version\d+", r"data-mage-init"],
    "Shoper": [r"shoper\.pl", r"shoper\.com", r"(?:shop|sklep)[^\"']*\.shoper"],
    "IdoSell": [r"idosell", r"iai-shop\.com", r"iai_shop"],
}
PLATFORM_SIGNAL_STRENGTH = {
    "Shopify": {r"Shopify\.theme": 5, r"myshopify\.com": 5,
                r"cdn\.shopify\.com": 4, r"shopify-section": 4},
    "PrestaShop": {r"(?:window\s*\.\s*)?\bprestashop\s*=\s*\{": 6,
                   r"/modules/ps_[^/\"'?#]+/": 5,
                   r"<meta\b(?=[^>]*\bname\s*=\s*['\"]generator['\"])(?=[^>]*\bcontent\s*=\s*['\"][^'\"]*prestashop)[^>]*>": 7,
                   r"<meta\b(?=[^>]*\bcontent\s*=\s*['\"][^'\"]*prestashop)(?=[^>]*\bname\s*=\s*['\"]generator['\"])[^>]*>": 7},
}
CHAT_SIGNATURES = {
    "Tidio": [r"tidio\.co", r"code\.tidio\.co", r"tidioChatApi"],
    "Smartsupp": [r"smartsupp\.com", r"smartsupp"],
    "LiveChat": [r"cdn\.livechatinc\.com(?:/|$)", r"livechatinc\.com/tracking\.js"],
    "Zendesk": [r"zdassets\.com", r"zopim\.com", r"zendesk\.com/embeddable"],
    "Gorgias": [r"gorgias\.chat", r"config\.gorgias\.io"],
    "Intercom": [r"widget\.intercom\.io", r"intercomSettings", r"intercomcdn\.com"],
    "tawk.to": [r"tawk\.to", r"embed\.tawk\.to"],
    "Crisp": [r"client\.crisp\.chat", r"crisp\.chat", r"\$crisp"],
    "HubSpot chat": [r"js\.hs-scripts\.com", r"hs-chat", r"hubspot\.com/conversations"],
    "Freshchat": [r"wchat\.freshchat\.com", r"freshchat", r"fw-cdn\.com"],
    "Shopify Inbox": [r"shopify_inbox", r"shopify-inbox", r"inbox\.shopify\.com", r"shopify[-/]chat", r"shopifyChat"],
    "Trengo": [r"trengo\.eu", r"trengo\.com", r"cdn\.trengo\.eu", r"TrengoWidget"],
    "Userlike": [r"userlike\.com", r"userlike-cdn", r"userlike\/"],
    "Re:amaze": [r"reamaze\.com", r"reamaze\.js", r"reamaze-embed"],
    "Zoho SalesIQ": [r"salesiq\.zoho\.(?:com|eu|in|com\.au)", r"zoho\.com/salesiq", r"\$zoho\.salesiq"],
    "Dixa": [r"dixa\.io", r"dixa\.com", r"client\.dixa\.io"],
    "Salesforce chat": [r"salesforceliveagent\.com", r"liveagent\.salesforce\.com", r"salesforce\.com/embeddedservice"],
    "Facebook Messenger": [r"m\.me/", r"facebook\.com/(?:plugins/customerchat|messenger)", r"fb-customerchat"],
}


def detect_signatures(html: str, signatures: dict[str, list[str]]) -> list[str]:
    """Return all matching signature labels in configured order (case-insensitive)."""
    return list(matched_patterns(html, signatures))


def matched_patterns(html: str, signatures: dict[str, list[str]]) -> dict[str, list[str]]:
    """Return each label and its specific matched regex signatures."""
    return {label: [pattern for pattern in patterns if re.search(pattern, html, re.IGNORECASE)]
            for label, patterns in signatures.items()
            if any(re.search(pattern, html, re.IGNORECASE) for pattern in patterns)}


def detect_platform(html: str) -> tuple[str, list[str]]:
    matches = detect_signatures(html, PLATFORM_SIGNATURES)
    if not matches:
        return "other/unknown", []
    details = matched_patterns(html, PLATFORM_SIGNATURES)
    selected = max(matches, key=lambda label: max(
        (PLATFORM_SIGNAL_STRENGTH.get(label, {}).get(pattern, 1)
         for pattern in details.get(label, [])), default=1))
    return selected, matches


def detect_chat(html: str) -> tuple[str, list[str]]:
    matches = detect_signatures(html, CHAT_SIGNATURES)
    script_matches = list(matched_script_srcs(html, CHAT_SIGNATURES))
    selected = script_matches[0] if script_matches else (matches[0] if matches else "none found")
    return selected, matches


def matched_script_srcs(html: str, signatures: dict[str, list[str]]) -> dict[str, list[str]]:
    """Return vendors whose signatures appear in a script's src URL, with those URLs."""
    srcs = [next(group for group in match.groups() if group is not None)
            for match in re.finditer(r"<script\b[^>]*\bsrc\s*=\s*(?:\"([^\"]+)\"|'([^']+)')",
                                     html, re.IGNORECASE)]
    found: dict[str, list[str]] = {}
    for label, patterns in signatures.items():
        urls = [src for src in srcs if any(re.search(pattern, src, re.IGNORECASE) for pattern in patterns)]
        if urls:
            found[label] = urls
    return found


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


BLOCKED_MARKERS = [
    r"access denied", r"request blocked", r"temporarily blocked", r"verify you are human",
    r"checking your browser", r"cf-challenge", r"cdn-cgi/challenge-platform",
    r"unusual traffic",
]


def matched_block_markers(html: str) -> list[str]:
    """Only treat explicit access-denial/challenge phrases as blocks.

    Generic mentions of cookies, JavaScript, or CAPTCHA are common in consent
    dialogs and site scripts, so they are intentionally not sufficient.
    """
    return [marker for marker in BLOCKED_MARKERS if re.search(marker, html, re.IGNORECASE)]


def page_is_blocked(html: str) -> bool:
    return bool(matched_block_markers(html))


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


def scan_domain(domain: str, config: dict) -> dict:
    record: dict = {
        "timestamp": datetime.now(timezone.utc).isoformat(), "domain": domain,
        "http_status": None, "final_url": None, "platform_matches": [],
        "chat_matches": [], "chat_signature_matches": {}, "score_reasons": [],
    }
    try:
        response = fetch_homepage(normalized_url(domain), timeout=15, max_503_retries=2)
        record["http_status"] = response.status_code
        record["final_url"] = response.url
        if not response.ok:
            result = {"domain": domain, "platform": "other/unknown", "chat_vendor": "could not check",
                      "score": "", "first_line": "", "status": f"http_{response.status_code}"}
            record["score_reasons"] = [f"HTTP {response.status_code}; page could not be checked"]
        elif matched_block_markers(response.text):
            block_signatures = matched_block_markers(response.text)
            result = {"domain": domain, "platform": "other/unknown", "chat_vendor": "could not check",
                      "score": "", "first_line": "", "status": "blocked"}
            record["blocked_signatures"] = block_signatures
            record["score_reasons"] = [f"explicit access-block marker matched: {marker}" for marker in block_signatures]
        else:
            platform, platform_matches = detect_platform(response.text)
            chat, chat_matches = detect_chat(response.text)
            script_src_matches = matched_script_srcs(response.text, CHAT_SIGNATURES)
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
            record.update(platform_matches=platform_matches, chat_matches=chat_matches,
                          chat_signature_matches=matched_patterns(response.text, CHAT_SIGNATURES),
                          script_src_chat_matches=script_src_matches,
                          chat_match_status="multiple" if len(chat_matches) > 1 else ("single" if chat_matches else "none"),
                          chat_selection_source="script_src" if script_src_matches else ("page_signature" if chat_matches else "none"),
                          score_reasons=reasons)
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
        workers: int = 4, resume: bool = True) -> None:
    config = load_config(config_path)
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
        result = record["result"]
        results_by_domain[record["domain"].lower()] = result
        with log_path.open("a", encoding="utf-8") as log:
            log.write(json.dumps(record, ensure_ascii=False) + "\n")
        print(f"Scanned {record['domain']}: {result['status']}")

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(scan_domain, domain, config): domain for domain in to_scan}
        for future in as_completed(futures):
            record = future.result()
            if record["result"]["status"] == "http_429":
                deferred_429.append(record["domain"])
                print(f"Queued {record['domain']} for the end-of-run 429 retry")
            else:
                save_record(record)

        if deferred_429:
            print(f"Waiting 60 seconds before retrying {len(deferred_429)} rate-limited domains")
            time.sleep(60)
            retry_futures = {pool.submit(scan_domain, domain, config): domain for domain in deferred_429}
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
    parser.add_argument("--workers", type=int, default=4, help="Concurrent homepage requests (default: 4)")
    args = parser.parse_args(argv)
    try:
        run(Path(args.input), Path(args.output), Path(args.log), Path(args.config), workers=args.workers)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
