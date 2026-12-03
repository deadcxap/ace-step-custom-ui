"use strict";

// Keep the overflow layer independent from revision-scoped, clickable lyric findings.
function createRunwareCounter(id) {
  const editor = el("brief-" + id);
  const layer = el(id + "-overflow");
  const counter = el(id + "-limit");
  const align = bindTextOverlay(editor, layer);
  const limit = 3000;
  const defaultMaxLength = editor.maxLength;
  let previous = null;
  let length = 0;
  return function update(enabled) {
    const text = enabled ? editor.value : null;
    if (text === previous) return length;
    if (enabled !== (previous !== null)) {
      // HTML maxlength counts UTF-16 units. Allow a full-length cloud style containing emoji.
      editor.maxLength = enabled && defaultMaxLength < limit * 2 ? defaultMaxLength * 2 : defaultMaxLength;
    }
    previous = text;
    const characters = Array.from(text ?? "");
    length = characters.length;
    layer.hidden = length <= limit;
    layer.replaceChildren();
    counter.hidden = !enabled;
    counter.classList.toggle("limit-exceeded", length > limit);
    if (!enabled) return length;
    counter.textContent = length + " / " + limit;
    if (length > limit) {
      const start = characters.slice(0, limit).join("");
      const excess = document.createElement("span");
      excess.className = "runware-overflow";
      excess.textContent = text.slice(start.length);
      // The trailing spacer also mirrors an empty final line of the textarea.
      layer.append(start, excess, "\u200b");
      align();
      counter.textContent += " · Оранжевым выделены лишние символы";
    }
    return length;
  };
}

function createRunwareEditor() {
  const countStyle = createRunwareCounter("style");
  const countLyrics = createRunwareCounter("lyrics");
  const hint = el("duration-hint");
  const localHint = hint.textContent;
  const durationField = el("brief-duration");
  return function render(enabled, brief) {
    const styleLength = countStyle(enabled);
    const lyricsLength = countLyrics(enabled && !brief.instrumental);
    if (!enabled) {
      hint.textContent = localHint;
      durationField.placeholder = "Авто";
      return "";
    }
    let seconds = brief.duration;
    const lines = brief.lyrics.replace(/\[[^\]\n]*\]/g, "").split("\n").filter(line => line.trim()).length;
    if (seconds == null && !brief.instrumental && brief.bpm > 0) {
      const beats = {"2": 2, "3": 3, "4": 4, "6": 3}[brief.time];
      if (lines) seconds = Math.round((lines * 2 + 8) * beats * 60 / brief.bpm);
    }
    if (seconds != null) seconds = Math.min(300, Math.max(30, seconds));
    durationField.placeholder = brief.instrumental ? "30–300" : "Авто";
    if (brief.duration != null) hint.textContent = "Длительность для Runware — " + seconds + " с (диапазон 30–300 с).";
    else if (seconds != null) hint.textContent = "Расчётная длительность — " + seconds + " с. Можно задать свою.";
    else hint.textContent = brief.instrumental ? "Укажите длительность инструментала от 30 до 300 с." :
      "Длительность будет рассчитана по тексту, темпу и размеру.";
    if (styleLength > 3000 || Array.from(brief.style.trim()).length < 2) return "Для Runware нужно от 2 до 3000 символов в описании стиля.";
    if (!brief.instrumental && (lyricsLength < 10 || lyricsLength > 3000)) return "Для Runware нужно от 10 до 3000 символов в тексте песни.";
    if (!brief.instrumental && !lines) return "Добавьте слова для вокала или выберите инструментал.";
    if (brief.instrumental && brief.duration == null) return "Для отправки инструментала в Runware укажите длительность.";
    return "";
  };
}
