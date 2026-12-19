import unittest
from pathlib import Path
import csv
import json
import tempfile
from unittest.mock import Mock, patch

from store_scout import (
    BROWSER_HEADERS, DEFAULT_SIGNATURES, detect_chat, detect_platform, fetch_homepage,
    load_config, load_signatures, page_is_blocked, run, scan_domain,
)
from evaluate import evaluate

FIXTURES = Path(__file__).parent / "fixtures"


class DetectionTests(unittest.TestCase):
    def fixture(self, name):
        return (FIXTURES / name).read_text(encoding="utf-8")

    def test_shopify_and_tidio(self):
        html = self.fixture("shopify_tidio.html")
        self.assertEqual(detect_platform(html), ("Shopify", ["Shopify"]))
        self.assertEqual(detect_chat(html), ("Tidio", ["Tidio"]))

    def test_woocommerce_and_intercom(self):
        html = self.fixture("woocommerce_intercom.html")
        self.assertEqual(detect_platform(html), ("WooCommerce", ["WooCommerce"]))
        self.assertEqual(detect_chat(html), ("Intercom", ["Intercom"]))

    def test_unknown_and_no_chat(self):
        html = self.fixture("unknown.html")
        self.assertEqual(detect_platform(html), ("other/unknown", []))
        self.assertEqual(detect_chat(html), ("none found", []))

    def test_browser_headers_use_supported_content_encoding(self):
        self.assertIn("Accept", BROWSER_HEADERS)
        self.assertIn("Accept-Language", BROWSER_HEADERS)
        self.assertEqual(BROWSER_HEADERS["Accept-Encoding"], "gzip, deflate")

    def test_prestashop_needs_strong_evidence(self):
        weak = '<html><script src="/modules/cart.js"></script><p>PrestaShop migration</p></html>'
        self.assertEqual(detect_platform(weak), ("other/unknown", []))
        generator = '<meta name="generator" content="PrestaShop">'
        self.assertEqual(detect_platform(generator), ("PrestaShop", ["PrestaShop"]))

    def test_stronger_platform_evidence_wins(self):
        html = '<meta name="generator" content="PrestaShop"><script src="https://cdn.shopify.com/theme.js"></script>'
        selected, matches = detect_platform(html)
        self.assertIn("Shopify", matches)
        self.assertIn("PrestaShop", matches)
        self.assertEqual(selected, "PrestaShop")

    def test_added_chat_vendors(self):
        cases = {
            "Shopify Inbox": "<script src='https://cdn.shopify.com/shopifycloud/shopify-chat/shopify-chat.js'></script>",
            "Trengo": "<script src='https://cdn.trengo.eu/widget.js'></script>",
            "Userlike": "<script src='https://userlike.com/widget.js'></script>",
            "Re:amaze": "<script src='https://cdn.reamaze.com/assets/reamaze.js'></script>",
            "Zoho SalesIQ": "<script src='https://salesiq.zoho.com/widget.js'></script>",
            "Dixa": "<script src='https://client.dixa.io/widget.js'></script>",
            "Salesforce chat": "<script src='https://salesforceliveagent.com/content/g.js'></script>",
            "Facebook Messenger": "<div class='fb-customerchat'></div>",
        }
        for expected, html in cases.items():
            with self.subTest(vendor=expected):
                self.assertEqual(detect_chat(html), (expected, [expected]))

    def test_generic_added_category_matches_without_code_changes(self):
        signatures = {"reviews": {"ReviewCo": [r"reviews\.example"]}}
        from store_scout import match_categories
        self.assertEqual(match_categories("https://reviews.example/widget.js", signatures),
                         {"reviews": {"ReviewCo": [r"reviews\.example"]}})

    def test_gtm_container_id_extraction(self):
        from store_scout import extract_gtm_ids
        html = "<script>GTM-Ab12CD3 and gtm-EF45Gh6 then GTM-Ab12CD3</script>"
        self.assertEqual(extract_gtm_ids(html), ["GTM-AB12CD3", "GTM-EF45GH6"])

    def test_chat_signatures_are_reported_by_html_and_gtm_source(self):
        html_response = Mock(status_code=200, ok=True, url="https://shop.example/",
                             text='<script src="https://www.googletagmanager.com/gtm.js?id=GTM-ABCD123"></script>')
        gtm_response = Mock(status_code=200, ok=True, url="https://www.googletagmanager.com/gtm.js?id=GTM-ABCD123",
                             text="https://widget.intercom.io/widget/example")
        with patch("store_scout.fetch_homepage", side_effect=[html_response, gtm_response]):
            record = scan_domain("shop.example", load_config(Path(__file__).parents[1] / "config.json"),
                                 load_signatures(DEFAULT_SIGNATURES))
        self.assertEqual(record["result"]["chat_vendor"], "Intercom")
        self.assertEqual(record["chat_signature_sources"]["Intercom"]["gtm"], [r"widget\.intercom\.io"])
        self.assertEqual(record["gtm_ids"], ["GTM-ABCD123"])

    def test_cookie_consent_is_not_a_block(self):
        html = "<div class='cookie-consent'>We use cookies. Manage preferences. CAPTCHA may be used for security.</div>"
        self.assertFalse(page_is_blocked(html))

    def test_explicit_human_challenge_is_a_block(self):
        self.assertTrue(page_is_blocked("<title>Just a moment</title> Verify you are human to continue"))

    def test_livechat_requires_strong_signature(self):
        self.assertEqual(detect_chat("<script>window.__lc = {license: 123};</script>"), ("none found", []))
        html = "<script src='https://cdn.livechatinc.com/tracking.js'></script>"
        self.assertEqual(detect_chat(html), ("LiveChat", ["LiveChat"]))

    def test_script_loader_wins_but_all_vendor_matches_remain(self):
        html = "<script>window.$crisp = [];</script><script src='https://cdn.livechatinc.com/tracking.js'></script>"
        self.assertEqual(detect_chat(html), ("LiveChat", ["LiveChat", "Crisp"]))

    def test_retry_after_is_respected(self):
        limited = Mock(status_code=503, headers={"Retry-After": "2"})
        ok = Mock(status_code=200)
        session = Mock()
        session.get.side_effect = [limited, ok]
        with patch("store_scout.worker_session", return_value=session), \
             patch("store_scout.random.uniform", return_value=1.5), \
             patch("store_scout.time.sleep") as sleep:
            self.assertIs(fetch_homepage("https://example.com"), ok)
        self.assertEqual(session.get.call_count, 2)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1.5, 2.0, 1.5])

    def test_retry_backoff_is_five_then_fifteen_seconds(self):
        responses = [Mock(status_code=503, headers={}), Mock(status_code=503, headers={}), Mock(status_code=200)]
        session = Mock()
        session.get.side_effect = responses
        with patch("store_scout.worker_session", return_value=session), \
             patch("store_scout.random.uniform", return_value=1.0), \
             patch("store_scout.time.sleep") as sleep:
            fetch_homepage("https://example.com")
        # Two 503 backoffs, plus a random 1-2 second delay before each of 3 requests.
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1.0, 5.0, 1.0, 15.0, 1.0])

    def test_429_is_returned_for_deferred_retry(self):
        limited = Mock(status_code=429, headers={"Retry-After": "10"})
        session = Mock()
        session.get.return_value = limited
        with patch("store_scout.worker_session", return_value=session), \
             patch("store_scout.random.uniform", return_value=1.25), \
             patch("store_scout.time.sleep") as sleep:
            self.assertIs(fetch_homepage("https://example.com"), limited)
        session.get.assert_called_once()
        sleep.assert_called_once_with(1.25)

    def test_429_domains_are_retried_once_after_one_minute(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            input_path = root / "input.csv"
            input_path.write_text("domain\nshop.example\n", encoding="utf-8")
            config_path = Path(__file__).parents[1] / "config.json"
            def result(status):
                return {"timestamp": "now", "domain": "shop.example", "result": {
                    "domain": "shop.example", "platform": "other/unknown",
                    "chat_vendor": "could not check" if status == "http_429" else "none found",
                    "score": "" if status == "http_429" else 70, "first_line": "", "status": status}}
            first, final = result("http_429"), result("ok")
            with patch("store_scout.scan_domain", side_effect=[first, final]) as scan, \
                 patch("store_scout.time.sleep") as sleep:
                run(input_path, root / "out.csv", root / "run.jsonl", config_path, workers=4, resume=False)
            self.assertEqual(scan.call_count, 2)
            sleep.assert_called_once_with(60)
            entries = [json.loads(line) for line in (root / "run.jsonl").read_text().splitlines()]
            self.assertEqual(len(entries), 1)
            self.assertTrue(entries[0]["deferred_429_retry"]["retried_once"])

    def test_partial_evaluation_reruns_only_none_found_and_reuses_others(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            input_path = root / "input.csv"
            input_path.write_text(
                "domain,expected_chat\na.example,Tidio\nb.example,Gorgias\nc.example,none\n",
                encoding="utf-8")
            output_path = root / "results.csv"
            fields = ["domain", "platform", "chat_vendor", "score", "first_line", "status"]
            base_rows = [
                {"domain": "a.example", "platform": "other/unknown", "chat_vendor": "none found", "score": 70, "first_line": "old", "status": "ok"},
                {"domain": "b.example", "platform": "Shopify", "chat_vendor": "Gorgias", "score": 70, "first_line": "keep", "status": "ok"},
                {"domain": "c.example", "platform": "other/unknown", "chat_vendor": "none found", "score": 70, "first_line": "old", "status": "ok"},
            ]
            with output_path.open("w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=fields)
                writer.writeheader()
                writer.writerows(base_rows)
            log_path = root / "run.jsonl"

            def fake_run(subset, subset_output, log, config, workers=4, resume=False, signatures_path=None):
                with subset.open(newline="", encoding="utf-8-sig") as f:
                    domains = [row["domain"] for row in csv.DictReader(f)]
                self.assertEqual(domains, ["a.example", "c.example"])
                with subset_output.open("w", newline="", encoding="utf-8") as f:
                    writer = csv.DictWriter(f, fieldnames=fields)
                    writer.writeheader()
                    writer.writerows([
                        {"domain": "a.example", "platform": "other/unknown", "chat_vendor": "Tidio", "score": 40, "first_line": "new", "status": "ok"},
                        {"domain": "c.example", "platform": "other/unknown", "chat_vendor": "none found", "score": 70, "first_line": "new", "status": "ok"},
                    ])
                log.write_text("", encoding="utf-8")

            with patch("evaluate.run", side_effect=fake_run) as scan:
                evaluate(input_path, output_path, log_path, Path(__file__).parents[1] / "config.json",
                         workers=4, retry_none=True)
            scan.assert_called_once()
            with output_path.open(newline="", encoding="utf-8-sig") as f:
                rows = {row["domain"]: row for row in csv.DictReader(f)}
            self.assertEqual(rows["a.example"]["chat_vendor"], "Tidio")
            self.assertEqual(rows["b.example"]["first_line"], "keep")


if __name__ == "__main__":
    unittest.main()
