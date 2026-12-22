"""
Runs the agent company. Start it with:  python -m company.runner

It watches the Supabase `tasks` table, hands each task to the right agent, lets managers delegate
and review, sends every worker result to its team's tester, sends failures to HR (who warns or fires),
pauses side effects for your approval, and keeps the office updated in real time.
"""

import datetime as dt
import json
import logging
import random
import re
import signal
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo

from supabase import create_client

from . import brain, checks, config, org, tools

log = logging.getLogger("company")
TERMINAL = {"done", "failed", "rejected", "cancelled"}
STATE_FILE = config.ROOT / ".runner_state.json"
TZ = ZoneInfo(config.TIMEZONE)
_local = threading.local()
_stop = threading.Event()
_tok_lock = threading.Lock()
LIVE = {}  # agent id -> {strikes, generation, persona_override} from the database


# ---------------------------------------------------------------- database helpers
def db():
    if not hasattr(_local, "c"):
        _local.c = create_client(config.SUPABASE_URL, config.SUPABASE_SERVICE_ROLE_KEY)
    return _local.c


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def set_agent(aid, **kw):
    kw["updated_at"] = now()
    if kw.get("detail"):
        kw["detail"] = str(kw["detail"])[:240]
    if kw.get("task"):
        kw["task"] = str(kw["task"])[:200]
    db().table("agents").update(kw).eq("id", aid).execute()


def event(aid, tid, kind, text):
    try:
        db().table("events").insert({"agent_id": aid, "task_id": tid, "kind": kind, "text": str(text)[:500]}).execute()
    except Exception:
        log.exception("event insert failed")


def update_task(tid, **kw):
    kw["updated_at"] = now()
    return db().table("tasks").update(kw).eq("id", tid).execute().data


def get_task(tid):
    r = db().table("tasks").select("*").eq("id", tid).limit(1).execute().data
    return r[0] if r else None


def refresh_live():
    for r in db().table("agents").select("id,strikes,generation,persona_override").execute().data:
        LIVE[r["id"]] = r


# ---------------------------------------------------------------- local state (schedules, daily tokens)
def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def save_state(s):
    STATE_FILE.write_text(json.dumps(s, indent=1))


STATE = load_state()


def today():
    return dt.datetime.now(TZ).date().isoformat()


def add_tokens(aid, n):
    with _tok_lock:
        if STATE.get("day") != today():
            STATE.update(day=today(), tokens=0, agent_tokens={})
            try:
                db().table("agents").update({"tokens_today": 0}).neq("id", "").execute()
            except Exception:
                pass
        STATE["tokens"] = STATE.get("tokens", 0) + n
        at = STATE.setdefault("agent_tokens", {})
        at[aid] = at.get(aid, 0) + n
        save_state(STATE)
        db().table("agents").update({"tokens_today": at[aid]}).eq("id", aid).execute()


def over_budget():
    return STATE.get("day") == today() and STATE.get("tokens", 0) >= config.DAILY_TOKEN_BUDGET


# ---------------------------------------------------------------- org sync + heartbeat
def sync_org():
    rows = [{"id": a["id"], "name": a["name"], "title": a["title"], "dept": a["dept"], "role": a["role"],
             "reports_to": a["reports_to"], "status": "idle", "task": "", "progress": None, "detail": "",
             "current_task": None, "updated_at": now()} for a in org.AGENTS]
    rows.sort(key=lambda r: 0 if not r["reports_to"] else 1 if r["role"] in ("head", "hr") else 2)
    db().table("agents").upsert(rows).execute()
    stuck = db().table("tasks").select("id,status").eq("status", "running").execute().data
    for t in stuck:
        update_task(t["id"], status="queued")
    refresh_live()
    log.info("Org synced: %d agents, %d interrupted tasks re-queued", len(rows), len(stuck))


def code_version():
    try:
        import subprocess
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=config.ROOT, capture_output=True,
                              text=True, timeout=5).stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def heartbeat():
    host = f"{socket.gethostname()} · v{code_version()}"
    while not _stop.is_set():
        try:
            db().table("runner").upsert({"id": 1, "last_seen": now(), "host": host,
                                          "tokens_today": STATE.get("tokens", 0) if STATE.get("day") == today() else 0,
                                          "token_budget": config.DAILY_TOKEN_BUDGET,
                                          "note": "budget reached" if over_budget() else None}).execute()
        except Exception:
            log.warning("heartbeat failed")
        _stop.wait(10)


# ---------------------------------------------------------------- schedules
def tick_schedules():
    local = dt.datetime.now(TZ)
    runs = STATE.setdefault("schedules", {})
    for i, s in enumerate(org.SCHEDULES):
        if not s.get("enabled"):
            continue
        key = f"{i}:{s['agent']}:{s['title']}"
        last = runs.get(key)
        if s.get("every_minutes"):
            due = not last or (time.time() - last) >= s["every_minutes"] * 60
        else:
            hh, mm = map(int, s["daily"].split(":"))
            at = local.replace(hour=hh, minute=mm, second=0, microsecond=0)
            due = local >= at and (not last or dt.datetime.fromtimestamp(last, TZ) < at)
        if due:
            runs[key] = time.time()
            save_state(STATE)
            db().table("tasks").insert({"title": s["title"], "brief": s.get("brief", ""), "assignee": s["agent"],
                                        "created_by": "schedule"}).execute()


# ---------------------------------------------------------------- prompts
RULES = """
Company rules:
- Work for Anthony Khaimov. Be direct and concise; no filler.
- Never invent facts, numbers, links or quotes. Cite sources (URL, or SEC form + accession number).
  A tester checks every result for hallucinations; agents who make things up get retrained.
- Be token-efficient: plan before using tools, use the fewest tool calls that answer the brief, request only the
  data you need, and stop as soon as you have enough.
- Side effects are things that leave the company: Telegram or social posts, emails or messages to real people,
  and running code. Those go through request_approval; if you don't have that tool, hand the job to the
  department that owns it. Internal work is not a side effect: delegating, drafting, and posting company memos
  to your own agents happen right away with no approval.
- Today is {today} ({tz}).
"""


MEMO_FILE = config.OUTPUT_DIR / "memos.json"
_memo_lock = threading.Lock()


