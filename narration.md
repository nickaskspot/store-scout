# Store Scout - hackathon demo
// On screen: the CSV with store domains
## problem
Before we send a cold email to an online store, we need to know two things: what platform it runs on, and whether it already has a website chat, and which one. Our whole pitch depends on it.
// On screen: a short note or slide with "30 s and 70k tokens per site"
## today
Today an AI agent opens every store in a real browser and checks it. That is about thirty seconds and seventy thousand tokens per site. For a thousand stores, that is two hours of agents running.
// On screen: cmd, running store_scout.py, lines scrolling
## how
Store Scout does the same check without a browser. It downloads each homepage and its Google Tag Manager container, and looks for the fingerprints of more than twenty chat tools and the main e-commerce platforms.
// On screen: results.csv opened in Excel
## output
I give it a list of stores, and a few seconds later I get a file that is ready for Instantly: platform, chat vendor, a lead score, and a personalized first line for the email.
// On screen: run_log.jsonl
## trace
Every decision is logged: which signatures matched, and why the lead got its score. If a run stops, it picks up where it left off.
// On screen: evaluate.py summary on test_stores_100_b.csv
## results
We tested it on one hundred stores that our team had already checked by hand, and that we never tuned on. It could read seventy eight of them, and it was right eighty seven percent of the time. When it names a chat tool, it was right in thirty nine out of thirty nine cases. The whole run takes under two minutes, with zero AI tokens.
// On screen: back to results.csv, rows with "could not check"
## close
What it can't read, like sites behind bot protection, goes to the browser agent. So the expensive check now runs on a small part of the list, not on all of it. Built in one afternoon with Codex.
