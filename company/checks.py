"""Checks done in code, before any AI tester sees the work.

citations(): opens every source a result cites and looks for each number in it.
rules():     fixed rules per kind of task (cover letters, research, anything).
"""
import json
import re
from functools import lru_cache

from bs4 import BeautifulSoup

from . import tools

URL_RE = re.compile(r"https?://[^\s)\]>\"'`]+")
# $18.5B, 18,476, 1.14, 24%, $250,000, 3.2 billion, (1.2)
NUM_RE = re.compile(r"(?<![\w.])(\$)?\(?(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?\)?\s*(%|percent|bn|billion|b\b|mn|million|m\b|k\b|thousand)?",
                    re.IGNORECASE)
SCALE = {"bn": 1e9, "billion": 1e9, "b": 1e9, "mn": 1e6, "million": 1e6, "m": 1e6, "k": 1e3, "thousand": 1e3}


def _clean_text(raw, ctype=""):
    if "json" in ctype:
        return raw
    if "html" in ctype or "<html" in raw[:800].lower() or "<div" in raw[:4000].lower():
        soup = BeautifulSoup(raw, "html.parser")
        for t in soup(["script", "style", "noscript"]):
            t.decompose()
        return soup.get_text(" ")
    return raw


@lru_cache(maxsize=64)
def fetch_source(url):
    tools._public_url(url)
    r = tools._get(url)
    return _clean_text(r.text[:6_000_000], r.headers.get("content-type", ""))


def claims(text):
    """Numbers worth checking: money, percents, decimals and big numbers. Skips years, dates, list numbers and ids."""
    body = URL_RE.sub(" ", text)
    body = re.sub(r"\b\d{10}-\d{2}-\d{6}\b", " ", body)                 # SEC accession numbers
    body = re.sub(r"\b\d{1,2}/\d{1,2}/\d{2,4}\b", " ", body)            # dates
    body = re.sub(r"(?m)^\s*\d+[.)]\s", " ", body)                      # list numbering
    out = []
    for m in NUM_RE.finditer(body):
        dollar, whole, dec, unit = m.group(1), m.group(2), m.group(3) or "", (m.group(4) or "").lower()
        digits = whole.replace(",", "")
        val = float(digits + dec)
        if not dollar and not unit and not dec and "," not in whole:
            continue                                                     # bare integers: years, counts, page numbers
        if not dollar and not unit and not dec and 1900 <= val <= 2100:
            continue
        if val == 0:
            continue
        ctx = body[max(0, m.start() - 45):m.end() + 25].replace("\n", " ").strip()
        out.append({"raw": m.group(0).strip(), "value": val, "decimals": len(dec) - 1 if dec else 0,
                    "unit": "%" if unit in ("%", "percent") else unit, "context": ctx})
    seen, uniq = set(), []
    for c in out:
        k = (c["value"], c["unit"])
        if k not in seen:
            seen.add(k)
            uniq.append(c)
    return uniq[:80]


def source_numbers(text):
    nums = []
    for m in re.finditer(r"(?<![\w.])\(?(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?", text):
        try:
            nums.append(float(m.group(1).replace(",", "") + (m.group(2) or "")))
        except ValueError:
            pass
    return nums


def _found(c, index):
    """True if the source has a number that rounds to the claim. The source may be in units, thousands, millions
    or billions (filings usually report in millions), and percents may be written as fractions."""
    d, v = c["decimals"], round(c["value"], c["decimals"])
    unit = SCALE.get(c["unit"], 1)
    for u in ((1, 100, 0.01) if c["unit"] == "%" else (1, 1e3, 1e6, 1e9)):
        key = (u / unit, d)
        s = index["sets"].get(key)
        if s is None:
            s = index["sets"][key] = {round(x * u / unit, d) for x in index["nums"]}
        if v in s:
            return True
    return False


def citations(result):
    urls = list(dict.fromkeys(u.rstrip(".,;:") for u in URL_RE.findall(result or "")))[:6]
    found = claims(result or "")
    report = {"sources": [], "claims": len(found), "matched": 0, "unmatched": []}
    texts = []
    for u in urls:
        try:
            texts.append(fetch_source(u))
            report["sources"].append({"url": u, "ok": True})
        except Exception as e:
            report["sources"].append({"url": u, "ok": False, "error": f"{type(e).__name__}: {str(e)[:80]}"})
    if not found:
        return report
    if not texts:
        report["unmatched"] = [{"value": c["raw"], "context": c["context"]} for c in found[:15]]
        report["note"] = "No source that opens is cited, so none of the numbers could be checked."
        return report
    index = {"nums": source_numbers(" ".join(texts)), "sets": {}}
    for c in found:
        if _found(c, index):
            report["matched"] += 1
        else:
            report["unmatched"].append({"value": c["raw"], "context": c["context"]})
    report["unmatched"] = report["unmatched"][:20]
    return report


