# Task: song-request app for a live stream

## Goal
A streamer takes song requests from chat during a stream. She types or pastes
a request, the app turns it into a song and plays it. Generation runs on a
remote ACE-Step server; the app is only the control panel.

The [selectable engine specification](YUE2_ENGINE.md) extends the ACE-Step flow below with YuE2, FLAC delivery, and optional score planning. The administrator selects one engine for all studios.

The [v1.5.0 plan](v1.5.0/PLAN.md) covers history, song variants, the draft editor and instrumental tracks. OpenRouter selects vocal or instrumental mode from the request. The streamer can change it before approval.

## User flow (v1)
1. The streamer logs in as the administrator configured through the container environment.
2. She enters a request in free text, usually Russian, e.g.
   "тяжёлый металл про кота, который проспал работу, женский хриплый вокал".
3. The backend sends it to an LLM on OpenRouter using the system prompt in
   `docs/song_brief_prompt.md`. The reply is a structured JSON rejection or
   song brief as specified below. For a request without a specific running
   time, leave the duration blank. For vocal songs, write complete lyrics
   of typical length for the requested genre or fit them to an explicit running
   time. For a request without vocals, leave the lyrics empty and describe
   the instrumental arrangement in the style. Express an explicit duration in seconds.
4. The app shows the draft. She can enter or clear the duration in seconds,
   edit the other fields, regenerate the draft, or discard it. Selecting
   instrumental mode hides and preserves the edited words and language in the
   draft. Switching back restores them. Regeneration uses the selected mode.
   ACE-Step receives the approved track when the streamer confirms it.
5. On approval the job goes into a queue and then to ACE-Step.
6. The app shows queue position, then a progress bar with both the percentage
   and the current stage in Russian. When the file is ready, play the configured
   notification sound once. The streamer starts playback manually by default.
   If several songs finish while the panel is open, keep them in completion
   order. Wait for Play between songs in manual mode and preserve a manually
   paused track. With autoplay enabled, a new completion starts the first queued
   song if the previous song is paused. A playing song finishes first. Show the
   newly completed song's name in the queue even when the browser mutes audio.
   The sound and automatic playback can be changed in settings.
7. Keep the audio and history across logins and container restarts until the
   streamer deletes an individual result or explicitly clears their own history.
   Clearing history removes the associated local files and preserves active orders.
   Each history entry expands to show the approved lyrics with their original
   section tags, the style prompt, the parameters used for submission and
   whether a reference was attached. The player shows the selected song's
   lyrics with stanza breaks and backing vocals, omitting bracketed directions.
8. In history show wall time from submission until the MP3 is ready or the job
   fails, and measure the track's playback length from the saved MP3. Show total
   OpenRouter tokens and cost in USD for this draft, including regenerations
   and retries. Use the amounts reported by OpenRouter. A missing amount is
   unknown. Preserve a reported zero for free calls. Older results can use
   their saved briefs, timestamps and MP3 files.

In v1 the streamer can attach an audio reference to a draft. It can be a piece
of music, an instrumental recording, or a voice. Follow the interaction in the
ACE-Step audio editor: drop a file anywhere in the open editor, choose a file,
or select a saved reference. Show start, end, and selection duration to tenths of a
second. Use play/stop icons for preview and a green reference button on the draft
when a clip is attached.
Drag the boundaries to trim and click or tap the waveform to audition from that
point. Show the playhead during playback. Recommend a 10–30 s excerpt and ask
for separate confirmation when the selection exceeds 30 s. A selection can be saved
as a named preset. Approval fixes the exact clip that the queue will submit.
Test audio is in `.refs/audio/`.

## Administration and private studios
The administrator manages service settings, appearance, the shared request examples
and genre catalog, and panel accounts. Each setting can inherit its container or
environment value or use a saved override. Each account owns its drafts, queue,
history, audio references and playback settings. The administrator's history shows
approved jobs from all studios, identifies their owners and allows reading the job
details and downloading the audio and score. Other accounts see only their own
history. Deletion, song variants, notifications and autoplay are owner-scoped.
ACE-Step processes one approved job at a time across studios. Existing studio data
belongs to the original admin.

Twitch channel point requests are deferred. Keep the request source separate
from scheduling. Each studio's live queue shows its own jobs.

## Requirements
- UI language: Russian. Simple controls; it is used during a live
  stream with one hand on other things.
