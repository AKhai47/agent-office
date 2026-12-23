# Agent Office

[![tests](https://github.com/AKhai47/agent-office/actions/workflows/tests.yml/badge.svg)](https://github.com/AKhai47/agent-office/actions/workflows/tests.yml)

A company of 23 Claude agents with a chain of command, automated quality checks and a live 3D office that shows what every agent is doing.

I built this to learn how to get reliable work out of AI agents, not just answers. Every request I send goes through planning, delegation, testing and review before it reaches me, and every claim in a report has to hold up against its source.

![The office: a penthouse floor with each department at its own pod, the owner's tower behind it](docs/overview.jpg)

## What it does

I type a request into the office, like "Value Cisco from its latest 10-K and flag anything off the balance sheet". From there:

1. The **Chief of Staff** (CEO agent) plans the work and hands pieces to department heads.
2. **Department heads** split it further and assign workers, then review what comes back.
3. **Workers** use real tools: SEC EDGAR filings and XBRL financials, a DCF calculator, web search, the NIST vulnerability database, Solana RPC, git and Claude Code.
4. **Code checks** run on every result before a person-like reviewer sees it (see below).
5. A **tester** on each team grades the work. The CEO's final report goes to a **Quality Lead** before it reaches me.
6. The report lands in my Inbox and opens in a reader, with a receipts footer showing what the runner actually did and what the request cost.

```
Chief of Staff (CEO) ── Quality Lead
├── Research ─── Head of Research → Valuation Analyst, Forensic Accountant, Markets Writer, News Scout, Tester
├── Security ─── Head of Security → SolGuard Auditor, Threat Intel Analyst, Validator Watch, Tester
├── Engineering ─ Head of Engineering → Claude Code Builder, Skyrender Astronomer, QA Reviewer, Tester
├── Career ───── Head of Career → Cover Letter Writer, Job Scout, Tester
└── Performance Lead (coaching and retraining)
```

![An agent at its desk: live monitors, its personnel file and a log of every tool call](docs/agent-desk.jpg)

## How I keep the work correct

AI agents make things up, skip parts of a brief and pad their answers. Most of this project is the system around the agents that catches that.

- **Citation checker in code.** The runner opens every source a result cites and looks for each number in it, matching scale (a filing that says 18,500 in millions matches "$18.5B"). Numbers it can't find go to the tester as the first thing to check.
- **Rule checks per task type.** Research must cite sec.gov when filings are asked for and can't use Yahoo Finance. Cover letters must follow a header format, avoid banned phrases and fit on one page. Rule breaks go back to the agent for one free fix before testing.
- **Testers on every team.** Each result is graded on correctness, completeness, efficiency and made-up facts, with spot checks against sources.
- **Quality Lead on the final report.** If the CEO's report fails, the CEO gets one revision with the notes.
- **Coaching and retraining.** A failed result goes to the Performance Lead, who either coaches the agent (redo with the tester's notes) or retrains it with a new working style, such as "Skeptic: treat every number as wrong until a source confirms it." Every review is logged to a ledger.
- **Ratings become lessons.** I rate reports 👍 or 👎 with a note. The note goes into the instructions of every agent that worked on it.
- **Receipts the agents can't write.** Each report ends with a footer the runner builds from its own logs: tool calls, hand-offs, tests passed or failed, tokens and cost. If the report and the receipts disagree, the receipts win. An audit log keeps every model call's id.
- **Human approval for side effects.** Anything that leaves the system, like running Claude Code on a repo or posting a message, stops and waits for my Approve.

![Inbox: reports waiting to be read](docs/inbox-reports.jpg)
![Performance reviews: what the tester found and how the agent was coached or retrained](docs/performance-reviews.jpg)

## Security

- **Owner-only database.** Row-level security limits every table to the accounts in an `owners` table, so the public anon key and an accidental open sign-up can't expose tasks or approve runs. The runner's service key never leaves `.env`.
- **Web fetches can't reach private networks.** Every URL, and every redirect hop, is resolved and checked against private, loopback and cloud metadata addresses.
- **No shell for tools.** Commands from `.env` run as argument lists, inputs are validated, and git refs can't be passed as options.
- **Reports are sanitized** with DOMPurify before rendering, and CDN scripts are pinned with integrity hashes.
- Tests for these guards live in `tests/test_security.py` and run on every push.

## Cost controls

- Prompt caching on every agent's instructions and conversation, so repeated context costs about 10%.
- Cheaper models where quality allows: heads, testers and the Performance Lead run on a fast model, analysis runs on a stronger one.
- Trimmed tool output, capped web searches, a per-request token limit and a daily budget.

## Architecture

```mermaid
flowchart LR
    O["3D office<br/>(Three.js, Cloudflare)"] <-->|tasks, live updates| S[("Supabase<br/>Postgres + Realtime")]
    S <-->|claims tasks, writes results| R["Runner<br/>(Python, Anthropic SDK)"]
    R --> T["Tools: SEC EDGAR, NVD, web search,<br/>Solana RPC, git, Claude Code"]
```

- **Office** (`office/index.html`): a single-page Three.js scene. Each agent has a desk, a status, live monitors and a personnel file. Includes an Inbox (approvals, reports, reviews, memos, messages), a report reader and quick-action forms with PDF upload.
- **Database** (`schema.sql`, migrations): tasks, agents, events, reviews and feedback tables with row-level security and realtime.
- **Runner** (`company/`): picks up tasks by priority, runs each agent's tool loop, delegates, tests, retries and records everything. `checks.py` holds the citation and rule checks.

**Stack:** Python, Anthropic API (tool use, prompt caching), Supabase (Postgres, RLS, Realtime), Three.js, Cloudflare Workers, pytest.

## Try it

**Demo (no setup):** open `office/index.html` through any local web server, for example `python -m http.server` in the `office` folder. With no `config.js` it runs a simulated company so you can watch the flow.

**Full setup:**
1. Create a Supabase project and run `schema.sql`. Create your user under Authentication, turn off sign-ups, then add yourself as the owner:
   ```sql
   insert into public.owners (user_id) values ('<your user id>');
   ```
   Existing projects: run `migration_002_hr.sql`, `migration_003_feedback.sql` and `migration_004_owners.sql` in order instead.
2. Runner (Python 3.11+):
   ```bash
   pip install -r requirements.txt
   cp .env.example .env              # Supabase URL + service key, Anthropic key, SEC user agent
   cp profile.example.md profile.md  # only needed for the Career agents
   python -m company.runner
   ```
3. Office: copy `office/config.example.js` to `office/config.js` with the Supabase URL and anon key, then deploy the `office` folder (Cloudflare Pages or Workers static assets).
4. Tests: `python -m pytest -q`.

The service key only lives in `.env` on the runner's machine. `.env`, `profile.md` and `config.js` are in `.gitignore`.

## Why the checks exist

Each quality control came from watching the system fail on real tasks like equity valuation from SEC filings, security briefs and job-search work. Agents quoted numbers that weren't in their sources, so I added the citation checker. Reports claimed work that never happened, so I added receipts the runner builds from its own logs. Testers passed work that skipped part of the brief, so I added rule checks per task type and a Quality Lead on the final report.