def load_memos():
    try:
        return json.loads(MEMO_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []


def save_memo(by, title, body):
    with _memo_lock:
        memos = load_memos()
        memos.append({"id": f"m{int(time.time() * 1000)}", "at": now(), "by": by, "title": title.strip()[:120], "body": body.strip()[:2500]})
        MEMO_FILE.parent.mkdir(parents=True, exist_ok=True)
        MEMO_FILE.write_text(json.dumps(memos[-20:], indent=1), encoding="utf-8")
        with open(MEMO_FILE.with_suffix(".md"), "a", encoding="utf-8") as f:
            f.write(f"\n## {title.strip()}\n_{stamp()} · {org.BY_ID.get(by, {}).get('name', by)}_\n\n{body.strip()}\n")


READS_FILE = config.OUTPUT_DIR / "memo_reads.json"


def memo_id(m):
    return m.get("id") or m["at"]


def load_reads():
    try:
        return json.loads(READS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def mark_memos_read(agent, tid):
    """Receipt: the memos were in this agent's instructions on a run that reached the model."""
    memos = load_memos()[-3:]
    if not memos:
        return
    fresh = []
    with _memo_lock:
        reads = load_reads()
        for m in memos:
            got = reads.setdefault(memo_id(m), {})
            if agent["id"] not in got:
                got[agent["id"]] = now()
                fresh.append(m)
        if fresh:
            READS_FILE.parent.mkdir(parents=True, exist_ok=True)
            READS_FILE.write_text(json.dumps(reads, indent=1), encoding="utf-8")
    for m in fresh:
        event(agent["id"], tid, "memo_read", f"Read memo: {m['title']}")


ACKS_FILE = config.OUTPUT_DIR / "memo_acks.json"


def quick_reply(agent, prompt, max_tokens=160, task=None):
    """One cheap call with the agent's real instructions (memos included)."""
    resp = brain.client().messages.create(model=config.MODELS["fast"], max_tokens=max_tokens,
                                          system=[{"type": "text", "text": system_prompt(agent)}],
                                          messages=[{"role": "user", "content": prompt}])
    add_tokens(agent["id"], resp.usage.input_tokens + 5 * resp.usage.output_tokens)
    charge(task, resp.usage.input_tokens + 5 * resp.usage.output_tokens, config.MODELS["fast"])
    text = "".join(getattr(b, "text", "") for b in resp.content).strip()
    audit(f"{agent['name']} replied (model call {resp.id}, {resp.usage.output_tokens} tokens out)", prompt, text)
    return text


AUDIT_FILE = config.OUTPUT_DIR / "audit" / "replies.md"
_audit_lock = threading.Lock()


def audit(head, asked, answer):
    """Raw record of every message and reply, written by the runner straight from the API response."""
    try:
        with _audit_lock:
            AUDIT_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(AUDIT_FILE, "a", encoding="utf-8") as f:
                f.write(f"\n## {stamp()} · {head}\n**Asked:** {asked[:400]}\n\n**Reply:** {answer}\n")
    except Exception:
        log.warning("audit write failed")


def ack_memo(agent, memo):
    return quick_reply(agent, f"Leadership just posted the company memo \"{memo['title']}\" (it is in your instructions). "
                              "Acknowledge it in one sentence, in your own words: what it changes about how you work. No preamble.", 120)


def load_acks():
    try:
        return json.loads(ACKS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


_rolling = set()


def rollcall(memo):
    """Deliver a memo to every agent right away; each one answers in its own words."""
    mid = memo_id(memo)
    try:
        got = load_reads().get(mid, {})
        team = [a for a in org.AGENTS if a["id"] != memo.get("by") and a["id"] not in got]
        if not team:
            return
        log.info("Memo roll call: %s (%d agents)", memo["title"], len(team))
        fails = []

        def one(a):
            if _stop.is_set():
                return
            try:
                text = ack_memo(a, memo)
                mark_memos_read(a, None)
                with _memo_lock:
                    acks = load_acks()
                    acks.setdefault(mid, {})[a["id"]] = text
                    ACKS_FILE.write_text(json.dumps(acks, indent=1), encoding="utf-8")
                event(a["id"], None, "memo_ack", f"{memo['title']}: {text}")
            except Exception as e:
                fails.append(a["id"])
                log.exception("roll call failed for %s", a["id"])
                event(a["id"], None, "error", f"Couldn't deliver memo \"{memo['title']}\": {type(e).__name__}: {e}")
        with ThreadPoolExecutor(4) as ex:
            list(ex.map(one, team))
        total = len([a for a in org.AGENTS if a["id"] != memo.get("by")])
        have = len(load_reads().get(mid, {}))
        event(memo.get("by") or "ceo", None, "info", f"Memo \"{memo['title']}\" delivered to {have} of {total} agents"
              + (f"; {len(fails)} failed, retrying shortly" if fails else ""))
    finally:
        _rolling.discard(mid)


def pending_rollcalls():
    """Memos that still have agents who haven't read them. Retried up to 3 times, 90 seconds apart."""
    out = []
    with _memo_lock:
        memos, reads = load_memos(), load_reads()
        changed = False
        for m in memos[-3:]:
            mid = memo_id(m)
            if mid in _rolling:
                continue
            missing = [a for a in org.AGENTS if a["id"] != m.get("by") and a["id"] not in reads.get(mid, {})]
            if not missing or m.get("tries", 0) >= 3:
                continue
            last = m.get("rollcall")
            if last and (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(last)).total_seconds() < 90:
                continue
            m["rollcall"], m["tries"] = now(), m.get("tries", 0) + 1
            _rolling.add(mid)
            out.append(m)
            changed = True
        if changed:
            MEMO_FILE.write_text(json.dumps(memos[-20:], indent=1), encoding="utf-8")
    return out


def memo_block():
    memos = load_memos()[-3:]
    if not memos:
        return ""
    out = ["Company memos from leadership (standing orders, newest last; follow them):"]
    for m in memos:
        out.append(f"- {m['title']} ({m['at'][:10]}): {m['body'][:700]}")
    return "\n".join(out)


def system_prompt(agent):
    a = agent
    boss = org.BY_ID.get(a["reports_to"]) if a["reports_to"] else None
    lines = [f"You are {a['name']} ({a['title']}) in the {a['dept']} department of Anthony's AI company.",
             a["persona"].strip(), RULES.format(today=dt.datetime.now(TZ).strftime("%A %B %d, %Y"), tz=config.TIMEZONE)]
    style = (LIVE.get(a["id"]) or {}).get("persona_override")
    if style:
        lines.append(f"Your working style (from your last retraining): {style}")
    memos = memo_block()
    if memos:
        lines.append(memos)
    mine = load_lessons().get(a["id"], [])[-6:]
    if mine:
        lines.append("Lessons from Anthony's ratings of your past work (follow them):")
        lines += [f"- {x['text']}" for x in mine]
    if boss and a["role"] != "tester":
        lines.append(f"You report to {boss['name']}.")
    reports = org.reports_of(a["id"])
    if reports and a["role"] in ("ceo", "head"):
        lines.append("Your direct reports (delegate by id):")
        for r in reports:
            lines.append(f"- {r['id']}: {r['name']}, {r['title']}.")
        lines.append("Delegate to as few people as possible, one clear deliverable each. Anything with numbers, filings, "
                     "code, posts or a written deliverable goes to the specialist who owns it: they have the right tools "
                     "and their work is tested. Do it yourself only for a quick question you can answer from what you "
                     "know. Pass every constraint in the request (sources, length, format) into the brief word for word, "
                     "and check the result against them before you finish. Then call finish with your result in Markdown.")
    elif a["role"] == "worker":
        lines.append("When done, call submit with your full result in Markdown (save long reports with save_report first).")
    return "\n".join(lines)


def task_chain(task):
    chain, t, seen = [], task, set()
    while t and t.get("parent_id") and t["parent_id"] not in seen:
        seen.add(t["parent_id"])
        t = get_task(t["parent_id"])
        if t:
            chain.append(t)
    return chain


def owner_history(task, limit=3, hours=48):
    """Recent requests Anthony sent this same agent, so follow-ups like "send it" have context."""
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)).isoformat()
    try:
        rows = db().table("tasks").select("id,title,brief,result,status,approval,created_at") \
            .eq("assignee", task["assignee"]).eq("created_by", "owner").is_("parent_id", "null") \
            .neq("id", task["id"]).lt("created_at", task["created_at"]).gte("created_at", since) \
            .order("created_at", desc=True).limit(limit).execute().data
    except Exception:
        log.exception("history lookup failed")
        return []
    return list(reversed(rows))


def company_feed(task, limit=8, hours=72):
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)).isoformat()
    try:
        rows = db().table("tasks").select("id,title,assignee,updated_at").eq("status", "done") \
            .gte("updated_at", since).neq("id", task["id"]).order("updated_at", desc=True).limit(limit).execute().data
    except Exception:
        log.exception("feed lookup failed")
        return []
    return [f"- {r['id']}: {org.BY_ID.get(r['assignee'], {}).get('name', r['assignee'])}: {r['title'][:120]}" for r in rows]


