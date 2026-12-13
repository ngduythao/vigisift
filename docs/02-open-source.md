# What to build, what to reuse

Rule: reuse what runs with no monthly fee (self-hosted, no paid tier needed); build only what
nothing free does. Checked 2026-10-22, updated since.

## Decisions

| Area | Reused or built | Why |
|---|---|---|
| Detection, recording, clips, people counts | **Frigate** (MIT) | far better than anything we'd write |
| Alert summaries and threat level | **Frigate** review summaries + Ollama (`qwen3.5:9b`) | 12 frames, per-camera prompt; VigiSift measures them |
| Detection on a Mac | **apple-silicon-detector** (MIT), optional | same results, ~43% CPU instead of ~99% |
| Live viewing | **Frigate** (go2rtc) | MediaMTX only plays sample video as fake cameras |
| Box tracking over clips | **ByteTrack** + OC-SORT's re-finding (MIT), adapted | Frigate's norfair needs numpy < 2; ByteTrack's Kalman filter is deep_sort's (GPL-3.0), so filterpy's (MIT) steps replace it |
| Cache, locks, pub/sub | **Valkey** (BSD-3) | drop-in for Redis, fully open |
| Schema migrations | **Alembic** (MIT) | SQLAlchemy's own: versioned, transactional, reversible |
| Database backups | **postgres-backup-local** (MIT) | pg_dump on a schedule with daily, weekly and monthly rotation and a health port |
| Health checks, alerts | **Gatus** (Apache-2.0) | checks and alerts as config in git; heartbeats for jobs that push, like the backup |
| Token budget, cost ledger | built (~120 lines) | LiteLLM and similar would add a service to run |
| Assistant | built, plus MCP | multi-site and devices; Frigate 0.18's chat covers cameras only |
| Eval | built | must measure video → Frigate → verdict; promptfoo-style tools measure one prompt |
| Operator verdicts, multi-site alerts | built | Frigate has only "reviewed", per site; feedback is in paid Frigate+ |
| Labelling | none yet | Label Studio or CVAT once the eval set grows |
| Theft-specific models | none | Paza (code not released) and PoseLift: ideas for stage F/G only |
| Devices | built, frozen | Home Assistant does more; not a focus |

## Costs and licences

- Frigate is MIT; Frigate+ (paid) is not used.
- YOLOv9 weights are GPL-3.0 (copyleft); D-FINE is Apache 2.0.
- The Claude API bills per token; the default local model costs only electricity.
- Eval data: Shoplifting Dataset (2022), MNNIT, CC BY 4.0. UCF-Crime and DCSASS have their own terms.

## What only running Frigate 0.18 shows

Recorded next to the settings in `deploy/frigate/config.template.yml`:

- `detect.enabled` defaults to `false`: cameras record but never alert.
- Without `version: 0.18-0`, Frigate "migrates" the config from 0.13 and breaks the `genai` block.
- The VLM frame count is `(provider_options.options.num_ctx − 4100) / (pixels / 1250)`, at most one
  per second of review (7100 → 12 frames on 4:3, 9 on 16:9); Ollama gets
  `runtime_options.options.num_ctx` (16384). Qwen3.5 spends ~300 tokens on a 480-high 4:3 frame.
- The VLM call has a hard 120 s timeout. Use the `ollama` provider (it sends `think: false`) and a model
  that obeys it: Ollama's `qwen3-vl:4b` is a Thinking build that doesn't. With Qwen3.5 and 12
  frames a summary takes ~20 s.
- The `genai` message widens review times by 10% of the duration (≤ 5 s each end), and Frigate
  stores the widened times.
- Rules change live: `PUT /api/config/set` with `update_topic: config/cameras/<cam>/review`
  (admin role). Frigate rewrites `config.yml`, so only the template is in git.
- A review closes 40 s (`cutoff_time`) after the person leaves: the eval puts 75 s between clips.

## Sources

Frigate: [repo](https://github.com/blakeblackshear/frigate),
[review summaries](https://docs.frigate.video/configuration/genai/genai_review/),
[MQTT](https://docs.frigate.video/integrations/mqtt/),
[detectors](https://docs.frigate.video/configuration/object_detectors).
Valkey vs Redis: [Phoronix](https://www.phoronix.com/news/Redis-8.0-Goes-AGPLv3).
VLM: [Qwen3.5](https://github.com/QwenLM/Qwen3.5), [on Ollama](https://ollama.com/library/qwen3.5). Theft detection:
[Paza](https://arxiv.org/abs/2604.14846), [PoseLift](https://github.com/TeCSAR-UNCC/PoseLift).
