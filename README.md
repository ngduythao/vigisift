# <img src="docs/images/logo.svg" alt="" width="32" height="32"> VigiSift

**AI sifts the alerts, people decide.** A self-hosted console for CCTV operators who watch many
sites, built on [Frigate](https://github.com/blakeblackshear/frigate).

**[Try the live demo](https://vigisift-demo.vercel.app)**: the real console on 6 recorded alerts, 3 of them caught thefts.
Judge with `1` `2` `3`, move with `J` `K`, play with `Space`.

![The VigiSift console: the alert queue, then the selected alert's clip, AI summary and verdict buttons, with the AI's scene description and observations beside them](docs/images/console.png)

## Where it stands

Measured end to end (fake camera → Frigate → local vision model → VigiSift) on an M4 Pro, 24 GB,
with `qwen3.5:9b` and no paid service:

| | Result |
|---|---|
| Staged theft clips flagged | **16/30 (53%)** |
| Normal clips falsely flagged | **3/30** |
| Clips with an AI summary | 59/60, none timed out |
| Summary delay after an alert closes | ~60 s (median) |
| Throughput per vision-model machine | ~150 alerts/hour (estimate from ~23 s per alert, not load-tested) |

On the same clips `qwen3-vl:8b-instruct` flagged 13/30 and 1/30 with a ~100 s delay: the flag
differences are within noise, the speed is not. The clips are staged and were reused across runs:
the numbers compare configurations, they don't predict a real store. The flag only orders the queue; every alert with a person reaches an
operator. Full record: [docs/03-eval.md](docs/03-eval.md).

## How it works

Each site's Frigate detects, records and summarises alerts with a local vision model; VigiSift
gathers them across sites for operators to judge. Everything runs locally; Claude is optional.

```mermaid
flowchart LR
    cam[Cameras RTSP] --> frigate[Frigate per site]
    frigate -->|summaries| vlm[Ollama qwen3.5]
    frigate -->|"frigate/SITE/reviews, QoS1"| mqtt[Mosquitto]
    frigate -.->|"GET /api/review (catch-up)"| api
    dev[Devices] -->|MQTT QoS1, LWT| mqtt
    mqtt --> api[FastAPI]
    api --> pg[(Postgres)]
    api --> valkey[(Valkey)]
    api -->|tools| llm[Ollama or Claude]
    api -->|WebSocket, SSE| browser
    mcp[MCP client] -->|stdio| api
```

| Area | What it does |
|---|---|
| Console | queue (most suspicious first), clips with detector boxes, verdicts, live updates, AI-vs-operator metrics |
| Camera rules | normal / suspicious / critical activity per camera, pushed to Frigate and re-pushed after drift |
| Rule check | the model picks which of the camera's own indicators a summary matches; that can raise the level |
| Alerts | Frigate's review messages merged into one row per review; a 5-minute catch-up reads back what MQTT missed |
| Eval | labelled clips through a fake camera into real Frigate, scored per layer (`scripts/eval_alerts.py`) |
| Devices | telemetry, commands with ack and timeout, presence |
| Assistant | tool loop on Ollama or Claude (daily token budget for Claude); the same tools read-only over MCP |

## Run

The [live demo](https://vigisift-demo.vercel.app) needs no server ([demo/](demo/README.md)).

Development:

```bash
cp .env.example .env
make install
make up        # postgres, mosquitto, valkey
make seed
make run       # http://127.0.0.1:8000
make check     # ruff, mypy, pytest
```

Everything in containers, with one Frigate site and a fake camera (downloads: Frigate ~1.5 GB,
the model ~7.6 GB):

```bash
scripts/fetch_samples.sh
ollama serve &
ollama pull qwen3.5:9b
make demo      # http://127.0.0.1:8000, Frigate at :8971
```

`make seed` and `make demo` print a random `admin` password once; add operators or reset a password
with `uv run python scripts/create_operator.py <username> "<name>" [--admin]`. Frigate's admin
password is in `docker compose logs frigate`. The fake camera loops with a 60 s gap: expect an alert
with a summary about every 2 minutes. `make` passes your time zone to Frigate; with plain
`docker compose` set `TZ` (e.g. `TZ=Asia/Ho_Chi_Minh`), or the prompt, warier at night, gets UTC. Frigate's config is copied once from
`deploy/frigate/config.template.yml` to `deploy/frigate/config/` (not in git: Frigate rewrites it
when rules are pushed).

### Options

- **Detector on Apple Silicon.** Same detection, ~43% CPU instead of ~99%. Clone
  [apple-silicon-detector](https://github.com/frigate-nvr/apple-silicon-detector) to
  `../apple-silicon-detector` and install it in a venv named `venv` (`uv venv --python 3.11 venv`,
  then `VIRTUAL_ENV=$PWD/venv uv pip install -r requirements.txt`). Export `yolov9-t-320.onnx` with
  the Docker build in Frigate's Apple Silicon docs (step 2), dropping `onnx-simplifier` and
  `--simplify` (they don't build on arm64), into `deploy/frigate/config/model_cache/`. Run
  `make detector`, switch the `detectors` and `model` blocks in `deploy/frigate/config/config.yml`
  as the comments show, and restart Frigate. Its socket has no authentication, so it listens on
  127.0.0.1 only.
- **Boxes over clips.** Set `BOX_MODEL_PATH=/models/yolov9-t-320.onnx` under compose (outside
  Docker, the host path as in `.env.example`) and restart the api. VigiSift runs YOLOv9-t at 10
  frames/s when an alert is first opened (~1.3 s per 17 s of clip) and caches the boxes 7 days; a
  second pass, so they can differ a little from what Frigate saw. Tracking is ByteTrack with
  OC-SORT's re-finding; as in Frigate, an object is drawn only if the median of 10 scores reaches
  0.6 (people) or 0.7 (bags). Clips over `BOX_MAX_CLIP_MB` (100), or arriving while 4 are waiting,
  play without boxes; only a clip's first 10 minutes get them.
- **Another site.** Base its Frigate config on `deploy/frigate/config.template.yml`.
  `uv run python scripts/register_site.py <id> "<name>" --ui-url ... --api-url ...` prints the MQTT
  settings and ACL block. Give VigiSift a Frigate admin account with
  `FRIGATE_CREDENTIALS='{"<id>": {"user": "...", "password": "..."}}'`; it can rewrite the whole
  Frigate config, so keep that link on a private network or VPN.
- **Assistant.** `ASSISTANT_ENABLED=true make run` (local model), or add
  `ASSISTANT_PROVIDER=anthropic` with `ANTHROPIC_API_KEY`. `make mcp` serves the tools over stdio.
- **Devices.** `uv run python scripts/simulate_device.py lamp-1` (password `devpass`).

Data retention, daily: alerts nobody judged, LLM calls, telemetry and finished commands go after
`RETENTION_DAYS` (90); judged alerts after `REVIEWED_RETENTION_DAYS` (365). Frigate deletes alert
clips after 7 days, so older alerts keep their text only.

### Production

Behind a TLS reverse proxy, set:

| Setting | Why |
|---|---|
| `SESSION_COOKIE_SECURE=true` (default outside compose) | `__Host-`, HTTPS-only session cookie |
| `PUBLIC_ORIGIN=https://vigisift.example.com` | writes and the WebSocket must come from the console |
| `FORWARDED_ALLOW_IPS=<proxy>` | real client IPs for sign-in throttling; `*` only if only the proxy reaches the api and it replaces `X-Forwarded-For` (Caddy does; nginx's `$proxy_add_x_forwarded_for` appends) |
| `MQTT_PORT=8883`, `MQTT_TLS=true`, `MQTT_CA_FILE` | sites reach the broker over the internet |
| new `MQTT_PASSWORD` (also in `deploy/mosquitto/passwd`) | the committed one is public; VigiSift refuses it when deployed |
| every other user in `deploy/mosquitto/passwd` (devices `devpass`, `frigate-demo`) | public dev passwords: replace or remove them |
| `POSTGRES_PASSWORD`, `VALKEY_PASSWORD` (letters and digits) | public defaults; Postgres reads it only when its data is created, later change it with `ALTER ROLE` |
| each Frigate: `mqtt.port: 8883`, `mqtt.tls_ca_certs`, `tls.enabled: true` | shown in the template; `FRIGATE_CA_FILE` for a private CA |

Try it locally: `make certs`, `docker compose restart mosquitto`, then

```bash
SESSION_COOKIE_SECURE=true PUBLIC_ORIGIN=https://localhost:8443 FORWARDED_ALLOW_IPS='*' \
  MQTT_PORT=8883 MQTT_TLS=true MQTT_CA_FILE=/certs/ca.crt \
  docker compose --profile tls up -d --build
```

and open https://localhost:8443. For a real centre, use certificates from your own or a public CA in
`deploy/certs/` (or let Caddy fetch one, see `deploy/caddy/Caddyfile`), publish 8883 to the sites
and keep 1883 on localhost. Only the api reaches Postgres and Valkey. API docs are off unless
`API_DOCS=true`. When upgrading, stop the old api first: a changed schema gives up on a lock after
5 s and the start fails.

Upgrading a stack from before the named `postgres-data` volume: copy the old data once, or the
next `up` starts empty. Valkey now has a password: if `.env` sets `REDIS_URL`, include it
(`redis://:vigisift-dev@127.0.0.1:6380/0`).

```bash
old=$(docker inspect -f '{{range .Mounts}}{{.Name}}{{end}}' "$(docker compose ps -q postgres)")
docker compose stop postgres && docker compose create postgres
docker run --rm -v "$old":/from:ro -v "$(basename "$PWD")_postgres-data":/to \
  postgres:16.16-alpine cp -a /from/. /to/
make up
```

## Responsible use

- **AI suggests, a person decides.** A flag is a reason to watch a clip; VigiSift takes no action
  on a person.
- **Visible actions only.** Prompts forbid inferring intent from appearance, clothing, age, gender
  or ethnicity. No face recognition.
- **Use video you may use.** Follow local privacy and workplace law; public or self-recorded
  video; no workplace footage without written consent. No footage is committed here.
- **Know where text goes.** With the Claude provider or a cloud MCP client, alert summaries leave
  the site.

## Design decisions

- **Merge, don't order.** Every merge is commutative and idempotent; a test replays a real review
  in all 120 orders.
- **MQTT is fast, the API is sure.** Catch-up reads each Frigate back through the same merge.
- **Look, then judge.** The model describes; matching against the camera's rules is a separate
  text step limited to the rules' own indicators.
- **Reuse before writing.** Frigate does detection and recording; proven libraries (ByteTrack) do
  the rest ([docs/02-open-source.md](docs/02-open-source.md)).
- **QoS 1 plus idempotency.** Commands are committed before they're published and carry
  `expires_at`, so a late command is dropped (devices need a synced clock, NTP).
- **Valkey for speed, Postgres for truth.** What may be lost lives in Valkey.
- **Model output is untrusted.** Tool arguments are validated; tool results are data.
- **Agents propose, humans decide.** A command waits for the operator who asked; MCP is read-only.
- **Business logic stays out of adapters.** Features use `ports/`; tests swap in fakes and still
  run against real Postgres, Valkey and Mosquitto.

## Not done yet

- **~150 summaries per hour per vision-model machine (estimate).** Beyond that, alerts arrive without a summary
  or AI flag (hard 120 s VLM timeout, Ollama runs one at a time). Busier sites need a faster machine
  or Frigate zones (`review.alerts.required_zones`, example in the template).
- Clips download whole before playing (Frigate's stream can't seek), so long reviews wait and use
  memory; not tried in Safari.
- A slow WebSocket client silently loses events (bounded queue, no backpressure).
- **Recall is moderate and untested on real footage.** The next step is video recorded with
  consent.
- No single sign-on; operators have local accounts.

Plan and history: [docs/00-roadmap.md](docs/00-roadmap.md). Code tour:
[docs/01-source-guide.md](docs/01-source-guide.md).

## Layout

Dependencies point inward; `tests/test_architecture.py` enforces it.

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
tests/           mirrors src/, plus fakes/ for every port
deploy/          Mosquitto ACL, Frigate template, MediaMTX fake cameras, Caddy
evals/           labelled clip manifest (videos are downloaded)
```

## Credits

- [Frigate](https://github.com/blakeblackshear/frigate) (MIT): detection, recording, frame selection.
- [Shoplifting Dataset (2022)](https://doi.org/10.17632/r3yjf35hzr), MNNIT (CC BY 4.0): the eval.
- [store-aisle-detection.mp4](https://github.com/intel-iot-devkit/sample-videos), intel-iot-devkit
  (CC BY 4.0): the demo camera and the screenshot above.
- [Inter](https://rsms.me/inter/) (SIL OFL): the console font.
- [ByteTrack](https://github.com/ifzhang/ByteTrack), [OC-SORT](https://github.com/noahcao/OC_SORT),
  [filterpy](https://github.com/rlabbe/filterpy) (MIT) and [lap](https://github.com/gatagat/lap)
  (BSD-2-Clause): box tracking. Licence texts in [LICENSES/](LICENSES).

## License

[MIT](LICENSE). Third-party pieces keep their own licenses.
