"""Real tools the agents can call. Each tool = JSON schema for Claude + a Python function."""

import datetime as dt
import ipaddress
import json
import os
import re
import shlex
import socket
import subprocess
from functools import lru_cache
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from . import config

WEB_SEARCH = {"type": "web_search_20250305", "name": "web_search", "max_uses": config.WEB_SEARCH_MAX_USES}
BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"
TOOLS = {}


def tool(name, description, props=None, required=None):
    def wrap(fn):
        TOOLS[name] = {
            "schema": {"name": name, "description": description,
                       "input_schema": {"type": "object", "properties": props or {}, "required": required or []}},
            "fn": fn,
        }
        return fn
    return wrap


def _clip(text, n=7000):
    text = str(text)
    return text if len(text) <= n else text[:n] + f"\n…[clipped {len(text) - n} chars]"


# ---------------------------------------------------------------- web
def _public_url(url):
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError("Only http(s) URLs")
    for info in socket.getaddrinfo(p.hostname, None):
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        if not ip.is_global:
            raise ValueError("Private network addresses are blocked")


def _get(url, **kw):
    # Follow redirects by hand so every hop is checked, not just the first URL.
    for _ in range(6):
        _public_url(url)
        host = urlparse(url).hostname or ""
        ua = config.SEC_USER_AGENT if host.endswith("sec.gov") else BROWSER_UA
        if host.endswith("sec.gov") and not ua:
            raise RuntimeError("Set SEC_USER_AGENT in .env (SEC requires a name and email)")
        r = requests.get(url, headers={"User-Agent": ua, "Accept-Encoding": "gzip, deflate"}, timeout=30,
                         allow_redirects=False, **kw)
        if r.is_redirect and r.headers.get("location"):
            url = urljoin(url, r.headers["location"])
            continue
        r.raise_for_status()
        return r
    raise ValueError("Too many redirects")


@tool("fetch_url", "Fetch a web page or SEC document and return readable text. Use start to page through long documents.",
      {"url": {"type": "string"}, "start": {"type": "integer", "description": "Character offset, default 0"}}, ["url"])
def fetch_url(url, start=0):
    _public_url(url)
    r = _get(url)
    ctype = r.headers.get("content-type", "")
    if "json" in ctype:
        text = json.dumps(r.json(), indent=1)
    elif "html" in ctype or "<html" in r.text[:500].lower():
        soup = BeautifulSoup(r.text, "html.parser")
        for t in soup(["script", "style", "noscript"]):
            t.decompose()
        text = re.sub(r"\n\s*\n+", "\n\n", soup.get_text("\n"))
    else:
        text = r.text
    start = max(0, int(start or 0))
    chunk = text[start:start + 6000]
    more = f"\n\n[showing {start}-{start + len(chunk)} of {len(text)} chars; call again with start={start + len(chunk)} for more]" if start + len(chunk) < len(text) else ""
    return chunk + more


# ---------------------------------------------------------------- SEC EDGAR
@lru_cache(maxsize=1)
def _ticker_map():
    data = _get("https://www.sec.gov/files/company_tickers.json").json()
    return {v["ticker"].upper(): (str(v["cik_str"]).zfill(10), v["title"]) for v in data.values()}


def _cik(ticker):
    t = ticker.upper().strip()
    if t not in _ticker_map():
        raise ValueError(f"Unknown ticker {ticker}")
    return _ticker_map()[t]


@tool("sec_lookup", "Look up a company's SEC CIK and legal name from its ticker.", {"ticker": {"type": "string"}}, ["ticker"])
def sec_lookup(ticker):
    cik, name = _cik(ticker)
    return {"ticker": ticker.upper(), "cik": cik, "name": name}


@tool("sec_filings", "List a company's recent SEC filings with direct document URLs.",
      {"ticker": {"type": "string"}, "form": {"type": "string", "description": "10-K, 10-Q, 8-K, DEF 14A… (optional)"},
       "count": {"type": "integer"}}, ["ticker"])
