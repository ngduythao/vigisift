# Live demo

[vigisift-demo.vercel.app](https://vigisift-demo.vercel.app) is the real console page with no
server behind it. `demo.js` loads before the page's own script and answers its API calls in the
browser from recorded data:

- The queue, history and metrics come from 6 recorded alerts. Verdicts change them for the
  current tab only, and a reload starts over.
- Clips are the MP4 files Frigate recorded for those alerts.
- The live connection reports itself as live but sends nothing. Device commands and the assistant
  say they are off in the demo.
- Recorded times move so the newest alert started a few minutes ago.

## What was recorded

The `make demo` stack with `qwen3.5:9b`, rules from `evals/shoplifting/rules.json` on the eval
camera, and two fake cameras:

| Camera | Video | Alerts kept |
|---|---|---|
| `eval_cam` | staged clips from the Shoplifting Dataset (MNNIT, CC BY 4.0), eval run 19 | 3 thefts it flagged, 1 normal clip |
| `shop_aisle` | `store-aisle-detection.mp4` (intel-iot-devkit, CC BY 4.0) | 2, normal |

The AI text is exactly what the model wrote. The thefts were picked from those it flagged, after
checking each description against the video, so the demo shows the console, not the catch rate:
[the eval](../docs/03-eval.md) has that (16/30 thefts flagged). Other alerts were removed with
`demo_site.py drop`.

## Rebuild and publish

```bash
# with a stack running and some summarised alerts
VIGISIFT_USER=... VIGISIFT_PASSWORD=... uv run python scripts/demo_site.py capture
uv run python scripts/demo_site.py drop <review_id>...   # optional
uv run python scripts/demo_site.py boxes deploy/frigate/config/model_cache/yolov9-t-320.onnx
uv run python scripts/demo_site.py build
npx vercel deploy --prod samples/demo/site
```

Recordings and the built site stay under `samples/demo/`, so clips never enter git.

The Vercel project is deliberately not connected to the GitHub repo: a git deploy would publish
the repo root instead of the built site and replace the demo. `vercel link` connects it by
itself, so run `npx vercel git disconnect` after linking a new project.
