import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def env(key, default=None):
    v = os.environ.get(key)
    return default if v is None or v.strip() == "" else v.strip()


def env_map(key):
    """Parse 'name=value;name2=value2' into a dict."""
    out = {}
    for part in (env(key, "") or "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


SUPABASE_URL = env("SUPABASE_URL")
SUPABASE_SERVICE_ROLE_KEY = env("SUPABASE_SERVICE_ROLE_KEY")
ANTHROPIC_API_KEY = env("ANTHROPIC_API_KEY")

MODELS = {
    "boss": env("MODEL_BOSS", "claude-sonnet-5-5"),      # Chief of Staff only
    "head": env("MODEL_HEAD", "claude-haiku-5-5"),       # department heads + HR: routing and review
    "worker": env("MODEL_WORKER", "claude-sonnet-5-5"),  # analysis-heavy workers
    "fast": env("MODEL_FAST", "claude-haiku-5-5"),       # simple workers + testers
}
MAX_PARALLEL = int(env("MAX_PARALLEL", "6"))
MAX_REVIEW_ROUNDS = int(env("MAX_REVIEW_ROUNDS", "1"))
# Price-weighted tokens per day (cache reads count 0.1x, output 5x). The company stops taking new work after this.
DAILY_TOKEN_BUDGET = int(env("DAILY_TOKEN_BUDGET", "1500000"))
TOOL_RESULT_CHARS = int(env("TOOL_RESULT_CHARS", "7000"))
WEB_SEARCH_MAX_USES = int(env("WEB_SEARCH_MAX_USES", "2"))
TEST_RATE = float(env("TEST_RATE", "1.0"))            # share of worker results a tester checks (0-1)
MAX_RETRIES_AFTER_FAIL = int(env("MAX_RETRIES_AFTER_FAIL", "1"))
TIMEZONE = env("TIMEZONE", "America/New_York")

OUTPUT_DIR = Path(env("OUTPUT_DIR", str(ROOT / "outputs"))).expanduser()
PROFILE_FILE = Path(env("PROFILE_FILE", str(ROOT / "profile.md"))).expanduser()

SEC_USER_AGENT = env("SEC_USER_AGENT")  # e.g. "Your Name you@example.com" (SEC requires a contact)

CONTRACTS_DIR = Path(env("CONTRACTS_DIR", str(ROOT / "contracts"))).expanduser()
SOLGUARD_CMD = env("SOLGUARD_CMD")  # e.g. python ~/code/solguard/cli.py {file}

SKYRENDER_CMD = env("SKYRENDER_CMD", "skyrender {target}")
SKYRENDER_OUTPUT_DIR = Path(env("SKYRENDER_OUTPUT_DIR", "~/skyrender/gallery")).expanduser()

REPOS = {k: Path(v).expanduser() for k, v in env_map("REPOS").items()}  # name=path;name2=path
CLAUDE_CODE_CMD = env("CLAUDE_CODE_CMD", "claude")

TELEGRAM_BOT_TOKEN = env("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHANNELS = env_map("TELEGRAM_CHANNELS")  # name=@channel;name2=-100123...
OWNER_TELEGRAM_CHAT_ID = env("OWNER_TELEGRAM_CHAT_ID")  # optional: approvals and finished reports on your phone
OPEN_REPORTS = env("OPEN_REPORTS", "1") == "1"  # open each finished report in your browser
TASK_TOKEN_LIMIT = int(env("TASK_TOKEN_LIMIT", "800000"))  # price-weighted tokens one request may use, all agents together
# Optional, for a $ estimate on reports: $ per million input tokens for each model, e.g. {"claude-sonnet-5-5": 3}
MODEL_INPUT_PRICES = __import__("json").loads(env("MODEL_INPUT_PRICES", "{}") or "{}")

SOLANA_RPC_URL = env("SOLANA_RPC_URL", "https://api.testnet.solana.com")
VALIDATOR_VOTE_PUBKEY = env("VALIDATOR_VOTE_PUBKEY")


def check():
    missing = [k for k in ("SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "ANTHROPIC_API_KEY") if not globals().get(k)]
    if missing:
        raise SystemExit(f"Missing in .env: {', '.join(missing)}")