- A click outside a dialog dismisses it. If the editor has unapplied changes,
  show an in-panel confirmation and let the user continue editing without losing
  those changes. A click outside the confirmation cancels the dismissal.
- A single status light opens a nonmodal popover next to the light with the
  availability of the panel, ACE-Step and OpenRouter. The first three consecutive
  failures turn the affected service yellow and the fourth turns it red. The
  light shows the worst service status. Share lightweight upstream checks across
  connected browsers and use ordinary API traffic as evidence of availability.
- Final deployment: one Docker container behind a reverse proxy (HTTPS and
  the domain are handled outside the app). GitHub Actions builds and publishes
  the image. Compose, the deployment docs and an optional Unraid XML template
  use the same tagged GHCR image. Compose reads settings from `.env`. Unraid
  exposes the same settings as editable container variables and masks both
  API keys and the admin password in the form. On Unraid the service uses the
  native `nobody:users` identity (99:100) and preserves the ownership and mode
  of the host data directory. The public deployment guide is for Docker.
- `ACE_API_KEY` and `OPENROUTER_API_KEY` stay on the backend. The browser
  never talks to ACE-Step or OpenRouter directly; audio is proxied.
- Song briefs use `OPENROUTER_MODEL`. Lyric checks use `OPENROUTER_REVIEW_MODEL`
  and `OPENROUTER_REVIEW_REASONING_EFFORT`, defaulting to `particle-ai/particle-1`
  and `low` on new and upgraded installations. The admin can override these
  settings independently. Both tasks use the same OpenRouter API key.
- ACE-Step handles one job at a time: the app owns the queue and submits
  the next job only when the previous one has finished or failed.
- Handle LLM errors, rejected requests, an unreachable ACE-Step server, failed
  jobs and timeouts visibly. The generation deadline is 180 seconds from submission.
  Time waiting in the app queue does not count. On timeout, tell the streamer to
  check ACE-Step. Keep the next job waiting until the previous job has ended
  or the server is confirmed idle. If a later poll returns a finished track,
  including after a panel restart, save it to history and resume the queue.
  Queued jobs can be withdrawn before submission.
- Propose the stack and the file layout before writing code. Prefer the
  simplest option that meets the requirements.

## ACE-Step request (verified)
`POST {ACE_API_URL}/release_task`, JSON, bearer auth:

```json
{
  "prompt": "<STYLE tags, English>",
  "lyrics": "<LYRICS with [Verse]/[Chorus] tags>",
  "bpm": 115,
  "vocal_language": "ru",
  "time_signature": "<TIME from the brief>",
  "thinking": true,
  "use_cot_caption": false,
  "batch_size": 1,
  "audio_format": "flac"
}
```

Every field above matters:
- `thinking: true` — without it vocals are often missing.
- `use_cot_caption: false` — otherwise the server rewrites the style tags
  and drops details such as the vocal type.
- `batch_size: 1` — the default is 2, which doubles the time.
- For vocal songs, send the approved lyrics and their language (`ru` or `en`).
- For an instrumental, send `lyrics: "[Instrumental]"`, `vocal_language: "unknown"`
  and `use_cot_language: false`. The standalone server recognizes this lyrics
  marker. JSON and multipart submissions use the same fields.
- `time_signature` — taken from the `TIME` field of the LLM brief
  (2, 3, 4 or 6). If the field is missing, send "4".
- For an automatic duration, omit `audio_duration` in both JSON and multipart
  requests. With thinking enabled, ACE-Step estimates the running time from
  the approved lyrics and musical parameters. For an explicit length, send
  the approved integer in seconds as `audio_duration`. The supported range
  is 10–600 seconds and the generator's GPU can limit the maximum further.

The response contains `data.task_id`, `data.status` and `data.queue_position`.

`POST {ACE_API_URL}/query_result` with `{"task_id_list": ["<id>"]}`.
Poll every 2–3 seconds. In `data[0]`: `status` is 0 (running), 1 (done),
2 (failed). Parse the JSON **string** in `result` on every poll. While running,
its first list item can contain `stage` and fractional `progress`. Show the
reported percentage alongside the translated stage. The labels observed during
the manual check, in order, are «Подготавливаем музыкальные параметры»,
«Создаём аудиокоды», «Подготавливаем данные для генерации», «Генерируем музыку», «Декодируем аудио» and
«Подготавливаем файл». Polls can skip short stages. Show activity when progress
is absent. Show «Последний ответ генератора N с назад» only after the visible
stage and percentage have stayed the same for more than 30 seconds. Count N
from the last successful generator reply. The outer `progress_text` can
contain a process-wide log message. Completed items have `file`, `prompt`,
`lyrics` and `metas`; show «Готово» when the file is available to the player.