def user_prompt(task, phase):
    parts = []
    if phase == "work" and not task.get("parent_id") and task.get("created_by") == "owner":
        hist = owner_history(task)
        if hist:
            parts.append("## Your recent conversation with Anthony (oldest first)")
            for h in hist:
                ask = h["title"] if not h.get("brief") else h["brief"]
                parts.append(f"\n**Anthony:** {ask[:800]}\n**You [{h['status']}]:** {(h.get('result') or '(no reply yet)')[:1800]}")
            parts.append("\nHis new message may refer to the conversation above (for example \"approve it\" or \"send it\"). "
                         "If it does, act on that earlier draft directly instead of asking for it again.\n")
    parts.append(f"# Task: {task['title']}")
    if task.get("brief"):
        parts.append(task["brief"])
    if phase == "work" and org.BY_ID.get(task["assignee"], {}).get("role") in ("ceo", "head", "worker"):
        feed = company_feed(task)
        if feed:
            parts.append("\n## Recently finished across the company (read_work(id) if one helps; skip if not)")
            parts.extend(feed)
    chain = task_chain(task)
    if chain:
        parts.append("\n## Context (the bigger request this is part of)")
        for t in reversed(chain):
            parts.append(f"- {t['title']}: {t.get('brief', '')[:400]}")
    if phase == "review":
        kids = db().table("tasks").select("title,assignee,status,result").eq("parent_id", task["id"]).order("created_at").execute().data
        parts.append("\n## Your team's results")
        for k in kids:
            who = org.BY_ID.get(k["assignee"], {}).get("name", k["assignee"])
            parts.append(f"\n### {who}: {k['title']} [{k['status']}]\n{(k.get('result') or '(no result)')[:max(6000, 24000 // max(1, len(kids)))]}")
        if task.get("attempts", 0) < config.MAX_REVIEW_ROUNDS:
            parts.append("\nIf something essential is wrong or missing, delegate one focused follow-up. Otherwise call finish now with the combined result.")
        else:
            parts.append("\nNo more follow-ups. Call finish now with the best combined result, noting any gaps.")
    return "\n".join(parts)


# ---------------------------------------------------------------- per-run tools
class Ctx:
    def __init__(self, agent, task):
        self.agent, self.task = agent, task
        self.result = None
        self.delegated = []
        self.approval = None
        self.artifacts = []
        self.verdict = None
        self.decision = None
        self.consults = 0
        self.messages = 0


CONSULTABLE = [a for a in org.AGENTS if a["role"] in ("head", "worker")
               and any(t == "web_search" or t in tools.TOOLS for t in a["tools"])]


def consult(asker, col, task, question):
    """One colleague answers another's question once, with their own tools, without touching their own work."""
    event(asker["id"], task["id"], "consult", f"Asked {col['name']}: {question}")
    schemas, handlers = toolset(col, Ctx(col, task), "consult")
    prompt = (f"# Quick question from {asker['name']} ({asker['dept']})\n\n{question}\n\n"
              f"They are working on: {task['title']}\n"
              "Answer once and briefly, only from what you know or can check with your tools. Cite sources. "
              "Say plainly if you don't know. Don't do their whole task.")

    def on_step(kind, detail, i):
        if kind != "thinking":
            event(col["id"], task["id"], "tool", detail)
    try:
        text, stats = brain.run(config.MODELS[col["model"]], system_prompt(col), prompt, schemas, handlers, on_step,
                                max_iters=3, max_tokens=800)
    except Exception as e:
        log.exception("consult failed")
        return f"{col['name']} couldn't answer ({type(e).__name__})."
    add_tokens(col["id"], stats["billable"])
    charge(task, stats["billable"], config.MODELS[col["model"]])
    mark_memos_read(col, task["id"])
    event(col["id"], task["id"], "answer", f"Answered {asker['name']}: {text}")
    return text or "(no answer)"


def records_text(agent_id, what="hr_cases"):
    a = org.BY_ID.get(agent_id, {"name": agent_id})
    d = lambda ts: (ts or "")[:16].replace("T", " ")
    if what == "personnel_file":
        p = HR_DIR / "personnel" / f"{agent_id}.md"
        return p.read_text(encoding="utf-8")[-12000:] if p.exists() else f"No personnel file for {a['name']} yet."
    if what == "hr_cases":
        rows = db().table("hr_cases").select("*").eq("agent_id", agent_id).order("created_at").limit(40).execute().data
        if not rows:
            return f"No HR cases for {a['name']}."
        out = [f"HR cases for {a['name']} ({len(rows)}):"]
        for c in rows:
            f = c.get("findings") or {}
            out.append(f"- {d(c['created_at'])} · gen {c['generation']} · offense {c['offense']} · {c['decision']} · tester score {f.get('score')}\n"
                       f"  made up: {'; '.join(f.get('hallucinations') or []) or 'none'}\n"
                       f"  problems: {'; '.join(f.get('problems') or []) or 'none'}\n"
                       f"  HR reason: {c.get('reason') or ''}\n  replacement told to: {(c.get('new_style') or '')[:200]}")
        return "\n".join(out)
    rows = db().table("tasks").select("title,status,test,result,created_at").eq("assignee", agent_id) \
        .order("created_at", desc=True).limit(15).execute().data
    if not rows:
        return f"No tasks for {a['name']}."
    out = [f"Recent {'verdicts' if what == 'verdicts' else 'tasks'} for {a['name']} (newest first):"]
    for t in rows:
        v = t.get("test") or {}
        if what == "verdicts":
            if "passed" not in v:
                continue
            out.append(f"- {d(t['created_at'])} · {t['title'][:90]} · {'PASSED' if v.get('passed') else 'FAILED'} {v.get('score')}/10"
                       f" · made up: {'; '.join(v.get('hallucinations') or []) or 'none'} · problems: {'; '.join(v.get('problems') or []) or 'none'}")
        else:
            out.append(f"- {d(t['created_at'])} · {t['status']} · {t['title'][:90]}\n  {(t.get('result') or '')[:300]}")
    return "\n".join(out)


def schema(name, desc, props, required):
    return {"name": name, "description": desc, "input_schema": {"type": "object", "properties": props, "required": required}}


