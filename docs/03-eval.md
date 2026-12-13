# Whole-system eval: camera → Frigate → VLM → VigiSift

Measures what operators receive: which alerts arrive, which the AI flags, and whether that's
right. A fault can be in any layer (no detection, a VLM timeout, a wrong score), so results are
split by layer.

## Data

"Shoplifting Dataset (2022)", MNNIT, [doi:10.17632/r3yjf35hzr](https://doi.org/10.17632/r3yjf35hzr),
CC BY 4.0: actors in a staged store, one camera over a counter. Sets of 40 clips (20 theft, 20
normal) with no overlap, listed with sha256 in `evals/shoplifting/` (videos not committed):
**dev** (seed 7, for fixing), **test** (8), **test2** (9), **test3** (10), **test4** (11, 10 + 10).
Every set has now been used, so later numbers compare configurations only. Rules for the eval
camera: `evals/shoplifting/rules.json`. Staged clips: real stores will score lower. Mendeley no
longer serves the files; the same clips (sha256 checked) are on Hugging Face as
`menezes-luis/tcc-shoplifting`.

## How to run

```bash
# Only eval_cam may raise alerts (run 14): set samples/shop-aisle.mp4 aside.
uv run python scripts/eval_alerts.py prepare --zip samples/eval/Dataset.zip --split test4 --seed 11
VIGISIFT_USER=admin VIGISIFT_PASSWORD=... uv run python scripts/eval_alerts.py rules
docker compose restart mediamtx
uv run python scripts/eval_alerts.py mark
# wait for the video to end plus a few minutes
VIGISIFT_USER=admin VIGISIFT_PASSWORD=... uv run python scripts/eval_alerts.py score
```

`prepare` joins the clips (640x480, 15 fps) with 75 s of quiet between them, longer than
Frigate keeps a review open (40 s). The video plays through the fake camera `eval_cam` into real
Frigate; `score` reads alerts through the VigiSift API, like an operator, warns when an alert spills
into the next clip, and writes per-clip results to `evals/results/` (not in git).

`scripts/eval_grading.py` measures only the look-and-score step offline: it sends Ollama what
Frigate sends (prompt, 12 frames, schema) and runs the rule check. Its frames cover the whole clip,
so it is the ceiling with perfect detection. `--replay` reruns only the rule check on saved
descriptions, in minutes.

## Scoring

- An alert belongs to the clip playing when it started (±10 s).
- A clip is flagged when one of its alerts has effective level ≥ 1 (the higher of Frigate's level
  and the rule check's).
- No alert and no summary both count as not flagged; the layer table says which.
- False alarms per hour of normal video decide whether operators keep the system on.
- Summary delay runs from the review closing to the first summary arriving.

## Results

| Run | Change | Set | Thefts flagged | False alarms | Notes |
|---|---|---|---|---|---|
| 1 | `qwen3-vl:4b` (Thinking build) | test | 3/20 | 0/20 | 17/29 alerts had no summary |
| 2 | `qwen3-vl:4b-instruct` | test | 0/20 | 0/20 | 29/29 summarised, all scored 0 |
| 3 | rule check from text (offline) | dev | 7/20 | 0/20 | Frigate's own score: 0/20 |
| 4 | settled config, through Frigate | test | 0/20 | 0/20 | 14/40 clips had no alert |
| 5 | `lightning_threshold: 1.0` on the eval camera | dev (12) | — | — | clips without alert 3 → 0, coverage 32% → 87% |
| 6 | run 5's fix, through Frigate | test2 | 3/20 | 0/20 | 38/40 clips had alerts |
| 7 | 6 vs 10 frames, person crops (offline, temp 0.5) | dev | 4–7/20 | 0/20 | randomness larger than the differences |
| 8 | temperature 0 (offline) | dev | 6 fr 2/20, 10 fr 8/20 | 0/20 (6 fr), 1/20 (10 fr) | 10 frames better |
| 9 | 10 frames, temp 0, through Frigate | test3 | 3/20 | 0/20 | 40/40 summarised |
| 10 | `qwen3-vl:8b-instruct` (offline) | test3 | 7/20 (9/20 with an 8B rule check) | 0/20 | by eye, frames show 10/20 thefts clearly |
| 11 | 8B, 10 frames, through Frigate | test4 | 4/10 | 1/10 | too slow: 7 timeouts |
| 12 | 8B, 8 frames (offline) | test3 | 7/20 | 0/20 | same catch, 25% faster |
| 13 | **8B, 8 frames, through Frigate** | test3 + test4 | **13/30** | **1/30** | 59/60 summarised, 0 timeouts, ~100 s delay |
| 14 | stream fix; tighter "looking around" rule | test3 + test4 | 13/30; 8/30 | 1/30 | rule wording no longer helps |
| 15 | tracking bags | test3 + test4 | 16/30 | 2/30 | within noise; not adopted |
| 16 | "needs a look" choice (replay) | dev, test3 | unchanged | unchanged | never picked |
| 17 | 6 frames; before/after question; zones | test3; dev, test3; store sample | 5/20; unchanged | 1/20 | none adopted |
| 18 | `qwen3.5:9b`, 8 and 12 frames (offline) | test + test2 + test3 | 8B 21/60; Qwen3.5 34/60 (8 fr), 37/60 (12 fr) | 2/60; 5/60; 3/60 | ~62 s vs ~18 s and ~21 s per review |
| 19 | **`qwen3.5:9b`, 12 frames, through Frigate** | test3 + test4 | **16/30** | **3/30** | 59/60 summarised, 0 timeouts, ~60 s delay |

Current setup (run 19): `qwen3.5:9b`, 12 frames, temperature 0, rules v2, rule check. On an M4
Pro (24 GB) a summary takes ~20 s and the rule check ~2 s, so one machine should summarise ~150
alerts an hour (arithmetic, not load-tested).

## What each run taught

**1–2.** Ollama's `qwen3-vl:4b` tag is the Thinking build: `think: false` doesn't stop it, so
reviews timed out. The instruct build summarised everything but scored every theft 0, though it
described goods going into a bag. A perfect false-alarm number can mean the system never alerts.

**3.** Rewording the prompt didn't change how the 4B model scores. Splitting the jobs did: the VLM
describes, and VigiSift asks which of the camera's indicators the description matches, the answer
limited by a JSON enum (`features/rules/check.py`). Rule wording mattered there (v1 4/20, v2 7/20).

**4–5.** Through real Frigate many clips had no alert, and reviews covered half a clip. The cause
was the eval video, not the detector: each cut changes the whole frame, Frigate takes it as
lightning and skips detection while it recalibrates, and a still person becomes background. Only
the eval camera sets `lightning_threshold: 1.0`. YOLOv9-t on the Neural Engine sees people as well
as the CPU detector at ~43% instead of ~99% CPU (peaks 224%). Check when Frigate first saw a person before
blaming a model.

**6–9.** With detection fixed, the bottleneck became the description: the model saw the backpack
but not goods going in. At temperature 0.5 reruns differed by 3 clips, so comparisons need
temperature 0; then 10 frames beat 6. On unseen clips the 4B model caught only 3/20.

**10–13.** Frames show about half the thefts clearly to a person, so the model was the limit. The
8B model scores theft itself and catches 35–50% of unseen thefts; at 10 frames it can't keep up
with an alert every 86 s, at 8 frames it can, with no loss. Run 13 met the goal: ≥ 8/20 unseen
thefts, ≤ 1/20 false alarms, no timeouts.

**14.** A second camera (~74 alerts/hour in total) left half the alerts without a summary:
capacity belongs to the machine, not the camera. Fixing the fake camera's B-frames changed no
total; a tighter rule lost thefts. With temperature 0 one changed sentence still changes most
answers, so swings of ~5 clips in 30 are normal here.

**15.** Tracking bags (thresholds lowered to 0.4/0.5, since the CPU detector scores bags ≤ 0.65)
flagged 3 more thefts, within noise. Every theft Frigate flagged had a bag in the alert: the
actors bring bags to "steal", so the model learns "bag = theft", which would flag real customers.
Off.

**16.** The missed thefts aren't hedged descriptions; they read as normal shopping. A text-only
check can't recover what the description leaves out.

**17.** Six frames were 22% faster but lost 2 thefts and added a false alarm. Asked whether a
product left the table between the first and last frame, the model never said yes. A required
zone changed nothing on the sample video, where someone always stands in it.

**18.** Each model also ran its own rule check. At 8 frames Qwen3.5 9B caught 18 thefts the 8B
missed and missed 5 it caught (sign test p ≈ 0.01). Its 5 false alarms against 2 are within
noise. It is ~3× faster: under a third of the image tokens (~300 vs ~1,050 per frame). 12 frames, picked on dev (14/20, 0/20),
held up on the test sets. Molmo 3 8B flagged nothing (0/20 on test3). Rerun on the same Ollama
(0.40.21), the 8B scored 6/20 on test3 (7/20 in run 12).

**19.** On run 13's clips Qwen3.5 caught 6 thefts the 8B missed and missed 3 it caught; it raised 3
false alarms against 1, all at level 1 from Frigate's own score (someone picking up a product and
walking off or looking around with it, or putting an item from a backpack on the table). Neither difference is significant
(p ≈ 0.5); the offline gain in run 18 was larger. Speed is the clear gain: summaries arrive ~60 s
after a review closes instead of ~100 s.

**Next:** real footage recorded with consent; on staged clips prompts and rules have stopped
being useful levers.