`file` is a relative URL such as `/v1/audio?path=D%3A%5C...mp3`. Download it
with `GET {ACE_API_URL}{file}` and the same bearer header, then serve it to
the browser from the backend.

Reference audio: send the same fields as `multipart/form-data` with the file
in `reference_audio`.

## Audio delivery and manual verification
- Request FLAC from the standalone REST API. Encode it once to a fixed
  320 kbps MP3 with FFmpeg in the panel container and keep the MP3 in history.
  Direct MP3 export from the generator was measured at 128 kbps.
- On 2026-11-30, a live Russian request produced an editable draft in 4.25 s.
  One approved 60 s song used a four-second synthetic WAV selection sent as
  `reference_audio`. The MP3 was ready 38.2 s after approval. Full decoding
  confirmed stereo, 48 kHz, 320 kbps. The panel also served an HTTP 206 byte range.
- The v1.5.0 instrumental check used one live request for 35 seconds of Detroit
  techno without vocals. OpenRouter returned an instrumental brief with empty
  lyrics in 4.71 s. The panel sent `[Instrumental]` to ACE-Step and served a
  35.04 s stereo MP3 (48 kHz, 320 kbps) about 22 s after approval.

### YuE2 integration check (2026-12-02)

A live plan returned a 14-bar score in 4/4 at 96 BPM in 17.8 s. The
panel removed the four-bar intro and rendered the remaining 10 bars at
111 BPM. The estimate was 21.62 s; the saved stereo 48 kHz FLAC played
for 21.72 s. Chromium played the file and sought to 5 s via the panel.
With an explicit `options.abc`, the render response contained `audio`,
`sample_rate`, `channels` and `timing`. It omitted `artifacts`. In this
case the panel saves the ABC submitted with the job. A one-shot render
uses the score artifact returned by the generator.

The score editor can also change the meter to 2/4, 3/4, 4/4 or 6/8.
Both voices keep their bar counts, and the panel fits their notes and rests
to the new bar length. The 10-bar score above was rendered again in 3/4
at the same 111 BPM. The score duration was 16.22 s and the resulting
stereo 48 kHz FLAC was 15.52 s. The history contained the edited ABC
sent to YuE2. The track length shown before rendering is an estimate.
See the [YuE2 notation guide](https://github.com/multimodal-art-projection/YuE/blob/main/skills/yue2-music/references/abc-editing.md).

## Acceptance for v1
- A Russian request produces an editable draft in under 15 seconds.
- An approved draft produces a playable track. The progress bar shows both
  the reported percentage and the current stage in Russian.
- Check both a full song with automatic duration and a request for a specific
  length. Clearing the field before approval restores automatic duration.
- Two requests approved back to back are generated one after another.
- A rejection (`reject: true`) and an unreachable ACE-Step server both show a clear
  message and leave the app usable.
- On a mock server, let an active job exceed 180 seconds. Check that the
  streamer sees the timeout and the second job waits until ACE-Step is idle.
- Trim a reference, preview it, and verify that the approved clip is sent.
- Check persistent history, individual and bulk deletion, the ready sound
  and manual/automatic playback.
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
Schema fields: `reject` and `instrumental` (booleans), `style` (string), `bpm` (integer),
`time` (string, one of "2", "3", "4", "6"), `duration` (integer seconds for
an explicit request, otherwise JSON `null`),
`lyrics` (string).

The system prompt and examples live in `docs/song_brief_prompt.md`. A successful
instrumental reply has empty lyrics and an instrumental style prompt. A vocal
reply contains words to sing. Regeneration respects the streamer's current choice.
Validate the fields and retry one invalid reply. Handle `reject: true` and
provider refusals separately. If the configured model does not support structured outputs,
report that clearly at startup instead of failing on the first request.

Set reasoning effort to low via OpenRouter's `reasoning` parameter and make
it configurable through `OPENROUTER_REASONING_EFFORT` (default `low`).
