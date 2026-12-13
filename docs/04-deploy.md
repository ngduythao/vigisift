# Deploy and options

The [README](../README.md) runs the demo and a dev stack. This page covers the rest.

## Frigate config

`make demo` copies `deploy/frigate/config.template.yml` to `deploy/frigate/config/config.yml` once.
The copy is not in git because Frigate rewrites it when rules are pushed, so later template changes
don't reach it: edit it by hand.

`make` passes your time zone to Frigate. With plain `docker compose`, set `TZ` (e.g.
`TZ=Asia/Ho_Chi_Minh`), or the prompt, warier at night, gets UTC.

## Options

### Detector on Apple Silicon

Same detection at ~43% CPU instead of ~99%.

1. Clone [apple-silicon-detector](https://github.com/frigate-nvr/apple-silicon-detector) to
   `../apple-silicon-detector`. In it: `uv venv --python 3.11 venv`, then
   `VIRTUAL_ENV=$PWD/venv uv pip install -r requirements.txt`.
2. Export `yolov9-t-320.onnx` into `deploy/frigate/config/model_cache/` with the Docker build in
   Frigate's Apple Silicon docs (step 2), dropping `onnx-simplifier` and `--simplify` (they don't
   build on arm64).
3. `make detector`, switch the `detectors` and `model` blocks in `deploy/frigate/config/config.yml`
   as its comments show, and restart Frigate.

The detector's socket has no authentication, so it listens on 127.0.0.1 only.

### Boxes over clips

Set `BOX_MODEL_PATH=/models/yolov9-t-320.onnx` under compose (outside Docker, the host path as in
`.env.example`) and recreate the api (`docker compose up -d api`; under `make run`, restart it).
Export the model as in step 2 above; the detector itself isn't needed.

VigiSift runs YOLOv9-t at 10 frames/s when an alert is first opened (~1.3 s per 17 s of clip) and
caches the boxes 7 days. It is a second pass, so boxes can differ a little from what Frigate saw.
Tracking is ByteTrack with OC-SORT's re-finding; as in Frigate, an object is drawn only if the
median of 10 scores reaches 0.6 (people) or 0.7 (bags). Clips over `BOX_MAX_CLIP_MB` (100), or
arriving while 4 are waiting, play without boxes; only a clip's first 10 minutes get them.

### Another site

Base its Frigate config on `deploy/frigate/config.template.yml`.
`uv run python scripts/register_site.py <id> "<name>" --ui-url ... --api-url ...` prints the MQTT
settings and ACL block. Give VigiSift a Frigate admin account with
`FRIGATE_CREDENTIALS='{"<id>": {"user": "...", "password": "..."}}'`. That account can rewrite the
whole Frigate config, so keep the link on a private network or VPN.

### Assistant

`ASSISTANT_ENABLED=true make run` uses the local model; add `ASSISTANT_PROVIDER=anthropic` and
`ANTHROPIC_API_KEY` for Claude. `make mcp` serves the tools over stdio.

### Devices

`uv run python scripts/simulate_device.py lamp-1` (password `devpass`).

## Data retention

Daily, alerts nobody judged, LLM calls, telemetry and finished commands go after `RETENTION_DAYS`
(90); judged alerts after `REVIEWED_RETENTION_DAYS` (365). Frigate deletes alert clips after 7
days, so older alerts keep their text only. Backups keep deleted rows up to 3 months longer.

## Backups

