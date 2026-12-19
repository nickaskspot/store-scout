"""Evaluate store-scout chat detection against the manually checked CSV."""

from __future__ import annotations

import argparse
import csv
import json
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path

from store_scout import DEFAULT_SIGNATURES, ROOT, run


def canonical(value: str) -> str:
    value = " ".join((value or "").strip().split())
    if value.casefold() in {"none", "none found", "no chat", "no chat found"}:
        return "none found"
    return value


def evaluate(input_path: Path, output_path: Path, log_path: Path, config_path: Path,
             workers: int = 4, top: int = 15, retry_none: bool = False,
             signatures_path: Path = DEFAULT_SIGNATURES, no_scan: bool = False) -> dict:
    started_at = time.perf_counter()
    with input_path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames or not {"domain", "expected_chat"}.issubset(reader.fieldnames):
            raise ValueError('Evaluation CSV must contain "domain" and "expected_chat" columns.')
        expected = {row["domain"].strip().lower(): canonical(row["expected_chat"])
                    for row in reader if row.get("domain", "").strip()}

    rerun_count = 0
    reused_count = 0
    if no_scan:
        if not output_path.exists():
            raise ValueError(f"Cannot summarize without scanning: {output_path} does not exist.")
    elif retry_none:
        if not output_path.exists():
            raise ValueError(f"Cannot reuse results: {output_path} does not exist.")
        with output_path.open(newline="", encoding="utf-8-sig") as f:
            prior_rows = {row["domain"].strip().lower(): row for row in csv.DictReader(f)}
        missing = sorted(set(expected) - set(prior_rows))
        if missing:
            raise ValueError(f"Cannot reuse results: {len(missing)} input domains are missing from {output_path}.")
        retry_domains = [domain for domain in expected
                         if canonical(prior_rows[domain]["chat_vendor"]) == "none found"]
        rerun_count = len(retry_domains)
        reused_count = len(expected) - len(retry_domains)
        with tempfile.TemporaryDirectory(prefix="store-scout-eval-") as temp_dir:
            temp_root = Path(temp_dir)
            subset_input = temp_root / "retry_none.csv"
            subset_output = temp_root / "retry_results.csv"
            with subset_input.open("w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=["domain"])
                writer.writeheader()
                writer.writerows({"domain": domain} for domain in retry_domains)
            if retry_domains:
                print(f"Rerunning {len(retry_domains)} none-found domains; reusing {reused_count} other results")
                run(subset_input, subset_output, log_path, config_path, workers=workers,
                    resume=False, signatures_path=signatures_path)
                with subset_output.open(newline="", encoding="utf-8-sig") as f:
                    refreshed = {row["domain"].strip().lower(): row for row in csv.DictReader(f)}
                prior_rows.update(refreshed)
            fields = ["domain", "platform", "chat_vendor", "score", "first_line", "status"]
            with output_path.open("w", newline="", encoding="utf-8-sig") as f:
                writer = csv.DictWriter(f, fieldnames=fields)
                writer.writeheader()
                writer.writerows(prior_rows[domain] for domain in expected)
    else:
        # Evaluation always scans afresh so prior run logs cannot hide current misses.
        run(input_path, output_path, log_path, config_path, workers=workers,
            resume=False, signatures_path=signatures_path)
    with output_path.open(newline="", encoding="utf-8-sig") as f:
        predictions = {row["domain"].strip().lower(): row for row in csv.DictReader(f)}
    signatures: dict[str, dict] = {}
    if log_path.exists():
        with log_path.open(encoding="utf-8") as f:
            for line in f:
                try:
                    entry = json.loads(line)
                    signatures[entry["domain"].strip().lower()] = {
                        "matched": entry.get("chat_signature_matches", entry.get("chat_matches", [])),
                        "script_src": entry.get("script_src_chat_matches", {}),
                        "match_status": entry.get("chat_match_status", "unknown"),
                        "selection_source": entry.get("chat_selection_source", "unknown"),
                    }
                except (json.JSONDecodeError, KeyError):
                    continue

    evaluated = 0
    correct = 0
    unavailable = 0
    per_vendor: dict[str, Counter] = defaultdict(Counter)
    mismatch_rows: list[dict] = []
    false_none = 0
    false_vendor = 0
    predicted_none = 0
    correct_none = 0
    predicted_vendors = 0
    correct_vendors = 0
    mismatch_pairs: Counter = Counter()
    for domain, want in expected.items():
        row = predictions.get(domain)
        got = canonical(row["chat_vendor"]) if row else "could not check"
        if got == "could not check":
            unavailable += 1
            per_vendor[want]["unavailable"] += 1
            continue
        evaluated += 1
        per_vendor[want]["checked"] += 1
        if got == "none found":
            predicted_none += 1
            if want == "none found":
                correct_none += 1
        else:
            predicted_vendors += 1
            if got == want:
                correct_vendors += 1
        if got == want:
            correct += 1
            per_vendor[want]["correct"] += 1
            continue
        if want == "none found" and got != "none found":
            false_vendor += 1
        elif want != "none found" and got == "none found":
            false_none += 1
        mismatch_pairs[(want, got)] += 1
        mismatch_rows.append({"domain": domain, "expected": want, "predicted": got,
                              **signatures.get(domain, {})})

    accuracy = correct / evaluated if evaluated else 0.0
    vendor_precision = correct_vendors / predicted_vendors if predicted_vendors else 0.0
    none_precision = correct_none / predicted_none if predicted_none else 0.0
    coverage = evaluated / len(expected) if expected else 0.0
    elapsed = time.perf_counter() - started_at
    print(f"\nChat detection accuracy: {correct}/{evaluated} = {accuracy:.1%} (checked pages)")
    print(f"Vendor precision (when a vendor was named): {correct_vendors}/{predicted_vendors} = {vendor_precision:.1%}")
    print(f'"none found" precision: {correct_none}/{predicted_none} = {none_precision:.1%}')
    print(f"Coverage: {evaluated}/{len(expected)} = {coverage:.1%}; could not check: {unavailable}")
    print(f'False "none" (chat expected, none detected): {false_none}')
    print(f"False vendor (no chat expected, vendor detected): {false_vendor}")
    print("\nPer expected vendor (recall):")
    print("Expected vendor | correct/checked | recall | unavailable")
    for vendor in sorted(per_vendor, key=str.casefold):
        counts = per_vendor[vendor]
        checked = counts["checked"]
        vendor_accuracy = counts["correct"] / checked if checked else 0.0
        print(f"{vendor} | {counts['correct']}/{checked} | {vendor_accuracy:.1%} | {counts['unavailable']}")
    print(f"\nTop {min(top, len(mismatch_pairs))} mismatch pairs (expected -> predicted):")
    for (want, got), count in mismatch_pairs.most_common(top):
        print(f"{count}x {want} -> {got}")
    print(f"\nMismatch examples with matched signatures (up to {top}):")
    for item in mismatch_rows[:top]:
        print(f"{item['domain']}: expected={item['expected']}; predicted={item['predicted']}; "
              f"matched_signatures={json.dumps(item.get('matched'), ensure_ascii=False)}; "
              f"script_src_matches={json.dumps(item.get('script_src'), ensure_ascii=False)}; "
              f"match_status={item.get('match_status')}; selection_source={item.get('selection_source')}")
    print(f"Total run time: {elapsed:.2f} seconds")
    if retry_none:
        print(f"Partial refresh: reran {rerun_count} none-found rows; reused {reused_count} other rows")
    return {"total": len(expected), "checked": evaluated, "unavailable": unavailable,
            "correct": correct, "accuracy": accuracy, "false_none": false_none,
            "false_vendor": false_vendor, "vendor_precision": vendor_precision,
            "none_precision": none_precision, "coverage": coverage,
            "elapsed_seconds": elapsed, "mismatch_rows": mismatch_rows}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", nargs="?", default="test_stores_100.csv")
    parser.add_argument("--output", default="evaluation_results.csv")
    parser.add_argument("--log", default="evaluation_run_log.jsonl")
    parser.add_argument("--config", default=str(ROOT / "config.json"))
    parser.add_argument("--signatures", default=str(DEFAULT_SIGNATURES), help="JSON signature categories file")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--top", type=int, default=15, help="Number of mismatch pairs/examples to print")
    parser.add_argument("--retry-none", action="store_true",
                        help="Rerun rows currently marked none found in --output and reuse other results")
    parser.add_argument("--no-scan", action="store_true",
                        help="Recompute the summary from --output without fetching any sites")
    args = parser.parse_args()
    try:
        evaluate(Path(args.input), Path(args.output), Path(args.log), Path(args.config),
                 args.workers, args.top, retry_none=args.retry_none,
                 signatures_path=Path(args.signatures), no_scan=args.no_scan)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        parser.exit(2, f"Error: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
