# soccer-signal-pipeline

Input one soccer match, and the pipeline runs **data layer → analysis layer → consensus layer → decision layer**, then writes one line of canonical JSON to `signals/latest.json` for an external order engine to poll. The order engine itself is **out of scope**.

```
stats (Gemini)  ─┐
injury (Grok)   ─┼─► tactics (Claude) ─┐
                 │                     ├─► consensus ─► decision ─► signals/latest.json
                 └─► verify (DeepSeek) ┘        ▲
                                        Polymarket CLOB (read-only)
```

## Install

Location: **`D:\soccer-signal-pipeline`**. See [Quick start](#quick-start-windows);
the short version is `.\run.ps1 -Command validate-config -Simulate`, which installs
the package on first use.

```bash
cd soccer-signal-pipeline
python -m venv .venv
# Windows: .venv\Scripts\activate      macOS/Linux: source .venv/bin/activate
pip install -e .
pip install -e ".[dev]"    # adds pytest
```

Requires Python 3.11+.

## Quick start (Windows)

The project lives at `D:\soccer-signal-pipeline`. Two launchers, both work from
any directory:

**`ssp.bat`** - for cmd.exe, or just double-click it for a menu:

```bat
ssp.bat                          opens an interactive menu
ssp.bat run --home USA --away Mexico --slug usa-vs-mexico --dry-run
ssp.bat run --home USA --away Mexico --slug usa-vs-mexico --simulate
ssp.bat watch --discover 3 --rounds 12 --interval 600
ssp.bat calibrate --live-only
ssp.bat validate-config --simulate
ssp.bat help
```

`ssp.bat` wraps `run.ps1`, which is needed because Windows blocks `.ps1` files by
default (execution policy) and `python -m soccer_signal_pipeline` only resolves
after an editable install. The bat file handles both, validates the command name,
and forwards every argument unchanged.

**`run.ps1`** - for PowerShell users:

```powershell
cd D:\soccer-signal-pipeline

# 1. check your key
.\run.ps1 -Command validate-config -Simulate

# 2. fully offline smoke test
.\run.ps1 -HomeTeam "USA" -AwayTeam "Mexico" -Slug "usa-vs-mexico" -DryRun

# 3. real models, mocked order book (uses your OpenRouter balance)
.\run.ps1 -HomeTeam "USA" -AwayTeam "Mexico" -Slug "usa-vs-mexico" -Simulate

# 4. see which models your region can reach
.\run.ps1 -Command list-models
```

> Use `-HomeTeam` / `-AwayTeam`, not `-Home`: `$Home` is a read-only PowerShell
> automatic variable and cannot be used as a parameter name. The `.bat` launcher
> has no such restriction - it takes plain CLI flags.

`run.ps1` switches to the project root itself. If the package is not installed it
runs `pip install -e .` once, and if that fails (no network) it falls back to
setting `PYTHONPATH=src` for that process only.

### Manual setup (equivalent)

```powershell
cd D:\soccer-signal-pipeline
python -m pip install -e .          # once; afterwards `python -m soccer_signal_pipeline` works anywhere
python -m pytest                    # 100 tests
```

If you prefer not to install, prefix each command with `$env:PYTHONPATH="src";`.
To set it for the whole session instead:

```powershell
$env:PYTHONPATH = "D:\soccer-signal-pipeline\src"
```

And to make it permanent for your user (new terminals only):

```powershell
[Environment]::SetEnvironmentVariable("PYTHONPATH", "D:\soccer-signal-pipeline\src", "User")
```

Requires Python 3.11+.

## Configure `.env`

The loader looks for `.env` in this order: the current directory and each parent,
then your **user home** (`C:\Users\<you>\.env`). That last step means a key
stored once in your home directory keeps working after the project moves to
another drive. Real environment variables always win over any file.

Both UTF-8 and UTF-16 files are accepted. PowerShell's `>` and `Out-File` write
UTF-16 by default, which other tools reject - this loader detects the BOM and
decodes correctly, so a hand-written `.env` never crashes the run. To be safe
anyway, on PowerShell 7 write with:

```powershell
"OPENROUTER_API_KEY=sk-or-v1-..." | Set-Content -Path .env -Encoding utf8NoBOM
```

### Option A — one OpenRouter key (fastest path to a real run)

Get a key at [openrouter.ai/settings/keys](https://openrouter.ai/settings/keys), then:

```powershell
"OPENROUTER_API_KEY=sk-or-v1-..." | Set-Content -Path D:\soccer-signal-pipeline\.env -Encoding utf8NoBOM
.\run.ps1 -Command validate-config -Simulate
```

That is the **only** key `--simulate` needs: all four agents are routed through
OpenRouter with a different model per role (`config/default.yaml → simulate.models`).

> **The key must be one `sk-or-v1-` followed by 64 hex characters (73 total).**
> If you see HTTP 401 `User not found`, the value is usually truncated or has the
> prefix duplicated (`sk-or-v1-sk-or-v1-...`). Check its length first.

### Region restrictions (HTTP 403)

Some OpenRouter routes are geo-blocked and answer
`403 This model is not available in your region.` rather than a clearer error.
On a China-based connection, Google / Anthropic / OpenAI ids are blocked while
DeepSeek, Llama, Qwen and Mistral work.

```powershell
.\run.ps1 -Command list-models
```

```
  OK     deepseek/deepseek-chat
  OK     meta-llama/llama-3.3-70b-instruct
  OK     qwen/qwen-2.5-72b-instruct
  OK     mistralai/mistral-small-3.2-24b-instruct
  403    google/gemini-2.5-flash        This model is not available in your region.
  403    anthropic/claude-sonnet-4.5    This model is not available in your region.
```

Copy a reachable id into `simulate.models` in `config/default.yaml`. The default
config already ships with a working set. A 403 also triggers the
`fallback_model` switch automatically, so one blocked agent does not kill the run.
A refused connection (`ProviderUnreachable`) fails over immediately rather than
retrying against a dead route, which is what kept one run at 4 minutes instead of
under a minute.

### The default model combination

The shipped config is a **three-model core**: DeepSeek leads, Qwen cross-checks,
Llama covers team news. Each role uses a different model family where that matters.

| Role | Model | Reasoning | Why |
|---|---|---|---|
| `tactics` | `deepseek/deepseek-v4-pro` | on, medium | primary prediction and decision reasoning - the hardest call gets the strongest model |
| `stats` | `deepseek/deepseek-v4.1-flash` | on, low | fast, cheap collection of numbers |
| `verify` | `qwen/qwen3-235b-a22b-2507` | on, low | a **different family** from the primary, so agreement actually means something |
| `injury` | `meta-llama/llama-4-maverick` | off | team news and line-ups; cheap and fast |

Why `verify` is Qwen and not another DeepSeek: the consensus layer measures the gap
between the two analysts. If both are the same model, they agree by construction and
the disagreement check becomes meaningless.

Cost-saving variant: set `verify` to `deepseek/deepseek-v4.1-flash` too. Cheaper,
but you lose the independent second opinion, so treat `confidence: high` as weaker.

### Thinking / reasoning mode

Reasoning is configured **per role**, not globally:

```yaml
simulate:
  reasoning:
    tactics: {enabled: true, effort: medium}
    stats:   {enabled: true, effort: low}
    verify:  {enabled: true, effort: low}
    injury:  {enabled: false}
```

Measured on this setup: DeepSeek returns normal JSON with reasoning on. The
`qwen3-*-thinking` variants spend the entire token budget on hidden reasoning and
return **empty content**, so the non-thinking `qwen3-235b-a22b-2507` is used instead.
If you do enable reasoning on a model that behaves that way, the error message says
so explicitly rather than failing mysteriously.

### What real models do that fixtures do not

Verified against live OpenRouter calls - each case is handled, not fatal:

| Behaviour | Handling |
|---|---|
| Writes a `tactics_summary` longer than 300 characters | Truncated at a word boundary; the probability estimate is kept |
| Uses a model id blocked for your region | 403 detected, `fallback_model` tried once |
| Route refuses the connection | Immediate failover, no wasted retries |
| Spends the whole budget on reasoning, returns nothing | Explicit error naming reasoning as the cause |
| Returns JSON wrapped in ``` fences | Fences stripped before parsing |
| Omits a field or sends probabilities not summing to 1 | One repair round with the validation error appended |

### Order-book protection

A real football book can be deeply broken: one live Galatasaray draw market showed
`bid 0.01 / ask 0.56`. Its mid (0.285) looks like a huge edge, but the only price you
can actually buy at is 0.56. Three gates stop that:

| Gate | Config | Default | Rationale |
|---|---|---|---|
| Cost basis | - | `best_ask` | you pay the ask, never the mid |
| Spread ceiling | `max_spread.{home,draw,away}` | 0.15 / **0.20** / 0.15 | the draw book is structurally the widest; a tighter limit rejected nearly every real draw market |
| Top-of-book size | `min_spread_liquidity` | 50 | below this nothing can trade |
| Ask depth | `min_ask_size.{home,draw,away}` | 100 / **50** / 100 | you can only buy what is offered; set these from your own order size |

`max_spread` and `min_ask_size` also accept a bare number (`max_spread: 0.15`) as
shorthand for one value everywhere.

> **These are sanity gates, not edge filters, and the defaults are deliberately loose.**
> Real football books run 0.33-0.99 wide, so a tradeable football market shows up
> rarely. That is expected: the system says `side: "none"` most of the time and that
> is the correct behaviour, not a fault. Calibrate both numbers against
> `signals/market_log.jsonl` after a week or two of `watch` data rather than guessing. Every rejection is logged with its reason and stored in the
diagnostics side-car, so you can see *why* a match was skipped:

```
INFO | no trade: draw: spread 0.550 > max 0.100; home: ask depth 35 < min 100 at 0.998
```

### Order-book log for backtesting

Every run appends one JSON line per side to `signals/market_log.jsonl`:

```json
{"timestamp":"2026-10-31T14:10:52+00:00","match":"USA vs Mexico","slug":"usa-vs-mexico","side":"home","best_bid":0.425,"best_ask":0.435,"mid":0.43,"spread":0.01,"bid_size":3200,"ask_size":2900,"liquidity":6100,"mode":"live"}
```

`mode` lets you drop fixture rows (`dry_run` / `simulate`) before a real backtest.
Inspect the history with:

```powershell
.\run.ps1 -Command show-log
.\run.ps1 -Command show-log --slug usa-vs-mexico --live-only
```

### watch: fill the log without spending tokens

A backtest needs the *same* market sampled several times before kick-off.
`watch` does that half only - it reads books and appends to the log, and **never
calls a model**, so it costs nothing to run continuously.

```powershell
# one sweep of an explicit match
.\run.ps1 -Command watch --match "Galatasaray SK|Trabzonspor|trsk-gal-tra-2026-05-01"

# auto-discover up to 3 readable soccer events, sweep every 10 minutes, 12 times
python -m soccer_signal_pipeline watch --discover 3 --rounds 12 --interval 600

# teams inferred from the event title
python -m soccer_signal_pipeline watch --slug trsk-gal-tra-2026-05-01
```

**Spend samples on books worth watching.** When you auto-discover, filter out
markets that can never trade:

| Flag | Default | Effect |
|---|---|---|
| `--min-liquidity SIZE` | `0` | skip events whose best side has less top-of-book size |
| `--max-spread SPREAD` | none | skip events where every side quotes wider (drops 0.001/0.999 placeholder books) |
| `--sort soonest\|liquidity` | `soonest` | order by kick-off, or densest book first |
| `--scan-limit N` | `40` | inspect at most N events (each is a network call) |

Measured on a live feed with three discoverable soccer events:

```
--discover 5                    -> 3 matches (includes 0.98-wide placeholder books)
--discover 5 --min-liquidity 200 -> 1 match  (isp-che-pun-2026-03-22)
--discover 5 --max-spread 0.5    -> 1 match  (trsk-gal-tra-2026-05-01)
```

Why `--scan-limit` exists: every candidate costs one book request, so a filter that
rejects most of the feed would otherwise walk hundreds of events. With a cap of 10
a sweep finishes in ~40 s instead of running for minutes.

`watch` always uses `market.mode: event`, because real match events publish
per-side market slugs (`...-gal`, `...-draw`, `...-tra`) that only the event
resolver can map.

### calibrate: set the thresholds from data, not guesswork

Once the log has real samples, ask what each candidate threshold would actually
admit:

```powershell
# either form works
python analyze_spread.py --live-only
.\run.ps1 -Command calibrate -Extra --live-only
```

```
spread quantiles (live book)
side    count    p10    p25    p50    p75    p90    p95    p99    max
home        2  0.997  0.997  0.997  0.997  0.997  0.997  0.997  0.997
draw        4  0.330  0.330  0.655  0.982  0.984  0.985  0.986  0.986
away        2  0.980  0.980  0.980  0.980  0.980  0.980  0.980  0.980

pass rate if max_spread were set to...
 max_spread     home     draw     away  overall
       0.20       0%       0%       0%       0%
       0.50       0%      50%       0%      25%

pass rate if min_ask_size were set to...
    min_ask     home     draw     away
         25     100%      50%     100%
        100       0%      25%     100%

joint pass rate (spread <= X AND ask >= Y), overall across sides
                ask>=25     ask>=50    ask>=100    ask>=200
 spread<=  0.20          0%          0%          0%          0%
 spread<=  0.50          0%          0%          0%          0%

with your CURRENT config:
  home  spread<=0.15 & ask>=100  ->  0% of 2 samples
  draw  spread<=0.20 & ask>=50   ->  0% of 4 samples
  away  spread<=0.15 & ask>=100  ->  0% of 2 samples

suggestions
  draw  only 4 sample(s); collect more before tuning
  NOTE: only 2 sample(s) on the thinnest side. Collect several days of `watch`
        data before trusting these numbers; 30+ per side is the minimum.
```

What each section tells you:

| Section | Question it answers |
|---|---|
| quantiles | where do real spreads actually sit per side |
| `max_spread` ladder | how many books would each ceiling admit |
| `min_ask_size` ladder | how many books have enough depth |
| **joint** | how many clear **both** - the only number that becomes trades |
| current config | what your shipped settings would admit today |
| suggestions | p75 / p90 per side, plus a sample-size warning |

Options: `--live-only` (drop fixtures), `--thresholds 0.1 0.15 0.2`,
`--depths 25 50 100 200`, `--log PATH`.

> The joint table matters most: the two gates multiply. A book can pass the
> spread gate and fail on depth, so tuning one threshold in isolation overstates
> how many trades you would actually get.

The console also prints the book and the decision for every run:

```
INFO | book home: bid 0.4250 x3200 | ask 0.4350 x2900 | mid 0.4300 | spread 0.0100
INFO | chose home: model 0.470 vs entry costs, edge +0.0050 (fee 0.020 + slip 0.010), kelly 0.0300 (cap 0.030)
```

### Option B — five providers, one per agent (full live mode)

| Variable | Provider | Used by |
|---|---|---|
| `GEMINI_API_KEY` | Gemini | stats agent (primary) |
| `XAI_API_KEY` | Grok (xAI) | injury agent (primary) |
| `ANTHROPIC_API_KEY` | Claude | tactics agent (primary) |
| `DEEPSEEK_API_KEY` | DeepSeek | verify agent (primary) |
| `OPENAI_API_KEY` | ChatGPT | fallback for stats / tactics |
| `OPENROUTER_API_KEY` | OpenRouter | optional; used by `--simulate` |

Check everything:

```bash
python -m soccer_signal_pipeline validate-config
```

```
gemini      model=gemini-2.5-pro                     GEMINI_API_KEY         OK
grok        model=grok-3                             XAI_API_KEY            MISSING
...
agent routing:
  stats    -> gemini (gemini-2.5-pro)  [fallback chatgpt]
  injury   -> grok (grok-3)  [fallback gemini]
  tactics  -> claude (claude-sonnet-4-5)  [fallback chatgpt]
  verify   -> deepseek (deepseek-chat)  [fallback gemini]
Missing API keys - add them to .env (see .env.example):
  - grok: XAI_API_KEY
```

It exits `1` when a required key is missing or the YAML is invalid.

## Three run modes

| Mode | LLM calls | Order book | Network | Use it for |
|---|---|---|---|---|
| `--dry-run` | fixtures | fixtures | none | end-to-end smoke test, CI |
| `--simulate` | **real models** | fixtures | model API only | trying the pipeline with your OpenRouter balance |
| (default) | real models | **real CLOB** | everything | production signals |

### Dry run (no keys, no network)

```bash
python -m soccer_signal_pipeline run \
  --home "USA" --away "Mexico" --slug "usa-vs-mexico" \
  --dry-run --out signals/
```

Every provider is replaced by a local JSON fixture and Polymarket is served from
`fixtures/polymarket_binary_book.json`, so the output is deterministic.

### Simulate (real models, mock market)

```bash
python -m soccer_signal_pipeline run \
  --home "USA" --away "Mexico" --slug "usa-vs-mexico" \
  --simulate --out signals/
```

All four agents really call OpenRouter; only the order book is mocked, so **no
order is ever implied**. You will see real per-agent latency:

```
INFO | pipeline start (fail_fast=True, mode=simulate)
INFO | stats ok in 4310 ms
INFO | injury ok in 2870 ms
INFO | tactics ok in 9120 ms
INFO | verify ok in 6640 ms
INFO | consensus medium (max gap 0.041)
INFO | markets: {'home': 0.43, 'draw': 0.27, 'away': 0.29}
INFO | signal side=home edge=+0.0120 kelly=0.0300 confidence=medium
```

Real models disagree more than fixtures do, so `confidence` is usually `medium`
or `low` and the analyst `reason` text is genuinely generated.

Pick cheaper or free models by editing `simulate.models` in `config/default.yaml`
- any id from [openrouter.ai/models](https://openrouter.ai/models) works, and
  appending `:free` uses OpenRouter's zero-cost tier (tighter rate limits, looser
  JSON compliance - the one-retry repair in `agents/_common.py` covers most of it).

### auto: no team names needed

`--auto` finds the next real match on Polymarket and runs it end to end:

```powershell
.\run.ps1 -Command run -Extra --auto --simulate
python -m soccer_signal_pipeline run --auto --simulate          # same thing
ssp.bat run --auto --simulate                                    # via the .bat launcher
```

```
INFO | auto-selected: Charlotte FC vs Orlando City SC (mls, 1.2h to kick-off, slug mls-clt-orl-2026-10-31)
```

Options:

| Flag | Default | Meaning |
|---|---|---|
| `--window HOURS` | `24` | how far ahead to look for a match |
| `--next N` | `1` | take the Nth upcoming match instead of the soonest |
| `--allow-started` | off | fall back to matches that kicked off in the last 3h |

**How it finds matches**: Polymarket's `soccer` tag is dominated by finished and
long-dated events, so the real fixtures live under league tags. Discovery sweeps
`epl`, `ucl`, `uel`, `bundesliga`, `ligue-1`, `ligue-2`, `mls`,
`primeira-liga`, `efl-championship`, `serie-a` and `soccer`, keeps events whose
kick-off falls inside the window, and requires an actual home/draw/away market
(the `-total-corners`, `-player-props`, `-exact-score` siblings are skipped).

Measured on a live feed: **36 matches** within 24 h across EPL, Bundesliga,
EFL Championship, Ligue 2 and MLS.

> `--auto` implies live order books (a real fixture has no entry in the offline
> fixture file), so it needs working model credentials too. Use `--simulate` to
> call real models through OpenRouter, or drop it entirely for a full live run.

### Real run

```bash
python -m soccer_signal_pipeline run \
  --home "USA" --away "Mexico" --slug "usa-vs-mexico" \
  --out signals/
```

Optional flags:

| Flag | Meaning |
|---|---|
| `--dry-run` | fixture providers + fixture books, no network |
| `--simulate` | real models via `simulate.provider` (OpenRouter), mock books |
| `--condition-id 0x...` | use a Polymarket condition id instead of a slug |
| `--out PATH` | signal directory (default `runtime.signal_dir`) |
| `--no-fail-fast` | degrade instead of aborting on a failed step |
| `--timezone Asia/Shanghai` | zone for the archive timestamp |
| `--config PATH` | alternate YAML config |

`--dry-run` and `--simulate` are mutually exclusive.

Logs (loguru, match-scoped) show each agent's duration and the consensus result:

```
INFO | pipeline start (fail_fast=True, dry_run=False)
INFO | stats ok in 8210 ms
INFO | injury ok in 6104 ms
INFO | tactics ok in 12930 ms
INFO | verify ok in 17445 ms
INFO | consensus high (max gap 0.020)
INFO | markets: {'home': 0.43, 'draw': 0.27, 'away': 0.29}
INFO | signal side=home edge=+0.0100 kelly=0.0300 confidence=high
INFO | signal written to signals\latest.json
```

Exit codes: `0` success, `1` error (bad config/request), `2` pipeline aborted (no file written).

## Signal fields

`signals/latest.json` is **exactly these nine keys, in this order**, one line, UTF-8, no extra fields:

| Field | Type | Meaning |
|---|---|---|
| `match` | string | `"{home} vs {away}"`, e.g. `"USA vs Mexico"` |
| `market` | string | market type, currently always `"moneyline"` |
| `side` | `"home" \| "draw" \| "away" \| "none"` | the side to buy; `"none"` means **do not trade** |
| `model_prob` | float | the model probability of the chosen side |
| `polymarket_mid` | float | Polymarket mid price `(best_bid + best_ask) / 2` at decision time |
| `edge` | float | `model_prob - mid - fee - slippage` (already net of costs) |
| `kelly_fraction` | float | half-Kelly stake, `0 ≤ f ≤ decision.max_kelly`; `0` when `edge ≤ 0` |
| `confidence` | `"high" \| "medium" \| "low"` | agreement between the two analysts |
| `reason` | string | one line: every agent's key numbers plus the consensus |

Example:

```json
{"match":"USA vs Mexico","market":"moneyline","side":"home","model_prob":0.47,"polymarket_mid":0.43,"edge":0.01,"kelly_fraction":0.03,"confidence":"high","reason":"stats xG 1.62-0.98 form 6W2D2L; injury better (out: Mexico striker A); tactics 0.48/0.27/0.25 adj +0.04; verify 0.46/0.28/0.26 (bivariate Poisson on xG with home multiplier); consensus 0.47/0.28/0.26 conf high gap 0.020; home model 0.470 vs mid 0.430 edge +0.010 kelly 0.030"}
```

How the numbers are produced:

- **consensus**: per-side gap `|tactics − verify|` is compared to `consensus.home_draw_th / draw_th / away_th`. Within tolerance → mean of the two, with confidence `high` when the largest gap ≤ `high_th`, `medium` when ≤ `max(tolerances)`, else `low`. Beyond tolerance → one **reconcile round** re-runs both analysts with each other's numbers, and confidence is capped at `medium` (still disagreeing → `low`).
- **edge**: the tradable side with the largest net edge is chosen; `slippage` switches to `slippage_high_spread` when `spread > high_spread_threshold` **or** `liquidity < min_liquidity`.
- **kelly**: `b = 1/mid − 1`, `f = (p(b+1) − 1)/b`, output `clip(max(0, f/2), 0, max_kelly)`; `edge ≤ 0` forces `0`.
- A side with no Polymarket market (often `draw` in a binary market) is skipped; if no side is tradable the run fails with an explicit error.

## How the order engine consumes `latest.json`

**Most runs produce `side: "none"`.** Real football order books are too wide or too
thin to trade most of the time, and the decision layer refuses them on purpose. A
consumer should treat "no signal" as the normal state:

1. Read the whole file and `json.loads` it; on `JSONDecodeError`, skip this tick.
2. **Ignore `side == "none"` or `kelly_fraction == 0` and wait for the next tick.**
   Long gaps between tradable signals are expected, not evidence of a fault.
3. Size the stake as `kelly_fraction × bankroll`; treat `confidence == "low"` as half
   size or skip.
4. Re-check `polymarket_mid` against the live book before ordering - it is a snapshot.
5. Watch `signals/latest_diagnostics.json` `rejection` field to see *why* nothing
   traded (spread vs depth vs edge), so a long dry spell can be diagnosed rather than
   assumed broken.

The writer always **writes a temp file and then `os.replace`s** it into place, so a reader never sees a partial document. Poll it like this:

```python
import json, time
from pathlib import Path

SIGNAL = Path("signals/latest.json")

def poll(interval: float = 5.0):
    last_mtime = 0.0
    while True:
        try:
            mtime = SIGNAL.stat().st_mtime
        except FileNotFoundError:
            time.sleep(interval)
            continue
        if mtime != last_mtime:               # only act on a new file
            last_mtime = mtime
            signal = json.loads(SIGNAL.read_text(encoding="utf-8"))
            if signal["side"] != "none" and signal["kelly_fraction"] > 0:
                place_order(signal)           # your runner, out of scope here
        time.sleep(interval)
```

Each write also archives `signals/archive/{timestamp}_{match}.json`, so an mtime
change means a genuinely new run.

## Layout

```
src/soccer_signal_pipeline/
  cli.py            argparse entry: run / watch / validate-config / show-latest
                    / list-models / show-log
  config.py         pydantic Settings (yaml + .env + SSP_* overrides)
  models.py         every pydantic model; SignalJSON is the 9-field contract
  errors.py         PipelineError family
  providers/        base.LLMProvider.chat is the only model-call boundary
                    openrouter_provider.py = one gateway, one model per agent
  agents/           one run(provider, match, upstream) function per agent
  consensus.py      gap comparison, confidence bucket, reconcile prompt
  decision.py       edge, spread/depth gates, half-Kelly (pure functions)
  polymarket.py     CLOB REST client, binary/event/negrisk modes, retries
  market_log.py     append-only book history for backtests (JSONL)
  watch.py          book-only sampling, no model calls
  pipeline.py       orchestration, fallbacks, timing, reason assembly
  signal_writer.py  atomic single-line write + diagnostics + archive
  prompts/*.md      all prompt text (no long strings in Python)
config/default.yaml every numeric threshold + OpenRouter/simulate model map
fixtures/           dry-run provider answers and books
signals/            runtime output (gitignored)
tests/              pytest suite
```

Change any threshold in `config/default.yaml` — no numbers are hard-coded outside it.

## Tests

```bash
pytest
```

Covers the four consensus branches, edge sign / Kelly clipping / extreme prices / slippage switching, atomic writing and field order, Polymarket book parsing and offline isolation, provider retries, OpenRouter fallback-model switching, `--simulate` wiring, reconcile and degrade paths, and the full dry-run CLI.

## Optional extras

- `market.mode: negrisk` in `config/default.yaml` reads one negative-risk event with `home/draw/away` tokens instead of per-side binary markets.
- `pip install -e ".[polymarket-pandas]"` installs the optional `polymarket-pandas` adapter package; the client itself only needs `httpx`.
- `_compat.py` falls back to small stdlib equivalents if `tenacity` / `loguru` are absent, so the pure layers stay testable in a minimal environment. A normal install uses the real packages.
