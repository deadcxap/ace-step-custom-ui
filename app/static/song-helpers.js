"use strict";

(() => {
  const catalog = JSON.parse(document.getElementById("song-catalog").textContent);
  const request = document.getElementById("request");
  const useExample = document.getElementById("use-example");
  let remaining = [];
  let example = "";
  let typed = 0;
  let timer;

  function nextExample() {
    if (!remaining.length) {
      remaining = [...catalog.examples];
      for (let i = remaining.length - 1; i > 0; i--) {
        const j = Math.floor(Math.random() * (i + 1));
        [remaining[i], remaining[j]] = [remaining[j], remaining[i]];
      }
      const last = remaining.length - 1;
      if (last > 0 && remaining[last] === example) {
        [remaining[0], remaining[last]] = [remaining[last], remaining[0]];
      }
    }
    example = remaining.pop();
    typed = 0;
  }

  function typeExample() {
    clearTimeout(timer);
    if (document.activeElement === request || request.value) {
      request.placeholder = "";
      useExample.hidden = true;
      return;
    }
    if (typed === example.length) nextExample();
    typed++;
    request.placeholder = example.slice(0, typed);
    useExample.hidden = false;
    timer = setTimeout(typeExample, typed === example.length ? 15000 : 45);
  }

  if (catalog.examples.length) {
    for (const event of ["focus", "blur", "input"]) request.addEventListener(event, typeExample);
    useExample.addEventListener("click", () => {
      if (useExample.hidden || useExample.disabled || request.value) return;
      request.value = example;
      request.dispatchEvent(new Event("input", {bubbles: true}));
      request.form.requestSubmit();
    });
    typeExample();
  }

  const genre = document.getElementById("style-genre");
  const subgenre = document.getElementById("style-subgenre");
  const style = document.getElementById("brief-style");
  const tempo = document.getElementById("brief-bpm");
  const meter = document.getElementById("brief-time");
  const undo = document.getElementById("undo-style");
  let groups;
  let previousStyle;

  function showSubgenreName() {
    document.getElementById("subgenre-name").textContent = subgenre.selectedOptions[0].text;
  }

  function fillSubgenres() {
    const group = groups[genre.selectedIndex];
    document.getElementById("genre-name").textContent = group.name;
    subgenre.replaceChildren(...group.presets.map(preset => new Option(preset.name, preset.prompt)));
    showSubgenreName();
  }

  function setDraft(id, instrumental) {
    undo.hidden = true;
    previousStyle = undefined;
    if (!id) return;
    groups = instrumental ? catalog.styles.instrumental : catalog.styles.vocal;
    genre.replaceChildren(...groups.map(group => new Option(group.name)));
    document.getElementById("style-picker").hidden = !groups.length;
    if (groups.length) fillSubgenres();
  }

  function changeStyle({prompt, bpm, time}) {
    style.value = prompt;
    tempo.value = bpm;
    meter.value = time;
    for (const field of [style, tempo, meter]) {
      field.dispatchEvent(new Event("input", {bubbles: true}));
    }
  }

  // Browsing the two menus doesn't edit the draft. Only applying or undoing a preset does.
  document.getElementById("style-picker").addEventListener("input", event => event.stopPropagation());
  genre.addEventListener("change", fillSubgenres);
  subgenre.addEventListener("change", showSubgenreName);
  document.getElementById("apply-style").addEventListener("click", () => {
    const preset = groups[genre.selectedIndex].presets[subgenre.selectedIndex];
    if (style.value === preset.prompt && tempo.value === String(preset.bpm) && meter.value === preset.time) return;
    previousStyle = {prompt: style.value, bpm: tempo.value, time: meter.value};
    changeStyle(preset);
    undo.hidden = false;
  });
  undo.addEventListener("click", () => {
    changeStyle(previousStyle);
    undo.hidden = true;
    previousStyle = undefined;
  });
  window.songStyles = {setDraft};
})();