def sec_filings(ticker, form=None, count=8):
    cik, name = _cik(ticker)
    rec = _get(f"https://data.sec.gov/submissions/CIK{cik}.json").json()["filings"]["recent"]
    out = []
    for i, f in enumerate(rec["form"]):
        if form and f.upper() != form.upper():
            continue
        acc = rec["accessionNumber"][i]
        out.append({"form": f, "filed": rec["filingDate"][i], "period": rec["reportDate"][i], "accession": acc,
                    "url": f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/{rec['primaryDocument'][i]}"})
        if len(out) >= int(count or 8):
            break
    return {"company": name, "filings": out}


METRICS = {
    "revenue": ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet"],
    "operating_income": ["OperatingIncomeLoss"],
    "net_income": ["NetIncomeLoss"],
    "operating_cash_flow": ["NetCashProvidedByUsedInOperatingActivities"],
    "capex": ["PaymentsToAcquirePropertyPlantAndEquipment"],
    "depreciation_amortization": ["DepreciationDepletionAndAmortization", "DepreciationAndAmortization"],
    "stock_comp": ["ShareBasedCompensation"],
    "cash": ["CashAndCashEquivalentsAtCarryingValue"],
    "total_debt_long_term": ["LongTermDebt", "LongTermDebtNoncurrent"],
    "total_assets": ["Assets"],
    "total_liabilities": ["Liabilities"],
    "equity": ["StockholdersEquity"],
    "diluted_shares": ["WeightedAverageNumberOfDilutedSharesOutstanding"],
    "interest_expense": ["InterestExpense", "InterestExpenseNonoperating"],
    "income_tax": ["IncomeTaxExpenseBenefit"],
}


@tool("sec_financials", "Annual figures from the company's own XBRL filings (10-K), last 5 fiscal years, each with its accession number. "
      "Metrics: " + ", ".join(METRICS), {"ticker": {"type": "string"},
      "metrics": {"type": "array", "items": {"type": "string"}, "description": "Ask only for what you need. Defaults to a core set."}}, ["ticker"])
def sec_financials(ticker, metrics=None):
    metrics = metrics or ["revenue", "operating_income", "net_income", "operating_cash_flow", "capex", "cash", "total_debt_long_term", "diluted_shares"]
    cik, name = _cik(ticker)
    facts = _get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json").json()["facts"].get("us-gaap", {})
    out = {}
    for m in metrics:
        for tag in METRICS.get(m, [m]):
            units = facts.get(tag, {}).get("units", {})
            series = units.get("USD") or units.get("shares") or []
            rows = {}
            for e in series:
                frame = e.get("frame", "")
                if e.get("form") in ("10-K", "10-K/A") and (re.fullmatch(r"CY\d{4}", frame) or re.fullmatch(r"CY\d{4}Q4I", frame)):
                    rows[frame[2:6]] = {"value": e["val"], "period_end": e["end"], "accession": e["accn"], "form": e["form"]}
            if rows:
                out[m] = {"tag": tag, "by_year": dict(sorted(rows.items())[-5:])}
                break
        else:
            out[m] = "not reported under standard tags; check the filing text"
    return {"company": name, "source": "SEC XBRL company facts (from the company's 10-K filings)", "metrics": out}


@tool("dcf", "Run a discounted cash flow. Returns the projection table and value per share.",
      {"fcf0": {"type": "number", "description": "Base-year free cash flow"},
       "growth": {"type": "array", "items": {"type": "number"}, "description": "Yearly growth rates, e.g. [0.06,0.05,0.05,0.04,0.04]"},
       "wacc": {"type": "number"}, "terminal_growth": {"type": "number"},
       "net_debt": {"type": "number", "description": "Debt minus cash"}, "shares": {"type": "number"}},
      ["fcf0", "growth", "wacc", "terminal_growth", "net_debt", "shares"])
def dcf(fcf0, growth, wacc, terminal_growth, net_debt, shares):
    if wacc <= terminal_growth:
        raise ValueError("WACC must be above terminal growth")
    rows, fcf, pv_sum = [], fcf0, 0.0
    for i, g in enumerate(growth, 1):
        fcf *= 1 + g
        pv = fcf / (1 + wacc) ** i
        pv_sum += pv
        rows.append({"year": i, "growth": g, "fcf": round(fcf), "pv": round(pv)})
    tv = fcf * (1 + terminal_growth) / (wacc - terminal_growth)
    pv_tv = tv / (1 + wacc) ** len(growth)
    ev = pv_sum + pv_tv
    equity = ev - net_debt
    return {"projection": rows, "terminal_value": round(tv), "pv_terminal": round(pv_tv), "enterprise_value": round(ev),
            "equity_value": round(equity), "value_per_share": round(equity / shares, 2),
            "terminal_share_of_ev": round(pv_tv / ev, 3)}


# ---------------------------------------------------------------- security
@tool("nvd_recent", "Recent CVEs from the NIST National Vulnerability Database matching a keyword.",
      {"keyword": {"type": "string"}, "days": {"type": "integer", "description": "Look-back window, max 30"}}, ["keyword"])
def nvd_recent(keyword, days=7):
    end = dt.datetime.utcnow()
    start = end - dt.timedelta(days=min(int(days or 7), 30))
    f = "%Y-%m-%dT%H:%M:%S.000"
    r = requests.get("https://services.nvd.nist.gov/rest/json/cves/2.0", timeout=40, params={
        "keywordSearch": keyword, "pubStartDate": start.strftime(f), "pubEndDate": end.strftime(f), "resultsPerPage": 12})
    r.raise_for_status()
    out = []
    for v in r.json().get("vulnerabilities", []):
        c = v["cve"]
        metrics = c.get("metrics", {})
        score = None
        for k in ("cvssMetricV31", "cvssMetricV40", "cvssMetricV30"):
            if metrics.get(k):
                score = metrics[k][0]["cvssData"].get("baseScore")
                break
        desc = next((d["value"] for d in c.get("descriptions", []) if d["lang"] == "en"), "")
        out.append({"id": c["id"], "published": c["published"][:10], "cvss": score, "summary": desc[:180],
                    "url": f"https://nvd.nist.gov/vuln/detail/{c['id']}"})
    return out


def _rpc(method, params=None):
    r = requests.post(config.SOLANA_RPC_URL, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or []}, timeout=30)
    r.raise_for_status()
    j = r.json()
    if "error" in j:
        raise RuntimeError(j["error"])
    return j["result"]


@tool("validator_status", "Health of the configured Solana validator: delinquency, vote lag, stake, commission, epoch.")
def validator_status():
    if not config.VALIDATOR_VOTE_PUBKEY:
        return "VALIDATOR_VOTE_PUBKEY is not set in .env"
    va = _rpc("getVoteAccounts", [{"votePubkey": config.VALIDATOR_VOTE_PUBKEY}])
    slot = _rpc("getSlot")
    epoch = _rpc("getEpochInfo")
    for state in ("current", "delinquent"):
        for v in va.get(state, []):
            if v["votePubkey"] == config.VALIDATOR_VOTE_PUBKEY:
                return {"rpc": config.SOLANA_RPC_URL, "delinquent": state == "delinquent", "identity": v["nodePubkey"],
                        "activated_stake_sol": v["activatedStake"] / 1e9, "commission": v["commission"],
                        "last_vote": v["lastVote"], "current_slot": slot, "vote_lag_slots": slot - v["lastVote"],
                        "epoch": epoch["epoch"], "epoch_progress": round(epoch["slotIndex"] / epoch["slotsInEpoch"], 3)}
    return {"rpc": config.SOLANA_RPC_URL, "found": False, "note": "Vote account not in current or delinquent sets (no stake or wrong cluster?)"}


def _safe_child(base: Path, name: str) -> Path:
    p = (base / name).resolve()
    if base.resolve() not in p.parents and p != base.resolve():
        raise ValueError("Path escapes the allowed folder")
    return p


@tool("list_contracts", "List Solidity files in the contracts folder.")
def list_contracts():
    if not config.CONTRACTS_DIR.exists():
        return f"Contracts folder {config.CONTRACTS_DIR} does not exist. Put .sol files there."
    return [str(p.relative_to(config.CONTRACTS_DIR)) for p in config.CONTRACTS_DIR.rglob("*.sol")][:200]


@tool("read_contract", "Read a Solidity file from the contracts folder (with line numbers).", {"name": {"type": "string"}}, ["name"])
def read_contract(name):
    p = _safe_child(config.CONTRACTS_DIR, name)
    lines = p.read_text(errors="replace").splitlines()
    return _clip("\n".join(f"{i + 1:4d}  {l}" for i, l in enumerate(lines)), 40000)


@tool("run_solguard", "Run the SolGuard static analyzer on a contract from the contracts folder.", {"name": {"type": "string"}}, ["name"])
def run_solguard(name):
    if not config.SOLGUARD_CMD:
        return "SOLGUARD_CMD is not set in .env, so audit by reading the contract yourself."
    p = _safe_child(config.CONTRACTS_DIR, name)
    r = _run_template(config.SOLGUARD_CMD, "{file}", str(p), timeout=900)
    return _clip(f"exit {r.returncode}\n{r.stdout}\n{r.stderr}", 30000)


def _run_template(template, key, value, timeout):
    """Run a command from .env with one placeholder filled in, without a shell,
    so the value can never be read as extra commands (cmd.exe ignores shlex quoting)."""
    parts = shlex.split(template, posix=os.name != "nt")
    parts = [os.path.expanduser(t.strip('"')) for t in parts]
    if not any(key in t for t in parts):
        raise ValueError(f"The command template must contain {key}")
    args = [t.replace(key, value) for t in parts]
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout)


