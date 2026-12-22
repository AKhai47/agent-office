"""Run with:  python -m pytest -q"""
import os

os.environ.setdefault("SUPABASE_URL", "http://x")
os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "x")
os.environ.setdefault("ANTHROPIC_API_KEY", "x")

from company import checks, org  # noqa: E402

SOURCE = ("<html><body><table><tr><td>Total revenue</td><td>$ 18,476</td></tr><tr><td>Net income</td><td>4,612</td></tr>"
          "<tr><td>Diluted EPS</td><td>1.14</td></tr></table> Revenue up 24% year over year. (in millions)</body></html>")
REPORT = ("Revenue was $18.5B, up 24% YoY. Net income was $4.6 billion and EPS $1.14. Gross margin was 68.2%.\n"
          "Source: https://www.sec.gov/Archives/edgar/data/858877/x/ex99-1.htm")


def test_citations_match_rounded_millions(monkeypatch):
    monkeypatch.setattr(checks, "fetch_source", lambda u: checks._clean_text(SOURCE, "text/html"))
    rep = checks.citations(REPORT)
    assert rep["claims"] == 5 and rep["matched"] == 4
    assert rep["unmatched"][0]["value"] == "68.2%"


def test_no_sources_flags_every_number():
    rep = checks.citations("Revenue was $18.5B and EPS $1.14.")
    assert rep["matched"] == 0 and "No source" in rep["note"]


def test_years_and_list_numbers_are_skipped():
    vals = [c["raw"] for c in checks.claims("1. In 2026 the firm had 12 offices and $3.2M revenue.")]
    assert vals == ["$3.2M"]


def test_cover_letter_rules_catch_problems():
    bad = "Dear Acme Team,\nI work at the intersection of finance and tech."
    rules = [r["rule"] for r in checks.rules(org.BY_ID["cover_letters"], {"title": "Cover letter"}, bad)]
    assert any("header" in r for r in rules)
    assert any("intersection" in r for r in rules)
    assert any("hockey" in r for r in rules)


def test_well_formed_letter_passes_cover_letter_rules():
    body = (
        "Dear Example Corp Team,\n\n"
        "I'm applying for the Security Engineering Internship. I've spent the last year hardening lab networks and "
        "running detection work on real infrastructure, and I want to keep building on that with your team.\n\n"
        "This summer I authored the Quantum Computing Roadmap and presented it to the Board of Directors, so I'm used to "
        "presenting technical work in front of executives and standing behind it under questions.\n\n"
        "Before school I played a season of semi-pro hockey, where showing up prepared every day was the baseline, "
        "the same standard I hold myself to on every team.\n\n"
        "I'd be glad to bring that work ethic to Example Corp this summer.\n\nSincerely,\nAnthony Khaimov"
    )
    full = "Anthony Khaimov\n(555) 010-0000 | name@example.com\n______________________\n" + body
    fixes = [r for r in checks.rules(org.BY_ID["cover_letters"], {"title": "Cover letter"}, full) if r["severity"] == "fix"]
    assert fixes == []


def test_research_rules_block_yahoo_and_require_sec():
    agent = org.BY_ID["valuation"]
    rules = [r["rule"] for r in checks.rules(agent, {"title": "Brief from the 8-K"}, "Revenue per Yahoo Finance was big. " * 3)]
    assert any("Yahoo" in r for r in rules) and any("sec.gov" in r for r in rules)
