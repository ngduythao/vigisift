# What to build, what to reuse

Rule: reuse what runs with no monthly fee (self-hosted, no paid tier needed); build only what
nothing free does. Checked 2026-10-22, updated since.

## Decisions

| Area | Reused or built | Why |
|---|---|---|
| Detection, recording, clips, people counts | **Frigate** (MIT) | far better than anything we'd write |
| Alert summaries and threat level | **Frigate** review summaries + Ollama (`qwen3-vl:8b-instruct`) | up to 20 frames, per-camera prompt; VigiSift measures them |
| Detection on a Mac | **apple-silicon-detector** (MIT), optional | same results, ~43% CPU instead of ~99% |
| Live viewing | **Frigate** (go2rtc) | MediaMTX only plays sample video as fake cameras |
| Box tracking over clips | **ByteTrack** + OC-SORT's re-finding (MIT), adapted | Frigate's norfair needs numpy < 2; ByteTrack's Kalman filter is deep_sort's (GPL-3.0), so filterpy's (MIT) steps replace it |
| Cache, locks, pub/sub | **Valkey** (BSD-3) | drop-in for Redis, fully open |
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
- The VLM frame count comes from `provider_options.options.num_ctx` (6100 → 8 frames on 4:3, 6 on
  16:9); Ollama gets `runtime_options.options.num_ctx` (16384). With `qwen3-vl` each image costs
  ~1,050 tokens at any size.
- The VLM call has a hard 120 s timeout. Use the `ollama` provider (it sends `think: false`) and an
  `-instruct` tag: Ollama's `qwen3-vl:4b` is the Thinking build. With 8B and 8 frames a review takes
  ~65 s; one M4 Pro keeps up with ~50 alerts/hour.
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
VLM: [Qwen3-VL](https://github.com/qwenlm/qwen3-vl). Theft detection:
[Paza](https://arxiv.org/abs/2604.14846), [PoseLift](https://github.com/TeCSAR-UNCC/PoseLift).
