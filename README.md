# J.A.R.V.I.S.

A personal AI assistant for Windows, powered by Claude. See `JARVIS_Master_Plan.pdf` for the full plan.

**Current stage: Phase 5.** Talk to JARVIS ("Hey JARVIS…", a double clap or Ctrl+Alt+J) or type to it. A sci-fi
HUD opens when it wakes. It knows your voice, and it can start coding projects, fix errors and watch your code.

## HUD

In voice mode a fullscreen HUD opens when JARVIS wakes and minimises when it goes back to sleep (or when it opens
an app for you). It shows the arc reactor (or a gold holographic globe: press **T**), live system stats (CPU, GPU,
memory, battery, drives, network), what you said, the reply as it streams, tool activity, the model in use, cost
and voice ID. Click the reactor to wake JARVIS. It runs in Microsoft Edge's app mode, so there's nothing to install.
For typed mode: `python -m jarvis --hud`. Turn it off with `--no-hud` or `hud.enabled: false`.

## Developer mode

| Say | What happens |
|---|---|
| "Start a project on a face-recognition attendance system" | Opus writes an implementation plan; JARVIS creates the folder in `dev.projects_root` with PLAN.md, README, AGENTS.md (a brief Antigravity's agent reads), runs `git init` and opens it in Antigravity |
| "Check my-app for errors and fix them" | runs the checks (TypeScript/lint or Python), reads the files, fixes them, re-checks until clean |
| "I'm working on my-app, keep an eye on it" | watches the project; when a save introduces new errors, JARVIS speaks up: "Shall I fix it?" |
| "Run npm install in my-app" | runs it after you approve the exact command |
| "Undo your changes" | puts back every file JARVIS changed (backups in `data/backups/`) |

Changing files asks once per project per conversation ("Let me edit files in my-app?"); creating new files inside
the projects folder doesn't ask. Commands always ask, and destructive ones (format, `rm -rf /`, diskpart…) are refused.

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
.venv\Scripts\python -m jarvis --voice     # talk (or double-click jarvis.bat)
.venv\Scripts\python -m jarvis             # type
```

## Voice

Say **"Hey JARVIS"**. A rising chime means it's listening. Say your request and pause. JARVIS answers
out loud, then keeps listening for about 6 seconds, so you can carry on without the wake word. Stay
quiet (falling chime) or say "that's all" and it goes back to waiting for "Hey JARVIS".

| Part | What | Where it runs |
|---|---|---|
| Wake word | openWakeWord "hey jarvis" | laptop CPU |
| End of speech | Silero VAD | laptop CPU |
| Speech to text | faster-whisper `large-v3-turbo` (about 0.3 s per request) | your RTX GPU (falls back to the CPU) |
| Voice | Edge-TTS `en-GB-RyanNeural`, spoken sentence by sentence as the reply streams | online (offline: Windows voice) |

Two wake detectors run together: openWakeWord (instant) and Whisper listening for the name "Jarvis" in
short bursts of speech (works with any accent, all on the laptop). You can also say it in one breath:
"Jarvis, open Chrome".

**Not waking up?** Run `.venv\Scripts\python -m jarvis --mic-test`. It shows a live mic level, the wake
score and what Whisper heard, and suggests a `mic_gain` if your mic is quiet.

A **double clap** (two claps within about a second) also wakes JARVIS. Tune it with `clap_sensitivity`.

## Voice ID: only your voice

```powershell
.venv\Scripts\python -m jarvis --enroll Vishnu                 # the first voice enrolled is the owner
.venv\Scripts\python -m jarvis --enroll Ravi --role guest       # someone else you allow
.venv\Scripts\python -m jarvis --voices                         # list
.venv\Scripts\python -m jarvis --forget Ravi                    # remove
```

Enrolling takes about a minute: read five sentences aloud. JARVIS stores a voiceprint (in `data/voices/`, never
uploaded) and checks every spoken request against it. Unknown voices are ignored (`strangers: ignore`) or limited
to safe actions (`strangers: guest`).

| Role | Can do |
|---|---|
| owner | everything (PIN actions too) |
| trusted | everything except PIN-protected actions |
| guest | safe actions only: no closing apps, power, sending... |

Very short phrases (under a second, like "yes") can't be checked on their own, so they count as whoever the
conversation is with. If JARVIS sometimes doesn't recognise you, lower `voice_id_threshold` a little; the match
score is shown after each request (`🔊 Vishnu (owner) · match 0.78`). Until someone is enrolled, JARVIS obeys anyone.

Actions that need permission are asked out loud: answer "yes" or "no". Ctrl+C stops JARVIS mid-sentence;
press it again while it's waiting to quit. Tune the wake sensitivity, voice and timings under `voice:` in
`config.yaml`. The first `--voice` run downloads the Whisper model (about 1.6 GB).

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
  voice/
    session.py          the voice loop: wake -> listen -> think -> speak -> follow-up
    mic.py              microphone stream (16 kHz, 80 ms chunks)
    listen.py           wake word + recording until you pause
    stt.py              Whisper speech to text (GPU)
    tts.py              JARVIS's voice, streamed sentence by sentence
    sounds.py           chimes
    clap.py             double-clap detection
    voiceid.py          voiceprints, roles (owner / trusted / guest)
    enroll.py           --enroll / --voices / --forget
    hotkey.py           Ctrl+Alt+J wake hotkey
  hud/
    server.py           aiohttp server: page + WebSocket of live events and system stats
    window.py           Edge app-mode window: show on wake, minimise on sleep
    controller.py       when the HUD shows and hides
    static/index.html   the HUD itself (canvas reactor / hologram, panels, transcript)
  dev/
    projects.py         project detection, checks, editors, backups/undo
    watcher.py          re-checks a project when you save and raises alerts
  events.py             event bus (core -> HUD, watchers -> voice)
  tools/
    registry.py         @tool decorator: builds the schema from type hints + docstring
    system.py           time, status, volume, brightness, lock, power
    apps.py             open/close/list apps (Start menu lookup), open websites
    files.py            find, list and open files
    dev.py              projects, editor, read/write/edit files, commands, checks, watch, undo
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
