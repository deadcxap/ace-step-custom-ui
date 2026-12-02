"use strict";

// Keep adjustments tied to the exact score. The server owns the score and validates it on approval.
function createYueScoreEditor(onChange) {
  const section = el("yue-score");
  const mode = el("yue-mode");
  const tempo = el("score-tempo");
  const trim = el("score-trim");
  let draftId = null;
  let score = null;

  function remember() {
    if (draftId) cache("studio.score." + draftId, {
      mode: mode.value, scoreId: score?.id, tempo: tempo.value, trim: trim.value,
    });
  }
  section.addEventListener("input", event => {
    event.stopPropagation(); // Tempo and intro here belong to the score, not the song brief.
    remember();
    onChange();
  });

  function open(draft) {
    draftId = draft?.id;
    score = null;
    const saved = draft && readCache("studio.score." + draftId);
    mode.value = saved?.mode || (draft?.score ? "score" : "direct");
  }
  function sync(draft, brief) {
    // A session-cached edit can be newer than the score attached to the server's draft.
    const matches = draft && draft.brief.style === brief.style.trim() &&
      ["lyrics", "bpm", "instrumental"].every(key => draft.brief[key] === brief[key]);
    const next = matches ? draft.score : null;
    if (next?.id === score?.id) return;
    score = next;
    if (!score) return;
    const saved = readCache("studio.score." + draftId);
    const same = saved?.scoreId === score.id;
    tempo.value = same ? saved.tempo : score.tempo;
    const hint = el("score-tempo-hint");
    hint.hidden = score.tempo >= 30 && score.tempo <= 300;
    hint.textContent = hint.hidden ? "" : `Можно оставить исходный темп ${score.tempo} BPM или выбрать от 30 до 300 BPM.`;
    trim.replaceChildren(...Array.from({length: score.intro_blocks + 1}, (_, count) => new Option(String(count), String(count))));
    trim.value = same && Number(saved.trim) <= score.intro_blocks ? saved.trim : "0";
  }
  function render(enabled, issue, preparing) {
    section.hidden = !enabled;
    const planning = enabled && mode.value === "score";
    el("score-planning").hidden = !planning;
    el("yue-direct-hint").hidden = planning;
    const preview = el("score-preview");
    preview.hidden = !planning || !score;
    preview.disabled = preview.hidden;
    const prepare = el("prepare-score");
    prepare.hidden = Boolean(score) || preparing;
    prepare.disabled = !planning || Boolean(issue) || preparing;
    message("score-progress", preparing ? "YuE2 готовит партитуру…" : "");
    if (!planning) return "";
    if (!score) return preparing ? "" : "Подготовьте партитуру перед отправкой в очередь.";
    const bpm = tempo.valueAsNumber;
    tempo.min = bpm === score.tempo && bpm < 30 ? bpm : 30;
    tempo.max = bpm === score.tempo && bpm > 300 ? bpm : 300;
    const removed = score.bars_per_intro_block.slice(0, Number(trim.value)).reduce((sum, bars) => sum + bars, 0);
    const bars = score.bars - removed;
    const duration = bars * score.beats_per_bar * 60 / bpm;
    const valid = tempo.validity.valid && Number.isFinite(duration) && duration > 0;
    const estimate = "Размер " + score.meter + " · Тактов " + bars +
      " · Расчётная длительность " + (valid ? songTime(duration) : "—");
    if (el("score-estimate").textContent !== estimate) el("score-estimate").textContent = estimate;
    return valid ? "" : "Проверьте темп и число блоков вступления.";
  }
  return {
    open, sync, render,
    selection() {
      if (mode.value !== "score" || !score) return null;
      return {id: score.id, tempo: tempo.valueAsNumber, trim_intro_blocks: Number(trim.value)};
    },
  };
}