# ---------------------------------------------------------------- engineering
def _repo(name):
    if name not in config.REPOS:
        raise ValueError(f"Unknown repo {name}. Known: {', '.join(config.REPOS) or 'none (set REPOS in .env)'}")
    return config.REPOS[name]


def _git(repo, *args):
    r = subprocess.run(["git", "-C", str(_repo(repo)), *args], capture_output=True, text=True, timeout=60)
    return _clip(r.stdout or r.stderr, 20000)


@tool("list_repos", "List the code repositories the company may work on.")
def list_repos():
    return {k: str(v) for k, v in config.REPOS.items()} or "No repos configured (set REPOS in .env)."


@tool("git_log", "Recent commits in a repo.", {"repo": {"type": "string"}}, ["repo"])
def git_log(repo):
    return _git(repo, "log", "--oneline", "-n", "20")


@tool("git_status", "Uncommitted changes in a repo.", {"repo": {"type": "string"}}, ["repo"])
def git_status(repo):
    return _git(repo, "status", "--short", "--branch")


@tool("git_diff", "Diff of a repo: uncommitted changes, or against a ref like HEAD~1.",
      {"repo": {"type": "string"}, "ref": {"type": "string"}}, ["repo"])
def git_diff(repo, ref=None):
    if ref and (ref.startswith("-") or not re.fullmatch(r"[\w./~^@{}-]{1,100}", ref)):
        raise ValueError("Not a valid git ref")
    return _git(repo, "diff", *([ref] if ref else []), "--")


