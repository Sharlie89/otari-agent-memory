# Memory providers demo

A scripted walk-through of memory providers: how an operator connects another company's memory service to Otari,
and what Otari keeps in its own hands (secrets, guardrails, review, tombstones) whichever provider stores the
memory. It runs a second gateway of its own, so the [agent memory demo](../README.md) is left alone.

| What | Where |
| --- | --- |
| Gateway and dashboard | http://127.0.0.1:8030 (master key in `.env`) |
| Reference memory provider | http://127.0.0.1:8040 (log: `provider.log`) |
| EverOS, optional | http://127.0.0.1:8050 (log: `everos.log`) |
| Database | `otari_providers_demo` in the `otari-memory-pg` container, on 127.0.0.1:5433 |

## Requirements

- Docker (Postgres and the guardrails service, both from the agent memory demo)
- [Ollama](https://ollama.com) with `nomic-embed-text`, `qwen2.5:3b` and `qwen2.5:7b` (`up.sh` pulls them)
- [uv](https://docs.astral.sh/uv/) (`up.sh` runs the repository's pinned 0.13.8 through `uvx`)
- Optional: [EverOS](https://github.com/EverMind-AI/EverOS), for step 11. Clone it next to this repository and
  install it once:

  ```bash
  git clone https://github.com/EverMind-AI/EverOS.git ../everos-local/src
  (cd ../everos-local/src && uv sync --python 3.13)
  ```

  Set `EVEROS_DIR` to use another checkout.

## Run it

```bash
cd demo/agent-memory/providers
./up.sh                    # secrets, database, guardrails, provider, gateway, then seeds Alice and Bob
./everos-up.sh             # optional: EverOS on :8050
./walk.sh                  # one step per keypress; DEMO_AUTO=1 ./walk.sh runs straight through
```

Step 13 reads `GET /api/v1/organizations/me/usage/memory-providers`, the route that reports metered provider calls. On a
gateway without that route it says so and the walk ends there. It sets a rate on the reference provider (and on
EverOS when step 11 ran) and a made-up price on the local model, then runs a second, shorter A/B, because step 12's
experiment is over and a rate prices only the calls made after it. In the dashboard, see **Sessions**, **Memory
providers**, and the workspace's **Memory** tab.

`OTARI_DIR` runs the gateway and the reference provider from another checkout of the repository (default: the one
this demo is in), for example a branch with a feature the demo shows:

```bash
OTARI_DIR=../otari-other-worktree ./reset.sh   # reset.sh runs up.sh, which reads it
```

Run `./reset.sh` before walking again (it drops the database and the keys and seeds a fresh one). `./down.sh` and
`./everos-down.sh` stop what the scripts started; the database and the containers stay.

`.env` and `keys.env` hold the gateway's secrets and Alice's and Bob's keys. They are gitignored; never commit
or paste them. Watch the provider's side in another terminal with `tail -f provider.log`.

## What each step shows

| Step | What it shows |
| --- | --- |
| 0 | A workspace starts on the built-in memory. |
| 1 | The operator connects the reference provider; the connection test stores its capabilities. An external provider cannot take the name `otari`. |
| 2 | Making a provider the deployment default asks for confirmation (`409` until `moves` says what happens to workspaces that already have memory). |
| 3 | The organization lets workspaces choose; the workspace picks the provider. Switching starts with an empty memory. |
| 4 | An agent writes and searches, and the provider serves both. |
| 5 | A secret is rejected before it leaves Otari. |
| 6 | The prompt-injection guardrail holds an injection before the provider sees it. |
| 7 | The provider cannot review, so Otari holds the proposal until an admin approves it. |
| 8 | Forgetting leaves a tombstone in Otari, so the same fact is not saved again. |
| 9 | Automatic recall is served by the provider. |
| 10 | The emergency shutoff: requests keep working without memory. |
| 11 | EverOS, a real third-party service: capabilities, asynchronous extraction, recall, and forgetting without an author. Skipped when EverOS is not running. |
| 12 | An A/B experiment between the built-in memory and the provider. |
| 13 | What the calls to a provider cost: usage by operation, outcome and latency, a rate set on the provider, and the A/B report with that cost in each session. Needs a gateway that meters provider calls; skipped on one that does not. |