def citation_summary(rep):
    if not rep or not rep.get("claims"):
        return "no numbers to check"
    ok = sum(1 for s in rep["sources"] if s["ok"])
    return f"{rep['matched']} of {rep['claims']} numbers found in {ok} cited source{'s' if ok != 1 else ''}"


BANNED = ["at the intersection of", "calls out directly", "which is a skill your posting", "your posting calls out"]


def rules(agent, task, result):
    """Returns [{"rule": ..., "severity": "fix" | "warn"}]. "fix" items go back to the agent before testing."""
    out = []
    r = (result or "").strip()
    brief = f"{task.get('title', '')}\n{task.get('brief', '')}".lower()
    add = lambda sev, msg: out.append({"rule": msg, "severity": sev})
    if len(r) < 40:
        add("fix", "The result is empty or almost empty.")
    if "[clipped]" in r:
        add("fix", "The result contains clipped tool output instead of finished text.")
    last = r.splitlines()[-1].strip() if r else ""
    if len(r) > 300 and len(last.split()) > 8 and re.search(r"[A-Za-z0-9,]$", last):
        add("warn", "The result may be cut off: it ends mid-sentence.")
    low = r.lower()

    if agent.get("dept") in ("Research", "Executive") or agent["id"] in ("valuation", "forensics", "markets_writer"):
        if "yahoo" in low or "yfinance" in low:
            add("fix", "Uses Yahoo Finance. Numbers must come from company filings (10-K, 10-Q, 8-K, proxy).")
        if re.search(r"\b(8-k|10-k|10-q|filing|edgar)\b", brief) and "sec.gov" not in low:
            add("fix", "The brief asks for SEC filings but no sec.gov source link is cited. Cite the filing URL and accession number.")

    if agent["id"] == "cover_letters":
        head = r[:400]
        if "anthony khaimov" not in head.lower():
            add("fix", "The letter must start with the header: Anthony Khaimov, phone, email.")
        if not re.search(r"\(?\d{3}\)?[-. ]?\d{3}[-. ]\d{4}", head) or "@" not in head:
            add("fix", "The header needs the phone number and email from the profile.")
        if not re.search(r"(?m)^\s*([_\-—=]{8,}|\*\*\*|---)\s*$", r[:600]):
            add("fix", "Put a divider line under the header.")
        if not re.search(r"Dear [^\n,]{2,60} Team,", r):
            add("fix", 'Open with "Dear [Company] Team,".')
        for p in BANNED:
            if p in low:
                add("fix", f'Remove the banned phrase "{p}".')
        if "hockey" not in low:
            add("fix", "Include the short semi-pro hockey paragraph.")
        elif "same standard i hold myself to on every team" not in low:
            add("warn", 'The hockey paragraph should close on "the same standard I hold myself to on every team".')
        if "quantum computing roadmap" not in low:
            add("fix", "Include the Quantum Computing Roadmap and presenting it to the Board.")
        if "blockchain technology club" in low and not re.search(r"fintech|blockchain|crypto|digital asset", brief):
            add("fix", "Leave out the Blockchain Technology Club; it only belongs in FinTech letters.")
        m = re.search(r"Dear .*?(Sincerely|Best regards|Thank you,)", r, re.S)
        words = len((m.group(0) if m else r).split())
        if words > 470:
            add("fix", f"Too long for one page (about {words} words). Cut to 420 or fewer.")
    return out


def run(agent, task, result, cite=True):
    rep = {"rules": rules(agent, task, result)}
    if cite and agent.get("dept") != "Career":
        try:
            rep["citations"] = citations(result)
        except Exception as e:
            rep["citations"] = {"error": f"{type(e).__name__}: {e}"}
    return rep


def for_tester(rep):
    """Short text block for the tester's prompt."""
    if not rep:
        return ""
    lines = ["## Automatic checks (done in code before you)"]
    for x in rep.get("rules", []):
        lines.append(f"- [{x['severity']}] {x['rule']}")
    c = rep.get("citations") or {}
    if c.get("claims"):
        lines.append(f"- Citation check: {citation_summary(c)}.")
        for s in c.get("sources", []):
            if not s["ok"]:
                lines.append(f"  - Source didn't open: {s['url']} ({s.get('error', '')})")
        for u in c.get("unmatched", [])[:12]:
            lines.append(f"  - Not found in any cited source: {u['value']} (…{u['context']}…)")
        if c.get("note"):
            lines.append(f"  - {c['note']}")
        lines.append("Numbers not found may be derived (growth rates, sums) or rounded differently. "
                     "Check the unmatched ones first; fail the work if any of them is wrong or unsupported.")
    if len(lines) == 1:
        lines.append("- Nothing flagged.")
    return "\n".join(lines)


if __name__ == "__main__":
    import sys
    print(json.dumps(citations(sys.stdin.read()), indent=1))
