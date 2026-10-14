# Demo runbook

Everything below is run from the repo root on the current branch. Every command
uses the project venv; there is no bare `python` or `pytest` anywhere in this
document.

## Windows

On Windows the runner is `demo\run_arm.ps1`, a PowerShell port of
`demo/run_arm.sh` with identical behaviour. The venv lives in
`.venv\Scripts\python.exe` and the task project is generated under `%TEMP%`.
Replace the `bash demo/run_arm.sh …` lines below with:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File demo\run_arm.ps1 <baseline|routed> <n> [--dry-run] [--force]
```

Rehearse with quoted paths, because the repo path may contain spaces:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File demo\run_arm.ps1 routed   1 --dry-run --force
powershell -NoProfile -ExecutionPolicy Bypass -File demo\run_arm.ps1 baseline 1 --dry-run --force
```

The `report`, `dashboard` and `agent-config` commands are plain Python and run
unchanged on Windows (use `.venv\Scripts\python.exe -m tamias.cli …`).

The demo is one small task run twice under two arms:

| arm | proxy flags | what it records |
| --- | --- | --- |
| `baseline` | `--router-mode shadow` | 7 STAY / 5 SWITCH decisions, **no target** (no cheap model configured) |
| `routed` | `--router-mode shadow --cheap-model … --strong-model …` | 7 STAY / 5 SWITCH decisions, the 5 SWITCHes carrying the **cheap model as target** |

## Alpha boundary (read this first)

**Active routing is available again and stays opt-in.** `--router-mode` takes
`shadow` (the default), `active` and `off`. `shadow` records what the router
would do without touching the bytes; `active` applies a SWITCH by rewriting the
request's `model` before it is forwarded, so a row's `model_used` can differ from
its `model_requested`; `off` disables routing entirely.

The two demo arms below still run `shadow`, on purpose: the committed
`demo/runs/` evidence is shadow, and `tests/test_demo_runner.py` pins the runner
to shadow. So in the demo neither arm rewrites a request and **no committed row
has `model_used != model_requested`**. What the two arms show is the router's
recorded intent: the `routed` arm configures a cheap model, so its SWITCH
decisions name a target; the `baseline` arm configures none, so its SWITCH
decisions have no target. The saving figure `tamias report` prints is an
**estimate**, labelled as such, not a measurement.

### Rehearsing active task routing offline

Active routing is fully rehearsable with no key and no network. Start the test
suite's mock upstream on a second loopback port, point `serve` at it in `active`
mode with two-way task routing on, and drive it with the same dry-run client:

```sh
# 1. the simulated upstream
.venv/bin/python -m uvicorn --factory tests.mock_upstream:create_mock_upstream \
  --host 127.0.0.1 --port 9001 --log-level warning &

# 2. the proxy, active mode, task routing on
.venv/bin/python -m tamias.cli serve \
  --upstream http://127.0.0.1:9001 --prices prices.openrouter-sim.toml \
  --db /tmp/active.db --router-mode active --task-routing on \
  --cheap-model "$CHEAP_MODEL" --strong-model "$STRONG_MODEL" --inject-usage

# 3. the client
.venv/bin/python demo/dry_run_client.py --proxy http://127.0.0.1:8000 --model "$STRONG_MODEL"
```

`tests/test_e2e.py` is the automated version of this rehearsal. It builds the
serve app exactly as the CLI does, sends a weak user turn (asked for the strong
model) and then a strong user turn (asked for the cheap model), and asserts the
log shows `model_used != model_requested` in **both** directions. Its shadow
counterpart shows the same decisions recorded with
`model_used == model_requested`, i.e. shadow still records only.

Each run writes `demo/runs/<arm>-<n>.db` (the request log) and
`demo/runs/<arm>-<n>.json` (the score). `.gitignore` ignores `*.db` and
`demo/runs/`, so a run you produce yourself stays out of a commit unless you
`git add -f` it deliberately. The runs committed under `demo/runs/` are the
reproducible dry-run evidence; a live run would leave that evidence alone only
if you pass `--force`.

---

## 0. Rehearse first, with no key and no network

Do this before anything else. It starts the real proxy against the test suite's
mock upstream on port 9001, sends 12 realistic requests, and costs nothing.

```sh
bash demo/run_arm.sh routed   1 --dry-run --force
bash demo/run_arm.sh baseline 1 --dry-run --force
```

`--force` is required here only because `routed-1.db`/`baseline-1.db` are
already committed. Without it the runner refuses to overwrite an existing run
and exits with a message naming the file. Pick a fresh `<n>` instead if you want
to keep the committed evidence.

Check what landed:

```sh
.venv/bin/python -m tamias.cli report --db demo/runs/routed-1.db   --prices prices.openrouter-sim.toml
.venv/bin/python -m tamias.cli report --db demo/runs/baseline-1.db --prices prices.openrouter-sim.toml
```

