# J.A.R.V.I.S.

A personal AI assistant for Windows, powered by Claude. See `JARVIS_Master_Plan.pdf` for the full plan.

**Current stage: Phase 1.** You type, JARVIS replies and acts on the PC. Voice comes in Phase 2.

## Setup

```powershell
# 1. Python 3.12 virtual environment (uv is already installed)
uv venv --python 3.12 .venv
uv pip install --python .venv\Scripts\python.exe -r requirements.txt

# 2. API key
copy .env.example .env      # then paste your key from https://console.anthropic.com

# 3. (optional) PIN for high-risk actions
.venv\Scripts\python -m jarvis --set-pin

# 4. Run
.venv\Scripts\python -m jarvis
```

## Things to try

- "What's my battery and how much disk space is left?"
- "Open Antigravity" / "Open WhatsApp" / "Close Chrome"
- "Set volume to 30 and brightness to 70"
- "Find the PDFs I downloaded this week and open the newest one"
- "Search the web for today's tech news and give me the top three"
- "Open YouTube and search for lo-fi music"
- "Shut down in 5 minutes", then "cancel the shutdown"

Terminal commands: `/help`, `/tools`, `/mode auto|fast|smart`, `/effort low|medium|high`, `/cost`, `/reset`, `/exit`.
Ctrl+C cancels a running request.

## Hybrid brain and cost meter

Every request starts on **Haiku 5.5** (fast and cheap). When a request needs real thinking (planning, coding,
debugging, analysis, long writing), Haiku hands it to **Opus 5.5** through an internal `escalate_to_expert` tool,
and you'll see `↗ handing to Opus 5.5`. The next request starts on Haiku again.

After every reply, a meter line shows which model(s) answered, the tokens used and the estimated cost:

```
  ⚡ Haiku 5.5 → Opus 5.5 · 6.2K in / 0.9K out · ≈$0.021 · session $0.034 · ≈$4.96 of $5.00 left
```

`/cost` shows totals by model for the session and all time (saved in `data/usage.json`). Set your credit in
`config.yaml` under `billing.credit_usd`. These are list-price estimates; the Usage page at console.anthropic.com is exact.

| Mode | Behaviour |
|---|---|
| `auto` (default) | Haiku first, Opus for hard requests |
| `fast` | Haiku only: cheapest, quickest |
| `smart` | Opus only: smartest, slower, costs the most |

## How it works

```
jarvis/
  main.py               terminal interface
  config.py             loads config.yaml + .env
  log.py                debug log + audit log (data/logs/)
  brain/
    agent.py            streaming Claude loop + hybrid fast/expert routing
    costs.py            cost meter: per-request estimate, session and all-time totals
    persona.py          JARVIS's personality and rules (system prompt)
    permissions.py      SAFE / CONFIRM / VERIFY / BLOCKED gate, PIN storage
  tools/
    registry.py         @tool decorator: builds the schema from type hints + docstring
    system.py           time, status, volume, brightness, lock, power
    apps.py             open/close/list apps (Start menu lookup), open websites
    files.py            find, list and open files
tests/                  run with: .venv\Scripts\python -m pytest
```

### Adding a new ability

Write a function in `jarvis/tools/` and decorate it. That's all:

```python
@tool(tier=Tier.CONFIRM, confirm="Empty the recycle bin")
def empty_recycle_bin() -> str:
    """Permanently delete everything in the Recycle Bin."""
    ...
    return "Recycle Bin emptied."
```

If you create a new module, import it in `jarvis/tools/__init__.py`.

### Permission tiers

| Tier | Behaviour | Examples |
|---|---|---|
| SAFE | runs immediately | open apps, volume, find files |
| CONFIRM | asks you y/n first | close apps, shutdown/restart, run .exe files |
| VERIFY | y/n plus your PIN | (later: payments, rollbacks, deletes) |
| BLOCKED | never runs | (later: banking, password changes) |

The tiers are enforced in code, whatever the model decides. Every action is logged to `data/logs/actions.jsonl`.

### Settings (`config.yaml`)

- `brain.mode`, `fast_model`, `smart_model`: the hybrid setup.
- `brain.smart_effort`: how hard Opus thinks (`low` is fastest, `high` is deepest). `fast_effort` does the same for Haiku.
- `billing.credit_usd`: the credit you bought, so the meter can show what's left.
- `apps`: extra names for apps. Anything else is found in the Start menu automatically.
- `search_roots`: folders that `find_files` searches.