The `backup` service ([postgres-backup-local](https://github.com/prodrigestivill/docker-postgres-backup-local))
dumps the database when it starts and every 6 hours into the `postgres-backups` volume: every dump of the last 24
hours in `last/`, plus the latest of each of 7 days, 4 weeks and 3 months. Run one now with
`docker compose exec backup /backup.sh`.

The volume is on the same disk as the database. Copy dumps to another machine, encrypted (they
hold password hashes and descriptions of people), for example daily from the project folder:

```bash
docker compose cp -L backup:/backups/daily/vigisift-latest.sql.gz ./vigisift-$(date +%F).sql.gz
```

Restore: pick a dump by its date, from `docker compose exec backup ls -l /backups/last
/backups/daily`, or a copy. After data loss, the `latest` links may already point at a dump of the
empty database.

```bash
docker compose cp backup:/backups/last/vigisift-YYYYMMDD-HHMMSS.sql.gz ./vigisift-YYYY-MM-DD.sql.gz
docker compose stop api backup
docker compose exec postgres dropdb -U postgres --force vigisift
docker compose exec postgres createdb -U postgres vigisift
gunzip -c vigisift-YYYY-MM-DD.sql.gz |
  docker compose exec -T postgres psql -q -v ON_ERROR_STOP=1 -U postgres -d vigisift
docker compose start api backup
```

## Monitoring

[Gatus](https://github.com/TwiN/gatus) checks every minute and shows a status page at
http://127.0.0.1:8090 (`deploy/gatus/config.yaml`). It alerts after 3 failed checks in a row
(`backup` after 1), and again once resolved:

| Check | Fails when |
|---|---|
| `api` | MQTT or Valkey is down (`/healthz`) |
| `database` | the database can't be read |
| `sites` | a site's Frigate API went unread for 3 reconcile cycles (15 minutes by default) |
| `summaries` | at a site, most alerts that ended in the last hour have no AI summary (only cameras summarised in the last 30 days count) |
| `ollama` | Ollama on this machine doesn't answer or lacks `RULE_CHECK_MODEL`; delete it from the config without a local Ollama |
| `backup` | a backup failed, or none arrived for 7 to 14 hours |

Telegram: create a bot with `@BotFather`, send it a message, read the chat id from
`https://api.telegram.org/bot<token>/getUpdates`, set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`
in `.env`, then `docker compose up -d gatus`. Gatus can also send email, Slack, ntfy and more.

The last three checks read `/healthz/pipeline`, which needs `Authorization: Bearer
<MONITOR_TOKEN>`: it tells which sites are blind. Gatus runs on the same machine, so it can't
report that machine down; an outside uptime check on the console covers that.

## Production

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
| `MONITOR_TOKEN` (letters and digits, e.g. `openssl rand -hex 32`) | public default; VigiSift refuses it when deployed |
| each Frigate: `mqtt.port: 8883`, `mqtt.tls_ca_certs`, `tls.enabled: true` | shown in the template; `FRIGATE_CA_FILE` for a private CA |

Try it locally: `make certs`, `docker compose restart mosquitto`, then

```bash
SESSION_COOKIE_SECURE=true PUBLIC_ORIGIN=https://localhost:8443 FORWARDED_ALLOW_IPS='*' \
  MQTT_PORT=8883 MQTT_TLS=true MQTT_CA_FILE=/certs/ca.crt \
  docker compose --profile tls up -d --build
```

and open https://localhost:8443. For a real centre, put certificates from your own or a public CA
in `deploy/certs/` (or let Caddy fetch one, see `deploy/caddy/Caddyfile`), publish 8883 to the
sites and keep 1883 on localhost. Only the api reaches Postgres and Valkey, and the backup job
Postgres. API docs are off unless `API_DOCS=true`.

## Upgrading

Back up first (`docker compose exec backup /backup.sh`), stop the old api, then start the new one:
it runs the migrations the database lacks. A migration gives up on a lock after 5 s and the start
fails, saying so.

To go back a version, undo the newer migrations with the NEWER image, then start the older one.
The older version's last migration is the highest `vNNNN` in its
`src/vigisift/infra/db/migrations/versions/`; `0001` for a version from before migrations.

```bash
docker compose stop api
docker compose run --rm --no-deps api alembic downgrade <revision>
```

An older version with migrations refuses a database migrated past it; one from before them
doesn't check.

A new Postgres major version needs the `backup` image's matching tag (`17-alpine-…`): pg_dump
refuses a newer server.

**From `qwen3-vl` to `qwen3.5:9b`.** Frigate's copied config keeps the old model. In
`deploy/frigate/config/config.yml` set `model: qwen3.5:9b` and
`provider_options.options.num_ctx: 7100` (8100 for 16:9 cameras, see the template's comment). In
`.env` set `OLLAMA_MODEL` and `RULE_CHECK_MODEL` to `qwen3.5:9b`. Run `ollama pull qwen3.5:9b`,
`docker compose restart frigate` and `docker compose up -d api` (under `make run`, restart it).
`ollama rm qwen3-vl:8b-instruct` frees ~6 GB.

**From before the named `postgres-data` volume.** Copy the old data once, or the next `up` starts
empty:

```bash
old=$(docker inspect -f '{{range .Mounts}}{{.Name}}{{end}}' "$(docker compose ps -q postgres)")
docker compose stop postgres && docker compose create postgres
docker run --rm -v "$old":/from:ro -v "$(basename "$PWD")_postgres-data":/to \
  postgres:16.16-alpine cp -a /from/. /to/
make up
```

**Valkey now has a password.** If `.env` sets `REDIS_URL`, include it
(`redis://:vigisift-dev@127.0.0.1:6380/0`).