@tool("read_repo_file", "Read a file inside a repo.", {"repo": {"type": "string"}, "path": {"type": "string"}}, ["repo", "path"])
def read_repo_file(repo, path):
    return _clip(_safe_child(_repo(repo), path).read_text(errors="replace"), 30000)


@tool("skyrender_render", "Render a sky target (e.g. m42, m51, 'NGC 7000') with skyrender.", {"target": {"type": "string"}}, ["target"])
def skyrender_render(target):
    if not re.fullmatch(r"[\w .+-]{1,64}", target):
        raise ValueError("Targets may only use letters, numbers, spaces and . + - _")
    r = _run_template(config.SKYRENDER_CMD, "{target}", target, timeout=1200)
    return {"exit": r.returncode, "output": _clip(r.stdout + r.stderr, 6000), "latest_renders": list_renders(3)}


@tool("list_renders", "Most recent skyrender images.", {"count": {"type": "integer"}})
def list_renders(count=8):
    d = config.SKYRENDER_OUTPUT_DIR
    if not d.exists():
        return f"{d} does not exist (set SKYRENDER_OUTPUT_DIR)"
    files = sorted((p for p in d.rglob("*") if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".tif", ".fits")),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    return [str(p) for p in files[: int(count or 8)]]


# ---------------------------------------------------------------- career
@tool("read_profile", "Anthony's career profile, background and cover-letter rules.")
def read_profile():
    p = config.PROFILE_FILE
    return p.read_text(encoding="utf-8") if p.exists() else f"No profile file at {p}. Copy profile.example.md to profile.md and fill it in."