The committed dry-run evidence is deterministic (the dry-run client sends a
fixed 12-request session), so every run reads the same:

```
routed-1.db     12 rows   0 rewritten   7 STAY / 5 SWITCH   5 targets set   12/12 rows priced
baseline-1.db   12 rows   0 rewritten   7 STAY / 5 SWITCH   0 targets set   12/12 rows priced
```

---

## 1. Pick the models

```sh
.venv/bin/python demo/pick_models.py
```

Prints every catalogue model that supports `tools` and actually costs something,
grouped by provider, cheapest first within each group. Pick a **strong** and a
**cheap** model from the same provider if you can, so the switch is a like-for-like
comparison rather than a change of vendor.

Free `:free` models are deliberately **excluded** (both prices must be `> 0`).
They are real models that cost nothing, and against them every saving this demo
can compute is exactly `$0.00`. Note which provider prefix each id carries: the
pair should be picked from the table, not guessed.

## 2. Build the price sheet

```sh
.venv/bin/python demo/pick_models.py --emit-toml "PROVIDER/strong-model" "PROVIDER/cheap-model" \
  > demo/prices.toml
```

This writes real rates in USD per 1,000,000 tokens, from the catalogue, with
today's date. `cached_input` uses the published `input_cache_read` when there is
one and otherwise falls back to the input rate with a `# no cache discount known`
comment beside it. `cache_write = 0.0` is deliberate: an OpenAI-style upstream
carries no cache-write token count, so a nonzero rate would leave every request
UNKNOWN instead of priced.

Point the config at it:

```sh
cp demo/config.env.example demo/config.env
$EDITOR demo/config.env      # STRONG_MODEL=, CHEAP_MODEL=, PRICES=
```

## 3. Put the key in the terminal, not in a file

```sh
read -rsp 'OpenRouter API key: ' OPENROUTER_API_KEY; echo
export OPENROUTER_API_KEY
```

`read -rsp` keeps it off the screen and out of your shell history. tamias has no
`--api-key` flag and stores no credential: the proxy forwards OpenCode's
`Authorization` header byte-for-byte, so the key goes OpenCode → tamias →
OpenRouter and is never read from a tamias-side setting. **Anything that can
reach port 8000 can spend your key**, so leave `--host` on `127.0.0.1`. (If you
must bind wider, `tamias serve` requires `--auth-token`; the demo does not use
that and keeps the loopback default.)

Create the key at <https://openrouter.ai/settings/keys>, put a credit limit on it
if your plan allows one, and delete it when you are done.

## 4. Run 3 baseline and 3 routed arms

One per line; each takes a couple of minutes, and each regenerates the task from
scratch into `/tmp/tamias-demo-task`. Add `--force` if a run number already
exists and you intend to replace it:

```sh
for n in 1 2 3; do bash demo/run_arm.sh baseline $n; done
for n in 1 2 3; do bash demo/run_arm.sh routed   $n; done
```

Each arm:

1. regenerates the buggy task project into `/tmp/tamias-demo-task`;
2. starts the proxy in the background against `UPSTREAM` with prices `PRICES`,
   in `shadow` mode (see the alpha boundary above);
3. prints `key set` or `key missing` — **only** that, never the value;
4. writes an `opencode.json` in the task dir pointing an
   `@ai-sdk/openai-compatible` provider at the proxy (per
   [docs/OPENROUTER.md](../docs/OPENROUTER.md));
5. runs `timeout 900 opencode run --auto "$(cat prompt.txt)"` from the task dir;
6. runs the task's own pytest and records whether it passed;
7. kills the proxy **by the recorded PID** — never by `pkill`, because other
   agents share this machine;
8. writes `demo/runs/<arm>-<n>.json`.

Every external step is bounded by a `timeout`, and the runner never overwrites a
committed run unless `--force` is given.

The score for each arm:

```sh
cat demo/runs/routed-1.json
```

```json
{
  "arm": "routed",
  "n": 1,
  "dry_run": false,
  "tests_passed": true,
  "wall_seconds": 214,
  "models": { "strong": "...", "cheap": "..." },
  "price_sheet": "demo/prices.toml",
  "db": "/…/demo/runs/routed-1.db"
}
```

(The committed files are dry runs, so their `dry_run` is `true` and
`tests_passed` is `false`: the buggy task is not fixed without an agent.)

## 5. Look at the dashboard

Live and replay both work on this branch:

```sh
# live: one arm, priced as it streams in
.venv/bin/python -m tamias.cli dashboard --db demo/runs/routed-1.db --prices prices.openrouter-sim.toml

# replay: this arm against the baseline that shares its task
.venv/bin/python -m tamias.cli dashboard --db demo/runs/routed-1.db --prices prices.openrouter-sim.toml \
  --compare-db demo/runs/baseline-1.db
```

If you would rather stay in the terminal, `tamias report` reads the same
databases read-only:

