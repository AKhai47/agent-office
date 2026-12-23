import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def env(key, default=None):
    v = os.environ.get(key)
    return default if v is None or v.strip() == "" else v.strip()


def env_map(key):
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
    "boss": env("MODEL_BOSS", "claude-sonnet-5-5"),
    "head": env("MODEL_HEAD", "claude-haiku-5-5"),
    "worker": env("MODEL_WORKER", "claude-sonnet-5-5"),
    "fast": env("MODEL_FAST", "claude-haiku-5-5"),
}
MAX_PARALLEL = int(env("MAX_PARALLEL", "6"))
MAX_REVIEW_ROUNDS = int(env("MAX_REVIEW_ROUNDS", "1"))
DAILY_TOKEN_BUDGET = int(env("DAILY_TOKEN_BUDGET", "1500000"))
TOOL_RESULT_CHARS = int(env("TOOL_RESULT_CHARS", "7000"))
WEB_SEARCH_MAX_USES = int(env("WEB_SEARCH_MAX_USES", "2"))
TEST_RATE = float(env("TEST_RATE", "1.0"))
MAX_RETRIES_AFTER_FAIL = int(env("MAX_RETRIES_AFTER_FAIL", "1"))
TIMEZONE = env("TIMEZONE", "America/New_York")

OUTPUT_DIR = Path(env("OUTPUT_DIR", str(ROOT / "outputs"))).expanduser()
PROFILE_FILE = Path(env("PROFILE_FILE", str(ROOT / "profile.md"))).expanduser()

SEC_USER_AGENT = env("SEC_USER_AGENT")

CONTRACTS_DIR = Path(env("CONTRACTS_DIR", str(ROOT / "contracts"))).expanduser()
SOLGUARD_CMD = env("SOLGUARD_CMD")

SKYRENDER_CMD = env("SKYRENDER_CMD", "skyrender {target}")
SKYRENDER_OUTPUT_DIR = Path(env("SKYRENDER_OUTPUT_DIR", str(ROOT / "renders"))).expanduser()

REPOS = {k: Path(v).expanduser() for k, v in env_map("REPOS").items()}
CLAUDE_CODE_CMD = env("CLAUDE_CODE_CMD", "claude")

TELEGRAM_BOT_TOKEN = env("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHANNELS = env_map("TELEGRAM_CHANNELS")
OWNER_TELEGRAM_CHAT_ID = env("OWNER_TELEGRAM_CHAT_ID")
OPEN_REPORTS = env("OPEN_REPORTS", "1") == "1"
TASK_TOKEN_LIMIT = int(env("TASK_TOKEN_LIMIT", "800000"))
MODEL_INPUT_PRICES = __import__("json").loads(env("MODEL_INPUT_PRICES", "{}") or "{}")

SOLANA_RPC_URL = env("SOLANA_RPC_URL", "https://api.testnet.solana.com")
VALIDATOR_VOTE_PUBKEY = env("VALIDATOR_VOTE_PUBKEY")


def check():
    missing = [k for k in ("SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "ANTHROPIC_API_KEY") if not globals().get(k)]
    if missing:
        raise SystemExit(f"Missing in .env: {', '.join(missing)}")