read_profile.max_chars = 30000


# ---------------------------------------------------------------- side effects (run only after owner approval)
def send_telegram(chat, text):
    if not config.TELEGRAM_BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set")
    r = requests.post(f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/sendMessage",
                      json={"chat_id": chat, "text": text, "disable_web_page_preview": True}, timeout=30)
    r.raise_for_status()
    return r.json()


def send_telegram_file(chat, filename, data, caption=""):
    r = requests.post(f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/sendDocument",
                      data={"chat_id": chat, "caption": caption[:1000]}, files={"document": (filename, data)}, timeout=60)
    r.raise_for_status()
    return r.json()


def run_claude_code(repo, prompt):
    r = subprocess.run([config.CLAUDE_CODE_CMD, "-p", prompt, "--output-format", "json",
                        "--permission-mode", "acceptEdits", "--max-turns", "40"],
                       cwd=str(_repo(repo)), capture_output=True, text=True, timeout=3600)
    try:
        j = json.loads(r.stdout)
        return _clip(j.get("result") or r.stdout, 20000)
    except json.JSONDecodeError:
        return _clip(f"exit {r.returncode}\n{r.stdout}\n{r.stderr}", 20000)


APPROVAL_KINDS = {
    "telegram_post": "Send a Telegram message. payload: {\"channel\": one of " + "|".join(config.TELEGRAM_CHANNELS or {"announcements": ""}) + ", \"text\": the full message}",
    "claude_code": "Run Claude Code in a repo. payload: {\"repo\": repo name, \"prompt\": the full instruction}",
}


def validate_approval(kind, payload):
    if kind == "telegram_post":
        if payload.get("channel") not in config.TELEGRAM_CHANNELS:
            raise ValueError(f"Unknown channel. Configured: {', '.join(config.TELEGRAM_CHANNELS) or 'none (set TELEGRAM_CHANNELS)'}")
        if not payload.get("text"):
            raise ValueError("payload.text is required")
    elif kind == "claude_code":
        _repo(payload.get("repo", ""))
        if not payload.get("prompt"):
            raise ValueError("payload.prompt is required")
    else:
        raise ValueError(f"Unknown kind {kind}. Allowed: {', '.join(APPROVAL_KINDS)}")


def execute_approval(approval):
    kind, payload = approval["kind"], approval["payload"]
    if kind == "telegram_post":
        send_telegram(config.TELEGRAM_CHANNELS[payload["channel"]], payload["text"])
        return f"Posted to {payload['channel']}."
    if kind == "claude_code":
        return "Claude Code finished:\n\n" + run_claude_code(payload["repo"], payload["prompt"])
    raise ValueError(f"Unknown approval kind {kind}")
