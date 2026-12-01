# Roadmap

**Goal:** AI that marks CCTV clips worth watching across many sites; operators decide. Each site
needs its own idea of "suspicious" (staff eating stock at a bakery warehouse, theft at a watch
store). Frigate does the camera work; VigiSift does what a multi-site centre needs
([02-open-source.md](02-open-source.md)).

## Rules

- **AI suggests, the operator decides.** A flag is a reason to watch, never a conclusion about a
  person; no action is taken on anyone.
- **Visible actions only.** No identity, intent or appearance as a signal; no face recognition.
- **Measure false alarms before catches.** Every prompt, model or rule change reruns the eval.
- **No monthly fees on the default path.** Claude and Frigate+ stay optional.
- **No workplace video without written consent.** No video in git.
- **Logic stays out of adapters.** `domain/` and `features/` reach outside only through `ports/`.
- **Model and Frigate output is untrusted.** Validate before storing; every LLM call has a
  timeout, retries and a daily budget.

## Stages

| Stage | Status |
|---|---|
| 0. Valkey instead of Redis | done |
| A. Frigate in the stack: fake camera, per-site MQTT users, summaries, merge, catch-up | done |
| B. Per-camera rules pushed to Frigate, re-pushed on drift | done; zones and `loitering_time` wait for a real camera |
| C. Whole-system eval on labelled clips | done; still to compare `qwen3-vl` with Qwen3.5 |
| D. Operator console: queue, verdicts, metrics, clips, boxes | done; grouping repeat alerts into incidents is open |
| E. Store numbers | not started |
| F. Behaviour signals before the VLM | not started |
| G. Fine-tuning | only if D and F leave one behaviour with many false alarms |

**E. Store numbers.** Customers per day and hour, time until staff greets a customer, customers
who left unhelped. Frigate tracks each person (`frigate/<site>/events`) and can classify staff vs
customer (custom object classification, `sub_label`).
- [ ] E1. Receive `frigate/<site>/events`, store time per zone, catch up like reviews.
- [ ] E2. Count non-staff people entering the door zone, per site, day and hour.
- [ ] E3. Time to greet: first time staff shares the customer's service zone for N seconds.
- [ ] E4. A numbers page per site.
- [ ] E5. Eval against hand counts; done when counts are within 10%.

**F. Signals before the VLM.** Use Frigate's loitering, off-hours zones and counts; add a pose
signal only if the eval asks for it. Done when VLM calls fall with no loss of recall.

**G. Fine-tuning.** A small action model (PoseLift) on the same eval, kept only if it wins on false
alarms and cost.

## Not doing

Rewriting what Frigate does; face recognition; paid services by default; workplace cameras
without consent; Kubernetes; training before prompts are shown not to be enough.

## Log

| Stage | Done | Result |
|---|---|---|
| 0 | Valkey 9.1 replaces `redis:7.4` | no code change |
| A | Frigate, fake camera, Ollama; order-independent merge (24 and 120 orders tested); catch-up; per-site ACL | real Frigate alert end to end |
| A+ | `ollama` provider (sends `think: false`); split `num_ctx` | summaries ~60 s instead of timing out |
| B–D | camera rules, sign-in, review queue, metrics, label export, 40-clip eval | rules pushed to a real Frigate and re-pushed after drift |
| C+ | `qwen3-vl:4b-instruct` | 29/29 summarised, but recall 0: the model scores theft as normal |
| C++ | rule check (indicator picked by JSON enum) | dev: 0/20 → 7/20, no false alarms |
| C+++ | `lightning_threshold: 1.0` on the eval camera | cuts in the eval video had stopped detection |
| C4 | test2 with the fix and the Neural Engine detector | 3/20, 0 false alarms |
| C5–C6 | 6, 8, 10 frames at temperature 0 | 10 frames beat 6 (8/20 vs 2/20) |
| C7 | 10 frames through Frigate on test3 | 3/20, 40/40 summarised |
| C8–C9 | 8B model, 8 frames | **13/30 thefts, 1/30 false alarms**, ~65 s per summary |
| C10 | tighter "looking around" rule | no gain (eval run 14) |
| C11 | tracking bags in Frigate | not adopted (run 15) |
| C12 | "needs a look" choice in the rule check | never picked usefully (run 16) |
| C13 | 6 frames, a before/after question, zones | 6 frames 22% faster but fewer catches; zones cut alerts (run 17) |
| D+ – D+++ | console redesign; clips in the page; alert detail layout | checked at 1600, 1280 and 375 px wide |
| R1–R2 | one alert definition (generated level, `alert_list` view); every write through `alert_writer` | |
| P1 | data retention (90 / 365 days) | |
| P2 | TLS for MQTT, Frigate and the console (Caddy), off by default | |
| Demo | static demo at vigisift-demo.vercel.app from recorded alerts | |
| D4 | boxes over clips: YOLOv9-t at 10 fps, cached 7 days | ~1.3 s per 17 s clip |
| D4 fix | ByteTrack + OC-SORT's re-finding instead of a hand-written tracker | person ids 35 → 20, re-numberings 13 → 0 |
| D4 fix 2 | Frigate's true-positive rule (people 0.6, bags 0.7); ids per label | hair-as-backpack box gone |
| Audit A–F | full-repo audit fixed: MQTT and Valkey failures, re-check locking, sign-in lockout, compose isolation, assistant budget, console focus and verdicts | each PR audited independently |
| 3.14 | CI and dev on Python 3.14, like the image | |