def toolset(agent, ctx, phase):
    schemas, handlers = [], {}
    for name in agent["tools"]:
        if name == "web_search":
            schemas.insert(0, tools.WEB_SEARCH)
        elif name in tools.TOOLS:
            schemas.append(tools.TOOLS[name]["schema"])
            handlers[name] = tools.TOOLS[name]["fn"]
    if phase == "consult":
        return schemas, handlers

    if "save_report" in agent["tools"]:
        def save_report(filename, content):
            safe = re.sub(r"[^A-Za-z0-9._ -]", "", filename).strip().replace(" ", "_") or "report"
            safe += "" if safe.endswith(".md") else ".md"
            d = config.OUTPUT_DIR / today()
            d.mkdir(parents=True, exist_ok=True)
            p = d / f"{agent['id']}-{safe}"
            p.write_text(content)
            ctx.artifacts.append(str(p))
            return f"Saved to {p}"
        schemas.append(schema("save_report", "Save a Markdown report or draft to Anthony's outputs folder.",
                              {"filename": {"type": "string"}, "content": {"type": "string"}}, ["filename", "content"]))
        handlers["save_report"] = save_report

    if "request_approval" in agent["tools"]:
        def request_approval(kind, summary, payload):
            tools.validate_approval(kind, payload)
            ctx.approval = {"kind": kind, "summary": summary, "payload": payload}
            raise brain.Stop("Approval requested. Anthony will review it; your turn is over.")
        schemas.append(schema("request_approval", "Ask Anthony to approve a side effect. It runs only after he approves. Kinds: " +
                              "; ".join(f"{k}: {v}" for k, v in tools.APPROVAL_KINDS.items()),
                              {"kind": {"type": "string", "enum": list(tools.APPROVAL_KINDS)},
                               "summary": {"type": "string", "description": "One line for Anthony"},
                               "payload": {"type": "object"}}, ["kind", "summary", "payload"]))
        handlers["request_approval"] = request_approval

    role = agent["role"]
    if role == "ceo":
        def post_memo(title, body):
            save_memo(agent["id"], title, body)
            mark_memos_read(agent, ctx.task["id"])
            event(agent["id"], ctx.task["id"], "memo", f"{title.strip()}: {body.strip()}")
            n = sum(1 for a in org.AGENTS if a["id"] != agent["id"])
            try:
                db().table("agents").update({"detail": f"New memo waiting: {title.strip()}"[:240], "updated_at": now()}) \
                    .eq("status", "idle").neq("id", agent["id"]).execute()
            except Exception:
                log.exception("memo detail update failed")
            return f"Memo posted to all {n} agents. Each one gets it right away and sends back a one-line acknowledgment."
        schemas.append(schema("post_memo", "Post a company memo to every agent (internal, no approval needed). It becomes a standing "
                              "order in every agent's instructions. Use it for announcements, policies and standards.",
                              {"title": {"type": "string"}, "body": {"type": "string", "description": "The memo, written to the agents"}},
                              ["title", "body"]))
        handlers["post_memo"] = post_memo

        def message_agents(to, message):
            ids = [a["id"] for a in org.AGENTS if a["id"] != agent["id"]] if "all" in to else [i for i in to if i in org.BY_ID and i != agent["id"]]
            if not ids:
                raise ValueError("No valid recipients. Use agent ids or [\"all\"].")
            if ctx.messages >= 3:
                raise ValueError("You have sent 3 messages on this task. Use what you have.")
            ctx.messages += 1
            mid = f"{int(time.time() * 1000)}"
            event(agent["id"], ctx.task["id"], "message", f"msg:{mid} To {'everyone' if 'all' in to else ', '.join(org.BY_ID[i]['name'] for i in ids)}: {message}")
            prompt = (f"Message from the Chief of Staff (your CEO):\n\n{message}\n\n"
                      "Reply to the CEO in at most two short sentences, in your own words. If it asks for real work, "
                      "say what you'll do and the CEO will assign it as a task. No preamble.")

            def one(i):
                a = org.BY_ID[i]
                try:
                    text = quick_reply(a, prompt, 300, ctx.task)
                    mark_memos_read(a, ctx.task["id"])
                    event(i, ctx.task["id"], "reply", f"re:{mid} {text}")
                    short = text if len(text) <= 260 else text[:257].rsplit(" ", 1)[0] + "…"
                    return f"- {a['name']}: {short}"
                except Exception as e:
                    event(i, ctx.task["id"], "error", f"Couldn't reply to the CEO: {type(e).__name__}")
                    return f"- {a['name']}: (no reply: {type(e).__name__})"
            with ThreadPoolExecutor(4) as ex:
                lines = list(ex.map(one, ids))
            return f"{len(ids)} replies (each one complete; long ones are shortened with …):\n" + "\n".join(lines)
        schemas.append(schema("message_agents", "Send a message to one, several or all agents and get every reply back right away. "
                              "Use it for questions, check-ins and anything that needs answers from people. "
                              "Real work still goes out with delegate.",
                              {"to": {"type": "array", "items": {"type": "string"}, "description": "Agent ids, or [\"all\"]"},
                               "message": {"type": "string"}}, ["to", "message"]))
        message_agents.max_chars = 16000
        handlers["message_agents"] = message_agents

        def memo_replies():
            memos = load_memos()
            if not memos:
                return "No memos yet."
            m = memos[-1]
            reads, acks = load_reads().get(memo_id(m), {}), load_acks().get(memo_id(m), {})
            team = [a for a in org.AGENTS if a["id"] != m.get("by")]
            lines = [f"- {a['name']}: " + (acks.get(a["id"]) or ("read" if a["id"] in reads else "NOT YET")) for a in team]
            return f"Memo \"{m['title']}\": read by {sum(a['id'] in reads for a in team)} of {len(team)}\n" + "\n".join(lines)
        schemas.append(schema("memo_replies", "See who has read the newest memo and what each agent replied.", {}, []))
        memo_replies.max_chars = 16000
        handlers["memo_replies"] = memo_replies
    if role in ("ceo", "head", "hr", "tester"):
        def company_records(agent_id, what="hr_cases"):
            return records_text(agent_id, what)
        company_records.max_chars = 14000
        schemas.append(schema("company_records", "Read the company's records for one agent: HR cases across every generation "
                              "(findings, decisions, reasons), test verdicts on their recent work, their recent tasks, or their "
                              "personnel file. Use it for any question about what happened in the past.",
                              {"agent_id": {"type": "string", "enum": [a["id"] for a in org.AGENTS]},
                               "what": {"type": "string", "enum": ["hr_cases", "verdicts", "tasks", "personnel_file"]}},
                              ["agent_id"]))
        handlers["company_records"] = company_records
    if role in ("ceo", "head", "worker") and phase in ("work", "review"):
        others = [a["id"] for a in CONSULTABLE if a["id"] != agent["id"]]

        def ask_colleague(colleague, question):
            if colleague not in others:
                raise ValueError("Unknown colleague id.")
            if ctx.consults >= 2:
                raise ValueError("You have used both consults for this task. Work with what you have.")
            ctx.consults += 1
            return consult(agent, org.BY_ID[colleague], ctx.task, question)
        schemas.append(schema("ask_colleague", "Ask any colleague in the company one quick question when their specialty helps "
                              "(for example Valuation asking the Forensic Accountant about a footnote). They answer once. "
                              "At most 2 per task.\n" + "\n".join(f"- {o}: {org.BY_ID[o]['name']}, {org.BY_ID[o]['title']}" for o in others),
                              {"colleague": {"type": "string", "enum": others}, "question": {"type": "string"}}, ["colleague", "question"]))
        handlers["ask_colleague"] = ask_colleague

        def read_work(task_id):
            r = db().table("tasks").select("title,assignee,status,result,updated_at").eq("id", task_id).limit(1).execute().data
            if not r or r[0]["status"] != "done":
                return "No finished work with that id."
            w = r[0]
            who = org.BY_ID.get(w["assignee"], {}).get("name", w["assignee"])
            return f"{who}: {w['title']} ({w['updated_at'][:10]})\n\n{(w.get('result') or '')[:4000]}"
        schemas.append(schema("read_work", "Read a colleague's finished work by task id (ids are listed in the company feed).",
                              {"task_id": {"type": "string"}}, ["task_id"]))
        handlers["read_work"] = read_work
    if role in ("ceo", "head"):
        reports = [r["id"] for r in org.reports_of(agent["id"])]
        if reports and (phase == "work" or ctx.task.get("attempts", 0) < config.MAX_REVIEW_ROUNDS):
            def delegate(assignee, title, brief):
                if assignee not in reports:
                    raise ValueError(f"{assignee} is not your direct report. Yours: {', '.join(reports)}")
                row = db().table("tasks").insert({"parent_id": ctx.task["id"], "title": title[:200], "brief": brief,
                                                  "assignee": assignee, "created_by": agent["id"]}).execute().data[0]
                ctx.delegated.append(row["id"])
                event(agent["id"], ctx.task["id"], "delegate", f"Handed '{title}' to {org.BY_ID[assignee]['name']}")
                return f"Task created for {org.BY_ID[assignee]['name']}."
            schemas.append(schema("delegate", "Give one of your direct reports a task.",
                                  {"assignee": {"type": "string", "enum": reports}, "title": {"type": "string"},
                                   "brief": {"type": "string", "description": "Goal, deliverable, constraints"}},
                                  ["assignee", "title", "brief"]))
            handlers["delegate"] = delegate

        def finish(result):
            ctx.result = result
            raise brain.Stop("Recorded.")
        schemas.append(schema("finish", "Hand in your final result for this task (Markdown).", {"result": {"type": "string"}}, ["result"]))
        handlers["finish"] = finish
    elif role == "worker":
        def submit(result):
            ctx.result = result
            raise brain.Stop("Submitted.")
        schemas.append(schema("submit", "Hand in your finished work (Markdown).", {"result": {"type": "string"}}, ["result"]))
        handlers["submit"] = submit
    elif role == "tester":
        def verdict(passed, score, hallucinations, problems, efficiency):
            ctx.verdict = {"passed": bool(passed), "score": int(score), "hallucinations": hallucinations or [],
                           "problems": problems or [], "efficiency": efficiency}
            raise brain.Stop("Verdict recorded.")
        schemas.append(schema("verdict", "Your final verdict on the work.", {
            "passed": {"type": "boolean"}, "score": {"type": "integer", "description": "1-10"},
            "hallucinations": {"type": "array", "items": {"type": "string"}, "description": "Each unsupported or false claim"},
            "problems": {"type": "array", "items": {"type": "string"}, "description": "Missing, wrong or wasteful parts"},
            "efficiency": {"type": "string", "description": "One line on token/tool use"}},
            ["passed", "score", "hallucinations", "problems", "efficiency"]))
        handlers["verdict"] = verdict
    elif role == "hr":
        def decide(action, reason, new_style=""):
            if action == "retrain" and not new_style.strip():
                raise ValueError("When retraining, write new_style for the agent.")
            ctx.decision = {"action": action, "reason": reason, "new_style": new_style.strip()}
            raise brain.Stop("Decision recorded.")
        schemas.append(schema("decide", "Your decision on this case.", {
            "action": {"type": "string", "enum": ["coach", "retrain"]}, "reason": {"type": "string"},
            "new_style": {"type": "string", "description": "Required when retraining: the agent's new way of working, written to them"}},
            ["action", "reason"]))
        handlers["decide"] = decide
    return schemas, handlers


