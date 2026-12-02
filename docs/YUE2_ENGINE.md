# Task: selectable music engine (ACE-Step or YuE2)

All server facts below were verified by hand on 2026-12-01 unless marked
"not verified".

## Goal
The app supports two music engines. Exactly one is active at a time. The
active engine is a global setting that only the admin can change; every
generation request goes to the active engine. Users do not choose it.

## Why only one at a time
Both engines run on the same GPU host. With both servers loaded, a YuE2
request that takes 36 s alone took 171 s. The owner therefore starts only
one engine server. The app must never assume both are reachable.

## Admin settings (global)
- Active engine: `ace_step` (default) or `yue2`.
- Show the health of the active engine next to the selector.
- Block switching while jobs are queued or running.
- When `yue2` is selected, show a warning: its weights are licensed
  CC BY-NC 4.0 (non-commercial use only).
- YuE2 parameters with defaults: planning `full`, guidance `1`, steps `8`.

Users see which engine is active (read-only) and whether it is online.

## Architecture
Introduce an engine interface so the queue does not depend on the engine:
`health()`, `generate(brief) -> track`, optional `plan(brief) -> score`.
ACE-Step keeps its submit/poll/download flow behind this interface.
YuE2 is one long HTTP call behind the same interface. Store the engine name
with every job and track.

Configuration in `.env`: `ACE_API_URL`, `ACE_API_KEY`, `YUE_API_URL`.

## YuE2 server
- `audiocpp_server` (audio.cpp 0.9.7, Vulkan), port 11334.
- NO authentication. Reachable from the LAN only. Never proxy it to the
  browser.
- The model is declared in the server config under the id `yue2`; the app
  does not load or unload models.
- Endpoints the app uses: `GET /health`, `GET /v1/models`,
  `POST /v1/tasks/run`.

## YuE2 behaviour
- Synchronous: the response arrives when the song is done (1-3 minutes).
  No job id, no polling, no progress, no cancel. Client timeout 10 minutes.
  While it runs the job status is "running".
- One request at a time, serialised by the existing queue.
- No duration, BPM, meter or language parameters. Language is taken from
  the lyrics.

## Generation request
```json
{"model":"yue2","request":{
  "options":{"style":"<style text>","cot":"full",
             "guidance_scale":1,"num_inference_steps":8},
  "lyrics":"[Verse]\n...\n[Chorus]\n...","seed":1234}}
```
- `style`: comma-separated English descriptors. Tempo words go here
  ("fast tempo", "short intro"); effect on tempo is not verified.
- `cot: "full"`: the model writes a score first; lyrics then sit on the
  rhythm correctly. Do not turn it off.
- Steps 8 and guidance 1 were compared with 16/32 steps and 1.01: slower,
  no audible gain.
- Other sampling options have server defaults; do not send them.
- Optional `options.abc`: a score to follow instead of generating one.
- Optional `options.stop_after: "abc"`: return the score only.
- `seed`: the web UI treats -1 as random (not verified through the API).

## Response
```json
{"audio":"<base64 WAV>","sample_rate":48000,"channels":2,
 "artifacts":{"id":"score","kind":"custom","payload":"<base64 ABC text>"},
 "timing":{"wall_ms":36003.3,"audio_duration_ms":43798.7,"rtf":0.82}}
```
- Audio is 48 kHz stereo 16-bit WAV inside the JSON: about 11 MB of JSON
  per 44 s, roughly 60 MB for a 4-minute song. Decode on the backend,
  convert to FLAC, store and serve it like ACE-Step tracks.
- Save the decoded score with the track.
- With `stop_after: "abc"` there is no `audio`.
- Check whether `artifacts` is an object or a list before relying on it.

## Mapping the song brief
The LLM brief stays the same for both engines (style, BPM, meter, lyrics).
- ACE-Step: unchanged.
- YuE2: send `style` and `lyrics`. Ignore meter. Translate BPM into a tempo
  word appended to the style (slow / mid-tempo / fast). Target duration
  cannot be passed; it follows from the amount of lyrics.

## Score-driven control (optional second stage)
The score is ABC notation:
```
M:2/4          meter
Q:1/4=80       tempo, beats per minute
% intro        section comments: intro, verse, chorus, interlude, outro
V: Vocal       vocal line (rests during the intro)
V: Ins         instrument line
```
Each block is one `V: Vocal` line plus one `V: Ins` line and covers 4 bars.
Duration is exact: bars x beats per bar x 60 / tempo. Verified: a 169-bar
score at tempo 80 gave 253 s; with tempo 100 and 24 intro bars removed the
track was 174 s, as computed.

Flow: plan with `stop_after: "abc"` (about 20 s), edit `Q:` and intro
blocks, render with `options.abc` (78 s for a 174 s track). This gives
exact tempo and duration, which matters for paid duration tiers.

## Timing on this hardware (YuE2 running alone)
- Plan only: about 20 s.
- Render from a given score: 78 s for 174 s of audio.
- One-shot: 36 s for 44 s of audio, 134 s for 253 s.

## Scope
Stage 1: admin setting, engine interface, YuE2 one-shot generation,
FLAC conversion, score stored with the track, clear offline state.
Stage 2: plan first, show tempo and estimated duration, allow tempo change
and intro trimming before rendering.

## Acceptance for stage 1
- Admin switches the engine; a user's next request goes to it.
- A user cannot change the engine.
- Switching is refused while the queue is not empty.
- With the active engine offline the UI says so and nothing is submitted.
- A YuE2 track plays in the browser and its score is saved.
- Automated tests use mocks for both engines.