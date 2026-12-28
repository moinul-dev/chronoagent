<div align="center">

# ⏱ ChronoAgent

### The $0/month AI Agent Orchestrator powered entirely by GitHub Actions

**No servers. No Docker. No database. No bill.**<br>
Your agents run on GitHub Actions, their state lives in Git, and a free Cloudflare Worker is the webhook gateway.

[![Live Dashboard](https://img.shields.io/badge/▶_Live_Dashboard-chronoagent.moinulstudio.xyz-38bdf8?style=for-the-badge)](https://chronoagent.moinulstudio.xyz)
[![Run Agent](https://github.com/moinul-dev/chronoagent/actions/workflows/run-agent.yml/badge.svg)](https://github.com/moinul-dev/chronoagent/actions/workflows/run-agent.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-a78bfa.svg?style=for-the-badge)](LICENSE)
[![Cost](https://img.shields.io/badge/Cost-%240%2Fmonth-34d399?style=for-the-badge)](#why-chronoagent)
[![Python 3.11](https://img.shields.io/badge/Python-3.11-3776AB?style=for-the-badge&logo=python&logoColor=white)](core/engine.py)

**[Live demo → chronoagent.moinulstudio.xyz](https://chronoagent.moinulstudio.xyz)** · [Templates](templates/) · [Moinul Studio](https://moinulstudio.xyz)

</div>

---

## Why ChronoAgent?

Agent frameworks are great — until the invoice arrives. ChronoAgent asks a simple question: *you already have GitHub Actions, Git, and free-tier LLM APIs… why are you paying for an orchestrator?*

| | LangGraph Cloud / Temporal | **ChronoAgent** |
|---|---|---|
| **Monthly cost** | **$49+/mo** | **$0/mo** |
| Compute | Their cloud | GitHub Actions (free minutes) |
| State storage | Postgres / Redis you manage | Git orphan branch (`state-ledger`) |
| Resume after failure | ✅ (paid checkpoints) | ✅ (committed after every step) |
| Webhook triggers | Paid tier / self-host | Free Cloudflare Worker |
| Trace viewer | Their dashboard | Free Cloudflare Pages dashboard |
| Dependencies | Heavy SDKs | `pyyaml` + `httpx` — that's it |
| Lock-in | High | None — it's just Git + YAML |
| Setup time | Hours | **~2 minutes** |

The killer feature is **resume, never restart**. State is committed to the `state-ledger` branch after *every* step. Hit a Gemini rate limit at step 9 of 10? Resume runs only step 10. No quota re-spent, no work lost, no babysitting.

## Architecture

```mermaid
flowchart LR
    U["👤 You / any HTTP client"] -->|"POST /trigger"| W["⚡ api.moinulstudio.xyz<br/>Cloudflare Worker (free)"]
    W -->|"repository_dispatch"| A["🤖 GitHub Actions<br/>Run ChronoAgent workflow"]
    S["⏰ Daily cron"] --> A
    M["🖱 Manual dispatch<br/>+ resume_run_id"] --> A
    A --> E["core/engine.py<br/>agent.yaml steps"]
    E -->|"GEMINI_API_KEY<br/>(free tier)"| L["🧠 Gemini / OpenRouter / Groq"]
    E -->|"commit after every step"| G[("🌿 state-ledger branch<br/>runs/&lt;run_id&gt;/step_&lt;n&gt;.json")]
    G -->|"GitHub API / raw JSON"| D["📊 chronoagent.moinulstudio.xyz<br/>Cloudflare Pages dashboard"]
    D -->|"Trigger Agent button"| W
```

Everything in that diagram is free tier, forever, at personal-project scale.

## Quickstart (3 steps, ~2 minutes)

1. **Fork** this repo.
2. **Add your free `GEMINI_API_KEY`** — get one from [Google AI Studio](https://aistudio.google.com/apikey), then in your fork go to *Settings → Secrets and variables → Actions → New repository secret* and name it `GEMINI_API_KEY`. (Prefer OpenRouter or Groq? Add `OPENROUTER_API_KEY` or `GROQ_API_KEY` instead — the router falls back automatically.)
3. **Run it** — open the *Actions* tab → **Run ChronoAgent** → *Run workflow*. Watch each step commit its trace to the `state-ledger` branch, then view the run on the [dashboard](https://chronoagent.moinulstudio.xyz) (point the repo box at your fork).

That's it. The daily cron is already scheduled; edit `agent.yaml` to make the agent yours.

## Write your own agent

Agents are declarative YAML. Later steps interpolate earlier outputs with `{{output_key}}`:

```yaml
name: daily-briefing
description: Gather, prioritise, summarise.
steps:
  - id: gather
    name: Gather today's focus areas
    model: gemini-3.5-flash-lite
    output_key: focus_areas
    prompt: |
      List five focus areas for a busy founder today, one line each.
  - id: briefing
    name: Write the briefing
    model: gemini-3.5-flash-lite
    output_key: briefing
    prompt: |
      Write a morning briefing under 180 words from these focus areas:

      {{focus_areas}}
```

Ready-to-fork templates:

- [`templates/01-daily-briefing/agent.yaml`](templates/01-daily-briefing/agent.yaml) — morning briefing in three steps
- [`templates/02-lead-researcher/agent.yaml`](templates/02-lead-researcher/agent.yaml) — niche research → pain points → outreach angles → 7-day plan

### Models

| `model:` value | Provider | Secret needed |
|---|---|---|
| `gemini-3.5-flash-lite` (default) | Google Gemini free tier | `GEMINI_API_KEY` |
| `openrouter:meta-llama/llama-3.3-70b-instruct:free` | OpenRouter free models | `OPENROUTER_API_KEY` |
| `groq:llama-3.3-70b-versatile` | Groq free tier | `GROQ_API_KEY` |

HTTP 429s are handled cleanly: the failed step is recorded in the ledger with a clear message, and the run resumes later instead of crashing.

## Run it locally

```bash
pip install -r requirements.txt
export GEMINI_API_KEY="your-free-key"
python -m core.engine --config agent.yaml
python -m core.engine --resume <run_id>   # skip succeeded steps
```

## Trigger from anywhere (webhook gateway)

Deploy the free Cloudflare Worker in [`worker/`](worker/) and any HTTP client can start a run:

```bash
curl -X POST https://api.moinulstudio.xyz/trigger \
  -H "Content-Type: application/json" \
  -d '{"config": "agent.yaml"}'

# Resume a paused run:
curl -X POST https://api.moinulstudio.xyz/trigger \
  -H "Authorization: Bearer $WEBHOOK_SECRET" \
  -H "Content-Type: application/json" \
  -d '{"resume_run_id": "daily-briefing-20261228-020000-abc123"}'
```

Worker setup: `cd worker && wrangler deploy`, then set secrets with `wrangler secret put GITHUB_TOKEN` (fine-grained token, Contents read/write on this repo) and optionally `wrangler secret put WEBHOOK_SECRET`. The dashboard in [`dashboard/`](dashboard/) is a single static file — deploy it to Cloudflare Pages as-is.

## How the ledger works

- Traces live on an **orphan branch** named `state-ledger`, so run history never pollutes `main`.
- Each step is one JSON file: `runs/<run_id>/step_<n>.json` with status, timestamps, duration, full input prompt, output, and error if any.
- Writes use git plumbing (`hash-object`, `update-index`, `commit-tree`) against a temporary index — your working tree and checked-out branch are never touched.
- The dashboard reads traces straight from the GitHub API. No backend, no database, nothing to host.

## Repository layout

```
chronoagent/
├── agent.yaml                        # your agent (edit me)
├── core/
│   ├── engine.py                     # DAG runner: --config / --run-id / --resume
│   ├── git_ledger.py                 # orphan-branch JSON state ledger
│   └── llm_router.py                 # Gemini / OpenRouter / Groq via httpx
├── templates/                        # ready-to-fork agents
├── .github/workflows/run-agent.yml   # dispatch + webhook + daily cron
├── worker/                           # Cloudflare Worker webhook gateway
├── dashboard/index.html              # single-file trace viewer (Pages)
└── tests/                            # ledger + engine tests (mocked LLM)
```

## Roadmap

- [ ] Parallel step groups (`depends_on`) within one Actions job
- [ ] Matrix fan-out: one step, many inputs, one job per shard
- [ ] Human-in-the-loop approval steps via GitHub Issues
- [ ] Cost/quota meter in the dashboard (free-tier usage per provider)
- [ ] One-click "Deploy to Cloudflare" buttons for Worker + dashboard
- [ ] More templates: content pipeline, repo summariser, inbox triage

## 💼 Want this set up for your business?

ChronoAgent is built and maintained by **[Moinul Studio](https://moinulstudio.xyz)**. If you want a custom $0-cost agent pipeline — lead research, daily briefings, content workflows, or something entirely yours — set up and handed over ready to run:

📧 **[hello@moinulstudio.xyz](mailto:hello@moinulstudio.xyz)** · 🌐 **[moinulstudio.xyz](https://moinulstudio.xyz)**

## License

[MIT](LICENSE) — fork it, ship it, keep the $49/month.

<div align="center">

**⭐ Star the repo if $0 infrastructure makes you smile.**

</div>