# ---------------------------------------------------------------- doing the work
HR_DIR = config.OUTPUT_DIR / "hr"


def stamp():
    return dt.datetime.now(TZ).strftime("%Y-%m-%d %H:%M")


def record(agent_id, entry, ledger_row=None):
    """Keep a written record: one personnel file per agent plus a company-wide HR ledger."""
    try:
        a = org.BY_ID[agent_id]
        (HR_DIR / "personnel").mkdir(parents=True, exist_ok=True)
        p = HR_DIR / "personnel" / f"{agent_id}.md"
        if not p.exists():
            p.write_text(f"# Personnel file: {a['name']}\n\n{a['title']}, {a['dept']} department\n\n", encoding="utf-8")
        with p.open("a", encoding="utf-8") as f:
            f.write(entry + "\n")
        if ledger_row:
            ledger = HR_DIR / "ledger.md"
            if not ledger.exists():
                ledger.write_text("# HR ledger\n\n| Date | Agent | Generation | Offense | Decision | Tester score | Reason | Replacement's style |\n"
                                  "|---|---|---|---|---|---|---|---|\n", encoding="utf-8")
            with ledger.open("a", encoding="utf-8") as f:
                f.write("| " + " | ".join(str(c or "").replace("|", "/").replace("\n", " ") for c in ledger_row) + " |\n")
    except Exception:
        log.warning("could not write HR record for %s", agent_id)