```sh
.venv/bin/python -m tamias.cli report --db demo/runs/routed-1.db --prices prices.openrouter-sim.toml
```

---

## Fallback: if the network or the free tier fails

If OpenRouter is unreachable, rate-limited, or the account is throttled, **do not
retry in a loop** — wait 30 s, retry once, and if it throttles again stop. A
suspended account is worse than a missing demo. Then:

```sh
# 1. Rehearse instead. No key, no network, real proxy, real router.
bash demo/run_arm.sh routed   1 --dry-run --force
bash demo/run_arm.sh baseline 1 --dry-run --force

# 2. Replay whatever databases you already have. `tamias report` reads a sqlite
#    file offline, so yesterday's runs are still worth something.
.venv/bin/python -m tamias.cli report --db demo/runs/routed-1.db   --prices prices.openrouter-sim.toml
.venv/bin/python -m tamias.cli report --db demo/runs/baseline-1.db --prices prices.openrouter-sim.toml

# 3. Inspect any run's rows without the report.
.venv/bin/python - <<'PY'
import sqlite3
c = sqlite3.connect("demo/runs/routed-1.db")
for row in c.execute(
    "SELECT id, model_requested, model_used, cost_usd, decision_action FROM requests ORDER BY id"
):
    print(row)
PY
```

The dry-run databases are worth keeping for exactly this reason: they replay the
router's decisions with no dependency on anyone's network.

---

## Honest limits

Read this before quoting any number from this demo.

- **One small task, six modules, seven functions.** This is a smoke test for the
  proxy and the router, not a benchmark. Nobody has published a quality result
  from it and neither will I.
- **Three runs per arm is not a sample.** Three numbers have no confidence
  interval. If the routed arm fixed the task 3 times out of 3, that is not
  evidence that routing is 100% as good as not routing.
- **The committed demo does not apply routing.** Every committed run is `shadow`:
  no row was rewritten. Active routing exists (see the alpha boundary above), but
  the demo arms keep it off. Any "saving" is what the router *would* do, printed
  by `tamias report` as an `estimate … not measured`.
- **The prices in the dry runs are invented.** `prices.openrouter-sim.toml`
  carries `simulated = true` and every amount derived from it is stamped
  `SIMULATED PRICES, NOT REAL SAVINGS`. The model *ids* are real; the *rates* are
  made up. A real sheet from `pick_models.py --emit-toml` has real rates and
  drops that stamp.
- **I quote list prices, not a quality benchmark.** `pick_models.py` prints what
  OpenRouter publishes per token. It says nothing about how well a model does
  this task, and a cheap model that needs three attempts to fix `median` is worse
  than a strong one that needs one, whatever the sheet says.
- **The committed evidence is one deterministic dry-run session, run twice.**
  Every committed database reads the same, because the dry-run client is fixed:

  ```
  routed-1.db     12 rows   $0.001559 computed   (12 of 12 rows priced)
  baseline-1.db   12 rows   $0.001559 computed   (12 of 12 rows priced)
  routed-2.db     12 rows   $0.001559 computed   (12 of 12 rows priced)
  baseline-2.db   12 rows   $0.001559 computed   (12 of 12 rows priced)
  routed-3.db     12 rows   $0.001559 computed   (12 of 12 rows priced)
  baseline-3.db   12 rows   $0.001559 computed   (12 of 12 rows priced)
  ```

  A live run replaces this determinism with whatever the agent happened to do, so
  the row counts and totals would then differ per arm. A dollar difference
  between arms mostly measures how much the agent did, not what routing saved.
  Compare `decision_action` and `decision_target_model` instead; those do not
  depend on how many rows each arm wrote. Every figure above is hypothetical: all
  rows are `:free` models, so the real billed cost is `$0`, and `tamias report`
  puts `[SIMULATED PRICES, NOT REAL SAVINGS]` beside each of them — copy the
  label along with the number.
- **`--effort-policy` is wired up on this branch.** `config.env`'s
  `EFFORT_POLICY` setting is passed through by the routed arm and
  `tamias serve --help` lists both `--effort-policy {off,easy-low}` and
  `--effort-style {openrouter,openai}`, so leaving it empty is no longer
  required. It stays opt-in: with it empty the proxy forwards the body
  byte-for-byte. **What is verified:** the requested effort is recorded in the
  log and the flag is accepted. **What is not:** outside `active` mode tamias
  does not rewrite the effort field — `shadow` and `off` leave it untouched — and
  in any case it does not record whether the provider *honoured* a requested
  effort.
- **The dashboard runs on this branch.** Section 5's `tamias dashboard --db …
  --prices …` both work. `tamias report` reads the same files without a browser
  if you would rather stay in the terminal.
- **A run can still fail for reasons that have nothing to do with routing**: a
  free tier 429, a model id retired from the catalogue, or an agent that runs out
  of its 900 s budget. Read the `status` column before drawing any conclusion
  from a row count.
