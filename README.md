# <img src="docs/images/logo.svg" alt="" width="32" height="32"> VigiSift

**AI sifts the alerts, people decide.** A self-hosted console for CCTV operators who watch many
sites, built on [Frigate](https://github.com/blakeblackshear/frigate).

**[Try the live demo](https://vigisift-demo.vercel.app)**: the real console on 6 recorded alerts,
3 of them caught thefts. Judge with `1` `2` `3`, move with `J` `K`, play with `Space`.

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
| Throughput per vision-model machine | ~150 alerts/hour (estimate from ~22 s per alert, not load-tested) |

On the same clips `qwen3-vl:8b-instruct` flagged 13/30 and 1/30 with a ~100 s delay: the flag
differences are within noise, the speed is not. The clips are staged and were reused across runs:
the numbers compare configurations, they don't predict a real store. The flag only orders the
queue; every alert with a person reaches an operator. Full record: [docs/03-eval.md](docs/03-eval.md).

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
| Console | queue (most suspicious first), clips with detector boxes (optional), verdicts, live updates, AI-vs-operator metrics |
| Camera rules | normal / suspicious / critical activity per camera, pushed to Frigate and re-pushed after drift |
| Rule check | the model picks which of the camera's own indicators a summary matches; that can raise the level |
| Alerts | Frigate's review messages merged into one row per review; a 5-minute catch-up reads back what MQTT missed |
| Eval | labelled clips through a fake camera into real Frigate, scored per layer (`scripts/eval_alerts.py`) |
| Devices | telemetry, commands with ack and timeout, presence |
| Assistant | tool loop on Ollama or Claude (daily token budget for Claude); the same tools read-only over MCP |
| Operations | Postgres backups every 6 hours; Gatus checks the api, database, sites, AI summaries, Ollama and backups, with Telegram alerts |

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

Everything in containers, with one Frigate site, a fake camera, backups and monitoring (downloads:
Frigate ~1.5 GB, the model ~7.6 GB, backup and Gatus ~150 MB):

```bash
scripts/fetch_samples.sh
ollama serve &
ollama pull qwen3.5:9b
make demo      # http://127.0.0.1:8000, Frigate at :8971, status at :8090
```

`make seed` and `make demo` print a random `admin` password once; add operators or reset a password
with `uv run python scripts/create_operator.py <username> "<name>" [--admin]`. Frigate's admin
password is in `docker compose logs frigate`. The fake camera loops with a 60 s gap: expect an alert
with a summary about every 2 minutes.

Frigate config, options (detector on Apple Silicon, boxes over clips, more sites, assistant,
devices), data retention, backups, monitoring, production and upgrades:
[docs/04-deploy.md](docs/04-deploy.md).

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

Where each lives in the code: [docs/01-source-guide.md](docs/01-source-guide.md).

## Not done yet

- **Throughput.** Beyond the rate in the table above, alerts arrive without a summary or AI flag
  (hard 120 s VLM timeout, Ollama runs one at a time). Busier sites need a faster machine or
  Frigate zones (`review.alerts.required_zones`, example in `deploy/frigate/config.template.yml`).
- Clips download whole before playing (Frigate's stream can't seek), so long reviews wait and use
  memory; not tried in Safari.
- A slow WebSocket client silently loses events (bounded queue, no backpressure).
- **Recall is moderate and untested on real footage.** The next step is video recorded with
  consent.
- No single sign-on; operators have local accounts.

Plan and history: [docs/00-roadmap.md](docs/00-roadmap.md). Code tour and layout:
[docs/01-source-guide.md](docs/01-source-guide.md).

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