REPORTS_DIR = config.OUTPUT_DIR / "reports"
REPORT_HTML = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<script src="https://cdn.jsdelivr.net/npm/marked@12.0.2/marked.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/dompurify@3.1.6/dist/purify.min.js"></script>
<style>
body{margin:0;background:#f4f2ee;color:#1d1f23;font:17px/1.65 Georgia,'Times New Roman',serif}
main{max-width:760px;margin:0 auto;padding:48px 28px 80px;background:#fff;min-height:100vh;box-shadow:0 0 40px rgba(0,0,0,.06)}
h1,h2,h3{font-family:Inter,system-ui,sans-serif;line-height:1.25}h1{font-size:30px;margin:0 0 6px}
.meta{font:14px Inter,system-ui,sans-serif;color:#6b6f76;margin-bottom:28px}
table{border-collapse:collapse;width:100%;font:14px Inter,system-ui,sans-serif;margin:16px 0}th,td{border:1px solid #ddd;padding:6px 9px;text-align:left}th{background:#f3f3f3}
code,pre{font:13px ui-monospace,Menlo,Consolas,monospace;background:#f3f3f3;border-radius:4px}pre{padding:12px;overflow:auto}code{padding:1px 4px}
blockquote{border-left:3px solid #d97757;margin:0;padding-left:14px;color:#444}a{color:#b5532c}
@media print{body{background:#fff}main{box-shadow:none}}
</style></head><body><main><div id="doc"></div></main>
<script>const md = __MD__;
document.getElementById('doc').innerHTML = window.marked && window.DOMPurify ? DOMPurify.sanitize(marked.parse(md)) : '<pre>' + md.replace(/[&<>]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;'}[c])) + '</pre>';</script>
</body></html>"""


def deliver_report(task, agent, result):
    """Put a finished report in front of Anthony: a file on his computer that opens by itself, plus his phone if set up."""
    import html as htmllib
    import webbrowser
    slug = re.sub(r"[^A-Za-z0-9 _-]+", "", task["title"]).strip()[:70] or "report"
    md = f"# {task['title']}\n\n_{agent['name']} · {stamp()}_\n\n{result}"
    try:
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        base = REPORTS_DIR / f"{dt.date.today().isoformat()} {slug}"
        base.with_suffix(".md").write_text(md, encoding="utf-8")
        page = base.with_suffix(".html")
        page.write_text(REPORT_HTML.replace("__TITLE__", htmllib.escape(task["title"]))
                        .replace("__MD__", json.dumps(md).replace("</", "<\\/")), encoding="utf-8")
        if config.OPEN_REPORTS:
            webbrowser.open(page.resolve().as_uri())
    except Exception:
        log.exception("saving report failed")
    if config.OWNER_TELEGRAM_CHAT_ID and config.TELEGRAM_BOT_TOKEN:
        try:
            preview = result if len(result) < 3500 else result[:3400].rsplit("\n", 1)[0] + "\n\n… full report attached."
            tools.send_telegram(config.OWNER_TELEGRAM_CHAT_ID, f"✅ {task['title']}\n{agent['name']}\n\n{preview}")
            if len(result) >= 3500:
                tools.send_telegram_file(config.OWNER_TELEGRAM_CHAT_ID, f"{slug}.md", md.encode("utf-8"), task["title"])
        except Exception:
            log.warning("sending the report to Telegram failed")


def notify_owner(text):
    if config.OWNER_TELEGRAM_CHAT_ID and config.TELEGRAM_BOT_TOKEN:
        try:
            tools.send_telegram(config.OWNER_TELEGRAM_CHAT_ID, text)
        except Exception:
            log.warning("owner notify failed")


# ---------------------------------------------------------------- cost per request
_root_of = {}
ROOTS = STATE.setdefault("roots", {})


def root_of(task):
    if not task:
        return None
    if not task.get("parent_id"):
        return task["id"]
    if task["id"] not in _root_of:
        chain = task_chain(task)
        _root_of[task["id"]] = chain[-1]["id"] if chain else task["id"]
    return _root_of[task["id"]]


def charge(task, billable, model):
    r = root_of(task)
    if not r:
        return
    row = ROOTS.setdefault(r, {"tokens": 0, "usd": 0.0})
    row["tokens"] += billable
    price = config.MODEL_INPUT_PRICES.get(model)
    if price:
        row["usd"] += billable / 1e6 * price
    if len(ROOTS) > 300:
        for k in list(ROOTS)[:-200]:
            ROOTS.pop(k, None)


def spent(task):
    return ROOTS.get(root_of(task) or "", {"tokens": 0, "usd": 0.0})


def cost_line(task):
    row = spent(task)
    usd = f" (about ${row['usd']:.2f})" if row.get("usd") else ""
    return f"{row['tokens']:,} price-weighted tokens{usd}"


# ---------------------------------------------------------------- lessons from Anthony's ratings
LESSONS_FILE = config.OUTPUT_DIR / "lessons.json"


def load_lessons():
    try:
        return json.loads(LESSONS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def add_lesson(aid, text):
    with _memo_lock:
        lessons = load_lessons()
        lessons.setdefault(aid, []).append({"at": now(), "text": text[:400]})
        lessons[aid] = lessons[aid][-12:]
        LESSONS_FILE.parent.mkdir(parents=True, exist_ok=True)
        LESSONS_FILE.write_text(json.dumps(lessons, indent=1), encoding="utf-8")


def tree_tasks(task):
    rows, frontier = [task], [task["id"]]
    while frontier:
        kids = db().table("tasks").select("id,assignee,title").in_("parent_id", frontier).execute().data
        rows += kids
        frontier = [k["id"] for k in kids]
    return rows


def process_feedback():
    try:
        rows = db().table("feedback").select("*").is_("applied_at", "null").order("created_at").limit(20).execute().data
    except Exception:
        return  # the feedback table arrives with migration_003
    for f in rows:
        db().table("feedback").update({"applied_at": now()}).eq("id", f["id"]).execute()
        task = get_task(f["task_id"])
        if not task:
            continue
        note = (f.get("note") or "").strip()
        good = f["rating"] > 0
        if good:
            lesson = f'Anthony liked your work on "{task["title"]}"' + (f": {note}" if note else ". Keep doing it this way.")
        else:
            lesson = f'Anthony rated your work on "{task["title"]}" down' + (f": {note}" if note else ". Ask what went wrong before repeating it.")
        who = {t["assignee"] for t in tree_tasks(task)}
        who = [a for a in who if org.BY_ID.get(a, {}).get("role") in ("ceo", "head", "worker")]
        for aid in who:
            add_lesson(aid, lesson)
        event(task["assignee"], task["id"], "feedback", ("👍 " if good else "👎 ") + (note or task["title"]))
        boss = org.BY_ID.get(task["assignee"], {})
        if not good and boss.get("role") in ("head", "worker"):
            strikes = (LIVE.get(boss["id"]) or {}).get("strikes", 0) + 1
            gen = (LIVE.get(boss["id"]) or {}).get("generation", 1)
            db().table("agents").update({"strikes": strikes}).eq("id", boss["id"]).execute()
            LIVE.setdefault(boss["id"], {})["strikes"] = strikes
            db().table("hr_cases").insert({"agent_id": boss["id"], "task_id": task["id"], "tester_id": None, "offense": strikes,
                                           "generation": gen, "findings": {"passed": False, "score": None, "hallucinations": [],
                                                                           "problems": [f"Anthony rated this report down. {note}".strip()],
                                                                           "efficiency": "", "source": "owner"}}).execute()
        log.info("Feedback on %s: %s", task["title"], "up" if good else "down")


def think(agent, task, phase, prompt=None, max_iters=10, max_tokens=3000):
    ctx = Ctx(agent, task)
    schemas, handlers = toolset(agent, ctx, phase)
    aid, tid = agent["id"], task["id"] if task else None

    def on_step(kind, detail, i):
        prog = min(92, 8 + i * 12)
        if kind == "thinking":
            set_agent(aid, status="thinking", progress=prog, detail="Thinking…" if i else "Planning")
        else:
            set_agent(aid, status="working", progress=prog, detail=detail)
            event(aid, tid, "tool", detail)

    text, stats = brain.run(config.MODELS[agent["model"]], system_prompt(agent), prompt or user_prompt(task, phase),
                            schemas, handlers, on_step, max_iters=max_iters, max_tokens=max_tokens)
    add_tokens(aid, stats["billable"])
    charge(task, stats["billable"], config.MODELS[agent["model"]])
    mark_memos_read(agent, tid)
    return ctx, text, stats


def work(task, phase):
    agent = org.BY_ID.get(task["assignee"])
    tid = task["id"]
    if not agent:
        update_task(tid, status="failed", result=f"No agent called {task['assignee']}")
        return
    aid = agent["id"]
    try:
        if phase == "execute":
            set_agent(aid, status="working", task=task["title"], detail="Running the approved action", current_task=tid, progress=60)
            out = tools.execute_approval(task["approval"])
            update_task(tid, status="done", result=(task.get("result") or "") + "\n\n---\n" + out)
            set_agent(aid, status="done", detail="Approved action done", progress=100)
            event(aid, tid, "done", out[:300])
            return
        if phase == "test":
            return run_test(task)
        root = root_of(task)
        root_row = task if root == tid else (get_task(root) or {})
        limit = root_row.get("budget") or config.TASK_TOKEN_LIMIT
        if spent(task)["tokens"] >= limit:
            msg = f"Stopped: this request reached its limit of {limit:,} price-weighted tokens."
            update_task(tid, status="failed", result=(task.get("result") or "") + "\n\n" + msg)
            event(aid, tid, "error", msg)
            if root != tid and root_row.get("status") not in TERMINAL:
                update_task(root, status="failed", result=msg)
                if root_row.get("created_by") == "owner":
                    notify_owner(f"⛔ {root_row.get('title')}: {msg}")
            return

        manager = agent["role"] in ("ceo", "head")
        set_agent(aid, status="thinking", task=task["title"], current_task=tid, progress=5,
                  detail="Reviewing the team's work" if phase == "review" else "Reading the brief")
        event(aid, tid, "start", ("Reviewing: " if phase == "review" else "Started: ") + task["title"])
        ctx, text, stats = think(agent, task, phase, max_iters=6 if manager else 10, max_tokens=4000 if manager else 3500)
        tokens = (task.get("tokens") or 0) + stats["billable"]

        if ctx.approval:
            update_task(tid, status="needs_approval", approval=ctx.approval, result=ctx.result or text, artifacts=ctx.artifacts, tokens=tokens)
            set_agent(aid, status="approval", detail=ctx.approval["summary"], progress=90)
            event(aid, tid, "approval", "Needs your OK: " + ctx.approval["summary"])
            notify_owner(f"🟠 {agent['name']} needs your OK: {ctx.approval['summary']}")
        elif ctx.delegated:
            update_task(tid, status="waiting", tokens=tokens, attempts=task.get("attempts", 0) + (1 if phase == "review" else 0))
            set_agent(aid, status="waiting", detail=f"Waiting on {len(ctx.delegated)} report(s)", progress=50)
        else:
            result = ctx.result or text or "(no result)"
            tester = tester_for(agent, task)
            if tester:
                rep = checks.run(agent, task, result)
                fixes = [x["rule"] for x in rep["rules"] if x["severity"] == "fix"]
                if fixes and FIX_MARK not in (task.get("brief") or ""):
                    back = "review" if phase == "review" else "queued"
                    update_task(tid, status=back, result=None, tokens=tokens,
                                brief=(task.get("brief") or "") + f"\n\n{FIX_MARK} Fix these and hand in again:\n" + "\n".join(f"- {x}" for x in fixes))
                    set_agent(aid, status="working", detail="Fixing what the automatic checks found", progress=60)
                    event(aid, tid, "checks", f"Automatic checks sent it back: {len(fixes)} to fix")
                    return
                update_task(tid, status="testing", result=result, artifacts=ctx.artifacts, tokens=tokens, test={"checks": rep})
                set_agent(aid, status="waiting", detail=f"Under review by {org.BY_ID[tester]['name']}", progress=95)
                c = rep.get("citations") or {}
                left = len(rep["rules"])
                event(aid, tid, "checks", (f"Automatic checks: {left} issue{'s' if left != 1 else ''} passed on to the tester" if left else "Automatic checks passed")
                      + (f"; {checks.citation_summary(c)}" if c.get("claims") else ""))
                event(aid, tid, "submit", "Handed in for testing: " + task["title"])
            else:
                finish_task(task, agent, result, ctx.artifacts, tokens)
    except Exception as e:
        log.exception("task %s failed", tid)
        update_task(tid, status="failed", result=f"{type(e).__name__}: {e}")
        set_agent(aid, status="error", detail=f"{type(e).__name__}: {e}")
        event(aid, tid, "error", f"{type(e).__name__}: {e}")


FIX_MARK = "[Automatic checks found problems.]"


def tester_for(agent, task):
    """Who checks this result. Workers and heads go to their team's tester; the CEO's reports to you go to the Quality Lead."""
    if random.random() >= config.TEST_RATE:
        return None
    if agent["role"] in ("worker", "head"):
        return org.TESTER_OF.get(agent["dept"])
    if agent["role"] == "ceo" and not task.get("parent_id") and task.get("created_by") == "owner":
        return org.TESTER_OF.get("Executive")
    return None


def receipts(task):
    """Counts pulled from the runner's own logs, so you can check an agent's report against what actually ran."""
    try:
        ids, frontier = [task["id"]], [task["id"]]
        while frontier:
            kids = db().table("tasks").select("id").in_("parent_id", frontier).execute().data
            frontier = [k["id"] for k in kids]
            ids += frontier
        evs = db().table("events").select("kind").in_("task_id", ids).limit(5000).execute().data
    except Exception:
        return ""
    n = lambda k: sum(1 for e in evs if e["kind"] == k)
    parts = []
    if n("message"):
        parts.append(f"{n('reply')} agent replies to {n('message')} CEO message{'s' if n('message') > 1 else ''} (each one is in Inbox → Messages and outputs/audit/replies.md)")
    if len(ids) > 1:
        parts.append(f"{len(ids) - 1} handed-off task{'s' if len(ids) > 2 else ''}")
    if n("test_pass") or n("test_fail"):
        parts.append(f"{n('test_pass')} passed testing, {n('test_fail')} failed")
    if n("consult"):
        parts.append(f"{n('consult')} questions between colleagues")
    parts.append(f"{n('tool')} tool calls")
    c = ((task.get("test") or {}).get("checks") or {}).get("citations") or {}
    if c.get("claims"):
        parts.append("citation check on this report: " + checks.citation_summary(c))
    parts.append("cost: " + cost_line(task))
    return "\n\n---\n**Receipts (counted by the runner from its own logs, not written by an agent):** " + " · ".join(parts)


def finish_task(task, agent, result, artifacts, tokens):
    if not task.get("parent_id") and task.get("created_by") == "owner" and result:
        result = result + receipts(task)
        tokens = max(tokens or 0, spent(task)["tokens"])
    update_task(task["id"], status="done", result=result, artifacts=artifacts or task.get("artifacts") or [], tokens=tokens)
    set_agent(agent["id"], status="done", detail="Handed in", progress=100)
    event(agent["id"], task["id"], "done", "Finished: " + task["title"])
    if not task.get("parent_id") and task.get("created_by") == "owner":
        deliver_report(task, agent, result or "")


def run_test(task):
    worker = org.BY_ID[task["assignee"]]
    tester = org.BY_ID[org.TESTER_OF[worker["dept"]]]
    tid = task["id"]
    tool_calls = len(db().table("events").select("id").eq("task_id", tid).eq("kind", "tool").execute().data)
    set_agent(tester["id"], status="thinking", task=f"Testing: {task['title']}", current_task=tid, progress=10, detail=f"Checking {worker['name']}")
    event(tester["id"], tid, "test", f"Testing {worker['name']}: {task['title']}")
    prompt = (f"# Review this work by {worker['name']}\n\n## Brief\n{task['title']}\n{task.get('brief', '')[:1500]}\n\n"
              f"## Cost\n{task.get('tokens', 0):,} price-weighted tokens, {tool_calls} tool calls. "
              f"(Typical: under 60,000 tokens and 8 tool calls for a normal task.)\n\n"
              f"{checks.for_tester((task.get('test') or {}).get('checks'))}\n\n"
              f"## Result handed in\n{(task.get('result') or '')[:12000]}")
    ctx, text, stats = think(tester, task, "test", prompt=prompt, max_iters=4, max_tokens=1500)
    v = ctx.verdict or {"passed": True, "score": 6, "hallucinations": [], "problems": [], "efficiency": "No verdict given; passed by default."}
    set_agent(tester["id"], status="done", detail=f"{'Passed' if v['passed'] else 'Failed'} {worker['name']} ({v['score']}/10)", progress=100)
    v = {**v, "checks": (task.get("test") or {}).get("checks")}
    if v["passed"]:
        event(tester["id"], tid, "test_pass", f"Passed {worker['name']} ({v['score']}/10)")
        record(worker["id"], f"- {stamp()}: Passed review by {tester['name']} ({v['score']}/10): {task['title']}")
        update_task(tid, test=v)
        finish_task({**task, "test": v}, worker, task.get("result"), task.get("artifacts"), task.get("tokens", 0))
        return
    if worker["role"] == "ceo":
        notes = "; ".join((v.get("hallucinations") or []) + (v.get("problems") or []))[:1500]
        event(tester["id"], tid, "test_fail", f"Sent the report back to {worker['name']} ({v['score']}/10)")
        if QA_MARK not in (task.get("brief") or ""):
            update_task(tid, status="review", test=v, brief=(task.get("brief") or "") + f"\n\n{QA_MARK} Fix exactly this before it goes to Anthony: {notes}")
        else:
            finish_task({**task, "test": v}, worker, (task.get("result") or "") + f"\n\n---\n**Quality Lead still flags:** {notes}",
                        task.get("artifacts"), task.get("tokens", 0))
        return
    strikes = (LIVE.get(worker["id"]) or {}).get("strikes", 0) + 1
    gen = (LIVE.get(worker["id"]) or {}).get("generation", 1)
    db().table("agents").update({"strikes": strikes}).eq("id", worker["id"]).execute()
    LIVE.setdefault(worker["id"], {})["strikes"] = strikes
    update_task(tid, status="hr_hold", test=v)
    db().table("hr_cases").insert({"agent_id": worker["id"], "task_id": tid, "tester_id": tester["id"], "offense": strikes,
                                   "generation": gen, "findings": v}).execute()
    set_agent(worker["id"], status="error", detail=f"Failed review, sent to HR (offense {strikes})")
    event(tester["id"], tid, "test_fail", f"Failed {worker['name']} ({v['score']}/10), sent to HR")
    record(worker["id"], f"- {stamp()}: FAILED review by {tester['name']} ({v['score']}/10): {task['title']} (offense {strikes})\n"
                         + "".join(f"  - Hallucination: {h}\n" for h in v["hallucinations"])
                         + "".join(f"  - Problem: {x}\n" for x in v["problems"])
                         + f"  - Efficiency: {v['efficiency']}")


QA_MARK = "[The Quality Lead sent this back.]"


def handle_case(case):
    hr = org.BY_ID[org.HR_ID]
    worker = org.BY_ID[case["agent_id"]]
    task = get_task(case["task_id"]) if case.get("task_id") else None
    recent = [c for c in db().table("hr_cases").select("decision,created_at").eq("agent_id", case["agent_id"])
                    .eq("decision", "retrained").execute().data
                    if (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(c["created_at"].replace("Z", "+00:00"))).days < 14]
    if len(recent) >= 2:
        # Retrained twice in two weeks and failing again: the job itself (tools, sources, brief) likely needs fixing.
        decision = {"action": "coach", "reason": f"{worker['name']} was already retrained {len(recent)} times in the last two weeks and "
                    "failed again. Retraining again won't fix it; the job's tools, sources or brief need a look. Flagged for the owner.",
                    "new_style": ""}
        event(hr["id"], case["task_id"], "hr", f"Paused retraining {worker['name']}: repeat failures point at the job, not the agent")
        notify_owner(f"⚠️ {worker['name']} keeps failing testing after {len(recent)} retrainings in 14 days. The job itself likely needs fixing.")
    elif case["offense"] >= 2:
        style = org.STYLES[(case["generation"]) % len(org.STYLES)]
        decision = {"action": "retrain", "reason": "Second flag in a row: retrained automatically with a new working style.", "new_style": style}
        event(hr["id"], case["task_id"], "hr", f"Second flag for {worker['name']}: retrained automatically")
    else:
        set_agent(hr["id"], status="thinking", task=f"Case: {worker['name']}", detail="Reviewing the tester's findings", progress=20)
        f = case.get("findings") or {}
        prompt = (f"# Performance case: {worker['name']} (version {case['generation']}), first flag\n\n"
                  f"## Their job\n{worker['persona'].strip()[:900]}\n\n"
                  f"## Task\n{(task or {}).get('title', '')}\n\n## Tester findings (score {f.get('score')}/10)\n"
                  f"Hallucinations: {json.dumps(f.get('hallucinations', []))}\nProblems: {json.dumps(f.get('problems', []))}\n"
                  f"Efficiency: {f.get('efficiency', '')}\n\n"
                  f"## Earlier cases in this same job\n{records_text(worker['id'], 'hr_cases')[:4000]}\n\n"
                  "If earlier generations failed this job the same way, the cause is likely the job itself (its tools, "
                  "sources or brief), not the agent. In that case coach, and say in your reason what about the job is broken.\n\n"
                  "Decide: coach or retrain.")
        ctx, text, stats = think(hr, task, "hr", prompt=prompt, max_iters=3, max_tokens=800)
        decision = ctx.decision or {"action": "coach", "reason": "No decision recorded; defaulting to coaching.", "new_style": ""}

    if decision["action"] == "retrain":
        new_gen = case["generation"] + 1
        db().table("agents").update({"generation": new_gen, "strikes": 0, "persona_override": decision["new_style"],
                                     "hired_at": now(), "status": "idle", "detail": f"Retrained (v{new_gen})", "task": ""}).eq("id", worker["id"]).execute()
        LIVE[worker["id"]] = {**LIVE.get(worker["id"], {}), "generation": new_gen, "strikes": 0, "persona_override": decision["new_style"]}
        outcome = "retrained"
        event(hr["id"], case["task_id"], "retrained", f"Retrained {worker['name']} to v{new_gen}: {decision['new_style'][:160]}")
    else:
        outcome = "coached"
        event(hr["id"], case["task_id"], "coached", f"Coached {worker['name']}: {decision['reason'][:200]}")
        set_agent(worker["id"], status="idle", detail="Coached by the Performance Lead")
    db().table("hr_cases").update({"decision": outcome, "reason": decision["reason"], "new_style": decision.get("new_style"),
                                   "decided_at": now()}).eq("id", case["id"]).execute()
    f = case.get("findings") or {}
    entry = f"- {stamp()}: **{outcome.upper()}** (flag {case['offense']}, version {case['generation']}). Reason: {decision['reason']}"
    if outcome == "retrained":
        entry += f"\n\n## Version {case['generation'] + 1}, from {stamp()}\nWorking style: {decision['new_style']}\n"
    record(worker["id"], entry, ledger_row=[stamp(), worker["name"], case["generation"], case["offense"], outcome,
                                            f.get("score"), decision["reason"], decision.get("new_style")])
    set_agent(hr["id"], status="done", detail=f"{outcome.capitalize()}: {worker['name']}", progress=100)

    if task and (case.get("findings") or {}).get("source") != "owner":
        f = case.get("findings") or {}
        notes = "; ".join((f.get("hallucinations") or []) + (f.get("problems") or []))[:1200]
        retries = task.get("attempts", 0)
        has_kids = bool(db().table("tasks").select("id").eq("parent_id", task["id"]).limit(1).execute().data)
        if retries < config.MAX_RETRIES_AFTER_FAIL:
            update_task(task["id"], status="review" if has_kids else "queued", attempts=retries + 1, result=None,
                        brief=(task.get("brief") or "") + f"\n\nA previous attempt failed review. Fix exactly this: {notes}")
        else:
            update_task(task["id"], status="failed", result=(task.get("result") or "") + f"\n\n---\nFailed review twice: {notes}")


def promote_reviews():
    waiting = db().table("tasks").select("id").eq("status", "waiting").execute().data
    for t in waiting:
        kids = db().table("tasks").select("status").eq("parent_id", t["id"]).execute().data
        if kids and all(k["status"] in TERMINAL for k in kids):
            db().table("tasks").update({"status": "review", "updated_at": now()}).eq("id", t["id"]).eq("status", "waiting").execute()


def settle_agents():
    rows = db().table("agents").select("id,status,updated_at,current_task").in_("status", ["done", "approval", "error"]).execute().data
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=75)
    for a in rows:
        ts = dt.datetime.fromisoformat(a["updated_at"].replace("Z", "+00:00"))
        if a["status"] == "approval" and a.get("current_task"):
            t = get_task(a["current_task"])
            if t and t["status"] in ("rejected", "cancelled"):
                set_agent(a["id"], status="idle", task="", detail="Rejected by Anthony", progress=None, current_task=None)
        elif a["status"] in ("done", "error") and ts < cutoff:
            set_agent(a["id"], status="idle", task="", detail="", progress=None, current_task=None)


def priority(t):
    """Lower runs first: your requests, then anything the CEO hands out or you approved, then reviews, then the rest."""
    if t.get("created_by") == "owner" and not t.get("parent_id"):
        return 0
    if t.get("created_by") == "ceo" or t["status"] == "approved":
        return 1
    return {"review": 2, "testing": 3}.get(t["status"], 4)


_acked = set(STATE.get("acked", []))


def acknowledge(t, busy):
    """Every new task gets an instant receipt from its assignee, even if they're mid-task."""
    if t["id"] in _acked:
        return
    _acked.add(t["id"])
    name = org.BY_ID.get(t["assignee"], {}).get("name", t["assignee"])
    when = "next up, right after the current task" if busy else "starting now"
    event(t["assignee"], t["id"], "received", f"Got it: {t['title'][:150]} ({when})")
    STATE["acked"] = list(_acked)[-500:]
    try:
        save_state(STATE)
    except Exception:
        pass


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for noisy in ("httpx", "httpcore", "hpack", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    config.check()
    sync_org()
    threading.Thread(target=heartbeat, daemon=True).start()
    PRIORITY_LANES = 4  # extra slots so your and the CEO's tasks never wait behind routine work
    pool = ThreadPoolExecutor(config.MAX_PARALLEL + PRIORITY_LANES)
    busy, lock = set(), threading.Lock()

    def shutdown(*_):
        _stop.set()
    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    log.info("Company is open. %d agents, up to %d working at once. Ctrl+C to close.", len(org.AGENTS), config.MAX_PARALLEL)

    def launch(actor, fn, *args):
        with lock:
            busy.add(actor)
        pool.submit(fn, *args).add_done_callback(lambda f, a=actor: busy.discard(a))

    phases = {"queued": "work", "review": "review", "approved": "execute", "testing": "test"}
    last_live = 0
    while not _stop.is_set():
        try:
            if time.time() - last_live > 20:
                refresh_live()
                last_live = time.time()
            tick_schedules()
            promote_reviews()
            settle_agents()
            if over_budget():
                _stop.wait(15)
                continue
            process_feedback()
            for m in pending_rollcalls():
                threading.Thread(target=rollcall, args=(m,), daemon=True).start()
            for case in db().table("hr_cases").select("*").eq("decision", "pending").order("created_at").limit(5).execute().data:
                if org.HR_ID in busy or len(busy) >= config.MAX_PARALLEL:
                    break
                claimed = db().table("hr_cases").update({"decided_at": now()}).eq("id", case["id"]).is_("decided_at", "null").execute().data
                if claimed:
                    launch(org.HR_ID, handle_case, case)
            todo = db().table("tasks").select("*").in_("status", list(phases)).order("created_at").limit(80).execute().data
            todo.sort(key=lambda t: (priority(t), t["created_at"]))
            for t in todo:
                actor = t["assignee"]
                if t["status"] == "testing":
                    actor = org.TESTER_OF.get(org.BY_ID.get(t["assignee"], {}).get("dept"), actor)
                if t["status"] == "queued":
                    acknowledge(t, actor in busy)
                cap = config.MAX_PARALLEL + (PRIORITY_LANES if priority(t) <= 1 else 0)
                with lock:
                    if len(busy) >= cap or actor in busy:
                        continue
                claimed = db().table("tasks").update({"status": "running", "updated_at": now()}) \
                    .eq("id", t["id"]).eq("status", t["status"]).execute().data
                if claimed:
                    launch(actor, work, t, phases[t["status"]])
        except Exception:
            log.exception("loop error")
        _stop.wait(2)

    log.info("Closing: waiting for running agents to finish…")
    pool.shutdown(wait=True)
    try:
        db().table("agents").update({"status": "offline", "detail": "", "updated_at": now()}).neq("id", "").execute()
    except Exception:
        pass
    log.info("Company closed.")


if __name__ == "__main__":
    main()
