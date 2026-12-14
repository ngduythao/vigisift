# How to read this source

A tour of the code and the reasons behind it: about an afternoon. Two halves: **camera alerts**
gathered from each site's Frigate, and a small **device** backend over MQTT. Dependencies point
inward (`domain` ← `ports` ← `features`; `infra` implements `ports`), enforced by
`tests/test_architecture.py`.

## Layout

```text
src/vigisift/
├─ domain/       pure rules: devices, alerts, operators, camera rules, eval scoring, pricing
├─ ports/        Protocols the features need: mqtt, cache, llm, frigate, vision
├─ features/     one slice per capability: alerts, auth, review, rules, devices,
│                telemetry (and the event hub), assistant, costs, retention
├─ infra/        adapters: Postgres, paho, Valkey, Frigate API, Ollama, Claude, YOLO + ByteTrack
├─ runtime.py    the ports handed to routes and handlers
├─ bootstrap.py  composition root for the API and the MCP server
├─ app.py        FastAPI factory and lifespan
└─ mcp_server.py MCP adapter over the same toolbox
tests/           mirrors src/; fakes/ for MQTT, Frigate, models; real Postgres, Valkey, Mosquitto
deploy/          Mosquitto ACL, Frigate template, MediaMTX fake cameras, Caddy
evals/           labelled clip manifest (videos are downloaded)
```

## Reading order

| # | File | What it shows |
|---|---|---|
| 1 | `domain/device.py` | the state machine: valid transitions in one table |
| 2 | `infra/db/migrations/versions/` | which constraint protects what; `alert_list`, the view every screen reads |
| 3 | `ports/` | what features need from outside, as Protocols |
| 4 | `features/telemetry/ingest.py`, `hub.py` | MQTT → validate → store → push; one queue per WebSocket |
| 5 | `features/devices/commands.py` | commands: idempotency, state machine, ack, expiry |
| 6 | `features/alerts/payload.py` | Frigate's and the VLM's output treated as untrusted |
| 7 | `features/alerts/repository.py`, `service.py` | order-independent merge; every write goes through `alert_writer` |
| 8 | `features/alerts/reconcile.py`, `infra/frigate/client.py` | catch-up through the Frigate API |
| 9 | `deploy/mosquitto/acl` | one MQTT identity per site |
| 10 | `features/auth/service.py`, `guard.py` | sign-in throttling, revocable sessions |
| 11 | `features/review/repository.py` | verdicts, AI-vs-operator metrics, label export |
| 12 | `domain/rules.py`, `features/rules/` | per-camera rules, pushing to Frigate, drift, the rule check |
| 13 | `domain/evaluation.py`, `scripts/eval_alerts.py` | measuring the whole system on labelled video |
| 14 | `infra/vision/`, `features/alerts/boxes.py` | boxes over clips: YOLOv9-t, ByteTrack, Frigate's true-positive rule |
| 15 | `bootstrap.py`, `app.py`, `background.py`, `infra/mqtt/client.py` | wiring, periodic jobs, MQTT's thread |

## Lessons in the code

**Two layers, each covering the other.** Duplicate commands are stopped by a lookup on
`idempotency_key` and by its `UNIQUE` constraint. Removing either one keeps the tests green;
removing both turns them red. A good test pins a guarantee, not a line.

**Validate what other systems send.** `payload.py` checks names, levels and lengths, ignores
unknown fields, and logs only the names of bad fields, never the text. Frigate widens review times
before sending a summary, so those times are flagged approximate.

**Model output is untrusted.** The assistant's tool arguments are validated, and tool results go
back to the model as data, not instructions. Who is asking comes from the session, never from the
model: a proposed device command waits for that operator's click. MCP is read-only.

**Merge, don't order.** Reports arrive out of order or twice, so every merge is commutative and
idempotent: severity only rises, labels union, exact times beat approximate ones (the end has its
own flag), a summary travels whole. Tests run all 24 orders of the four message kinds and all
120 of a real review's five messages. A new review arriving three times at once is inserted with
`ON CONFLICT DO NOTHING`, since `FOR UPDATE` can't lock a row that doesn't exist yet.

**One definition of an alert.** The effective level (the higher of Frigate's and the rule check's)
is a generated column, and the `alert_list` view is what every screen reads.

**Migrate only what's missing.** The api runs the migrations the database lacks at start, in one
transaction under an advisory lock, giving up on a lock after 5 s. With none missing nothing runs:
a no-op `ALTER TABLE` still takes an exclusive lock.

**Look, then judge.** Frigate's vision model describes scenes well but scores them cautiously. A
separate text step asks which of the camera's own indicators the description matches, and may
answer only from that list.

**No lock while the model thinks.** The rule check claims an alert with a lease, asks the model
with no transaction open, and saves only if the summary is unchanged. A failing alert backs off
(1 to 15 minutes, 8 tries).

**MQTT is fast, the API is sure.** Every 5 minutes reconcile reads each Frigate back from the last
mark minus 15 minutes, through the same merge. One lock per site across instances; one broken site
doesn't block the others.

**Stay up when a dependency misbehaves.** A bad MQTT message is dropped (paho used to die on it);
each topic has its own bounded queue; commands are committed before they're published and carry
`expires_at`, so a device drops a late one (its clock must be synced); the Valkey listener
reconnects and tells consoles to `resync`. `GET /healthz` answers 503 while MQTT or Valkey is down.

**Valkey for speed, Postgres for truth.** Only what may be lost lives in Valkey: sessions, sign-in
counters, heartbeats, pending confirmations, the token budget, cached boxes, per-cycle locks and
live events. Losing it signs operators out; alerts, verdicts and rules stay in Postgres.

**One identity per site.** A site's Frigate may write only under `frigate/<site>/#`; VigiSift only
reads. A real-broker test checks it.

**Sign-in.** The attempt counter is incremented atomically before the password is checked, per
(IP, name) pair first, so one client can't lock an operator out. Argon2 runs in a thread. Sessions
carry a password epoch: resetting a password ends every session.

**Desired state, not "send once".** Rules are saved, then pushed; rule sync re-reads the running
Frigate config every 5 minutes and pushes again on drift, like a Kubernetes controller.

**Tier the cost.** A VLM call per frame would cost millions a month at scale. Frigate tiers it:
motion, then detection, then one VLM summary per alert, run locally.

## Changing the schema

```bash
uv run alembic revision --rev-id 0002 -m "add x"
```

Write `upgrade` and `downgrade` in SQL with `op.execute`, in the new file under
`infra/db/migrations/versions/`. Missing migrations run in one transaction, so no
`CREATE INDEX CONCURRENTLY`, and a long data update holds its locks until the end. `make test`
runs each migration up, down and up again, comparing the schema. Never edit one that has run
somewhere; add another. Before leaving a branch whose migration ran on your dev database,
`uv run alembic downgrade -1`.

## Try it

```bash
make up && make seed && make run     # seed prints the admin password; http://127.0.0.1:8000
uv run python scripts/simulate_device.py lamp-1
read -rsp 'Password: ' pw && printf '{"username":"<you>","password":"%s"}' "$pw" |
  curl -c jar -H 'Content-Type: application/json' -d @- http://127.0.0.1:8000/auth/login
curl -b jar -X POST http://127.0.0.1:8000/devices/lamp-1/commands \
  -H 'Idempotency-Key: try-1' -H 'Content-Type: application/json' -d '{"action":"ON"}'
```

Send it again with the same key: `duplicate: true`, and the device gets it once.
