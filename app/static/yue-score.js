"use strict";

// Keep adjustments tied to the exact score. The server owns the score and validates it on approval.
function createYueScoreEditor(onChange) {
  const section = el("yue-score");
  const tempo = el("score-tempo");
  const meter = el("score-meter");
  const trim = el("score-trim");
  const plurals = new Intl.PluralRules("ru");
  function barCount(count) {
    const forms = {one: "такт", few: "такта", many: "тактов"};
    return count + " " + forms[plurals.select(count)];
  }
  let draftId = null;
  let score = null;

  function remember() {
    if (draftId) cache("studio.score." + draftId, {
      scoreId: score?.id, tempo: tempo.value, meter: meter.value, trim: trim.value,
    });
  }
  section.addEventListener("input", event => {
    event.stopPropagation(); // Score controls have their own cache, independent of the song brief.
    remember();
    onChange();
  });

  function open(draft) {
    draftId = draft?.id;
    score = null;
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
    const meters = ["2/4", "3/4", "4/4", "6/8"];
    if (!meters.includes(score.meter)) meters.unshift(score.meter);
    meter.replaceChildren(...meters.map(value => new Option(value, value)));
    meter.value = same && meters.includes(saved.meter) ? saved.meter : score.meter;
    const hint = el("score-tempo-hint");
    hint.hidden = score.tempo >= 30 && score.tempo <= 300;
    hint.textContent = hint.hidden ? "" : `Можно оставить исходный темп ${score.tempo} BPM или выбрать от 30 до 300 BPM.`;
    const options = [new Option("Оставить целиком", "0")];
    let removed = 0;
    for (const bars of score.bars_per_intro_block) {
      removed += bars;
      if (removed >= score.bars) break;
      options.push(new Option(barCount(removed), String(options.length)));
    }
    trim.replaceChildren(...options);
    if (same && options.some(option => option.value === saved.trim)) trim.value = saved.trim;
    el("score-trim-field").hidden = options.length === 1;
  }
  function render(enabled, issue, preparing) {
    section.hidden = !enabled;
    el("generation-actions").classList.toggle("score-actions", enabled);
    const approve = el("approve-draft");
    const title = enabled ? "2. Генерация трека" : "Подтвердить и в очередь";
    if (approve.textContent !== title) approve.textContent = title;
    el("yue-direct-hint").hidden = preparing || Boolean(score);
    const preview = el("score-preview");
    preview.hidden = !enabled || !score;
    preview.disabled = preview.hidden;
    const prepare = el("prepare-score");
    prepare.hidden = !enabled;
    prepare.disabled = Boolean(score) || Boolean(issue) || preparing;
    el("score-progress").hidden = !preparing;
    if (preview.hidden) return "";
    const bpm = tempo.valueAsNumber;
    tempo.min = bpm === score.tempo && bpm < 30 ? bpm : 30;
    tempo.max = bpm === score.tempo && bpm > 300 ? bpm : 300;
    const intro = score.bars_per_intro_block.reduce((sum, bars) => sum + bars, 0);
    const removed = score.bars_per_intro_block.slice(0, Number(trim.value)).reduce((sum, bars) => sum + bars, 0);
    const bars = score.bars - removed;
    const [numerator, denominator] = meter.value.split("/").map(Number);
    const secondsPerBar = numerator * 4 / denominator * 60 / bpm;
    const valid = tempo.validity.valid && Number.isFinite(secondsPerBar) && secondsPerBar > 0;
    let introSummary = "Вступления нет";
    if (intro) {
      introSummary = "Вступление — " + barCount(intro);
      if (removed) introSummary += ". Останется " + barCount(intro - removed);
      if (valid) introSummary += " (" + songTime((intro - removed) * secondsPerBar) + ")";
    }
    el("score-intro-summary").textContent = introSummary;
    const estimate = "Тактов " + bars + " · Расчётная длительность " + (valid ? songTime(bars * secondsPerBar) : "—");
    if (el("score-estimate").textContent !== estimate) el("score-estimate").textContent = estimate;
    return valid ? "" : "Проверьте темп и число блоков вступления.";
  }
  return {
    open, sync, render,
    selection() {
      if (!score) return null;
      return {id: score.id, tempo: tempo.valueAsNumber, meter: meter.value, trim_intro_blocks: Number(trim.value)};
    },
  };
}
