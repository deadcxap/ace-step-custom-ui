# Task: song-request app for a live stream

## Goal
A streamer takes song requests from chat during a stream. She types or pastes
a request, the app turns it into a song and plays it. Generation runs on a
remote ACE-Step server; the app is only the control panel.

## User flow (v1)
1. The streamer logs in.
2. She enters a request in free text, usually Russian, e.g.
   "тяжёлый металл про кота, который проспал работу, женский хриплый вокал".
3. The backend sends it to an LLM on OpenRouter using the system prompt in
   `docs/song_brief_prompt.md`. The reply is either the word `REJECT` or a
   brief: `STYLE`, `BPM`, `DURATION`, `LYRICS`, `TIME`.
4. The app shows the draft. She can edit any field, regenerate the draft, or
   discard it. Nothing is generated without her explicit approval: the lyrics
   will be sung on air.
5. On approval the job goes into a queue and then to ACE-Step.
6. The app shows queue position and status, then an audio player and a
   download link. Finished tracks stay in a history list for the session.

Optional in v1: a "voice/ыенду" selector that attaches a preset reference audio
file (stored server-side) to the request. Test files are in `.refs/audio/`.

## Not in v1, but plan for it
Twitch integration: a channel points reward creates a request, and the queue
is visible to viewers. Keep "where a request comes from" and "the queue"
as separate modules so a Twitch source can be added without rewrites.

## Requirements
- UI language: Russian. Simple controls; it is used during a live
  stream with one hand on other things.
- Final deployment: one Docker container behind a reverse proxy (HTTPS and
  the domain are handled outside the app).
- `ACE_API_KEY` and `OPENROUTER_API_KEY` stay on the backend. The browser
  never talks to ACE-Step or OpenRouter directly; audio is proxied.
- The OpenRouter model is set by `OPENROUTER_MODEL` in `.env`.
- ACE-Step handles one job at a time: the app owns the queue and submits
  the next job only when the previous one has finished or failed.
- Handle failures visibly: LLM error, `REJECT`, ACE-Step unreachable,
  job failed, job timeout (treat more than 10 minutes as failed).
- Propose the stack and the file layout before writing code. Prefer the
  simplest option that meets the requirements.

## ACE-Step request (verified)
`POST {ACE_API_URL}/release_task`, JSON, bearer auth:

```json
{
  "prompt": "<STYLE tags, English>",
  "lyrics": "<LYRICS with [Verse]/[Chorus] tags>",
  "bpm": 115,
  "audio_duration": 60,
  "vocal_language": "ru",
  "time_signature": "<TIME from the brief>",
  "thinking": true,
  "use_cot_caption": false,
  "batch_size": 1,
  "audio_format": "mp3"
}
```

Every field above matters:
- `thinking: true` — without it vocals are often missing.
- `use_cot_caption: false` — otherwise the server rewrites the style tags
  and drops details such as the vocal type.
- `batch_size: 1` — the default is 2, which doubles the time.
- `vocal_language` — set from the lyrics language (`ru` or `en`).
- `time_signature` — taken from the `TIME` field of the LLM brief
  (2, 3, 4 or 6). If the field is missing, send "4".
- `audio_duration` — keep within 60–90 seconds for tests.

The response contains `data.task_id`.

`POST {ACE_API_URL}/query_result` with `{"task_id_list": ["<id>"]}`.
Poll every 2–3 seconds. In `data[0]`: `status` is 0 (running), 1 (done),
2 (failed); `progress_text` may hold progress. `result` is a JSON **string**
that must be parsed again; it is a list whose items have `file`, `prompt`,
`lyrics`, `metas`.

`file` is a relative URL such as `/v1/audio?path=D%3A%5C...mp3`. Download it
with `GET {ACE_API_URL}{file}` and the same bearer header, then serve it to
the browser from the backend.

Reference audio: send the same fields as `multipart/form-data` with the file
in `reference_audio`.

## Open points to resolve
- MP3 is saved at 128 kbps by default. Find the bitrate parameter in
  `docs/ace-openapi.json` or the reference code (the original UI offers
  320 kbps).
- Verify the reference-audio upload with one manual request.
- `docs/song_brief_prompt.md` is a starting point; adjust the parsing of the
  LLM reply to be tolerant of minor format deviations.

## Acceptance for v1
- A Russian request produces an editable draft in under 15 seconds.
- An approved draft produces a playable track; the UI shows progress.
- Two requests approved back to back are generated one after another.
- A `REJECT` reply and an unreachable ACE-Step server both show a clear
  message and leave the app usable.
- Automated tests use mocks and never call the live APIs.

## Reference material in `.refs`
- `docs/ace-openapi.json` — live API schema (authoritative).
- `.refs/ACE-Step-1.5/.claude/skills/acestep/` — the authors' own API client
  skill: `api-reference.md` and example scripts. Read them, do not run them.
- `.refs/ACE-Step-1.5/.claude/skills/acestep-songwriting/SKILL.md` — the
  authors' guidance on writing captions and lyrics. Use it when refining
  `docs/song_brief_prompt.md`.

## LLM reply format
Use OpenRouter structured outputs: `response_format` of type `json_schema`
with `strict: true`, plus `provider.require_parameters: true`.
Schema fields: `reject` (boolean), `style` (string), `bpm` (integer),
`time` (string, one of "2", "3", "4", "6"), `duration` (integer),
`lyrics` (string).

Adapt the "output structure" part and the example in
`docs/song_brief_prompt.md` to this JSON shape; keep every rule as is.
Always validate the reply (ranges, non-empty lyrics) and retry once if it
is invalid. If the configured model does not support structured outputs,
report that clearly at startup instead of failing on the first request.

Set reasoning effort to low via OpenRouter's `reasoning` parameter and make
it configurable (`OPENROUTER_REASONING_EFFORT` in `.env`, default `low`).