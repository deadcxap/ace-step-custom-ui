"use strict";

function createLyricReview(checkLyrics) {
  const field = document.getElementById("lyrics-field");
  const editor = document.getElementById("brief-lyrics");
  const highlights = document.getElementById("lyric-highlights");
  const comment = document.getElementById("lyric-comment");
  const statusText = document.getElementById("lyric-review-status");
  const retry = document.getElementById("review-lyrics");
  const approve = document.getElementById("approve-draft");
  let draftId = null;
  let savedRevision;
  let revision = 0;
  let debounce;
  let waitingForServer = false;
  let anchor = null;

  function alignHighlights() {
    if (highlights.hidden) return;
    highlights.style.width = editor.clientWidth + "px";
    highlights.style.height = editor.clientHeight + "px";
    highlights.scrollTop = editor.scrollTop;
    highlights.scrollLeft = editor.scrollLeft;
  }
  new ResizeObserver(alignHighlights).observe(editor);
  editor.addEventListener("scroll", alignHighlights);
  highlights.addEventListener("focusin", event => {
    event.target.scrollIntoView({block: "nearest", inline: "nearest"});
    editor.scrollTop = highlights.scrollTop;
    editor.scrollLeft = highlights.scrollLeft;
  });
  const closeComment = () => { if (comment.matches(":popover-open")) comment.hidePopover(); };
  comment.addEventListener("beforetoggle", event => {
    if (event.newState === "closed") {
      anchor?.setAttribute("aria-expanded", "false");
      if (comment.contains(document.activeElement)) anchor?.focus({preventScroll: true});
      anchor = null;
    }
  });
  window.addEventListener("scroll", event => {
    if (!comment.contains(event.target)) closeComment();
  }, {capture: true, passive: true});
  window.addEventListener("resize", closeComment);

  function explain(mark, finding, start, event) {
    closeComment();
    const title = document.createElement("strong");
    title.textContent = "Строка " + finding.line + " · «" + finding.quote + "»";
    const reason = document.createElement("p");
    reason.textContent = finding.reason;
    const link = document.createElement("a");
    if (finding.basis === "twitch") {
      link.href = "https://safety.twitch.tv/articles/en_US/Knowledge/Community-Guidelines";
      link.textContent = "Правила сообщества Twitch";
    } else {
      link.href = "https://the8bitdrummer.com/rules";
      link.textContent = "Практика стримеров · The8BitDrummer";
    }
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    const edit = document.createElement("button");
    edit.type = "button";
    edit.className = "text-btn";
    edit.textContent = "Исправить фрагмент";
    edit.addEventListener("click", () => {
      closeComment();
      editor.focus({preventScroll: true});
      editor.setSelectionRange(start, start + finding.quote.length);
    });
    comment.replaceChildren(title, reason, link, edit);
    anchor = mark;
    mark.setAttribute("aria-expanded", "true");
    comment.showPopover();
    const rects = [...mark.getClientRects()];
    const rect = rects.find(r => event.clientY >= r.top && event.clientY <= r.bottom) || rects[0];
    const left = Math.min(rect.left, document.documentElement.clientWidth - comment.offsetWidth - 8);
    const top = rect.bottom + comment.offsetHeight + 12 <= window.innerHeight ? rect.bottom + 4 : rect.top - comment.offsetHeight - 4;
    comment.style.left = Math.max(8, left) + "px";
    comment.style.top = Math.max(8, Math.min(top, window.innerHeight - comment.offsetHeight - 8)) + "px";
    if (event.type === "keydown") comment.focus({preventScroll: true});
  }
  function markFindings(text, findings) {
    const lines = text.split("\n");
    const starts = [0];
    for (const line of lines) starts.push(starts.at(-1) + line.length + 1);
    const ranges = [];
    for (const finding of findings) {
      const line = lines[finding.line - 1];
      if (!Number.isInteger(finding.line) || !line || !finding.quote || !finding.reason ||
          !["twitch", "streamer"].includes(finding.basis) || !Number.isInteger(finding.occurrence) || finding.occurrence < 1) return false;
      let end = 0;
      for (let n = 0; n < finding.occurrence; n++) {
        const offset = line.indexOf(finding.quote, end);
        if (offset < 0) return false;
        end = offset + finding.quote.length;
      }
      const start = starts[finding.line - 1] + end - finding.quote.length;
      ranges.push({start, end: start + finding.quote.length, finding});
    }
    ranges.sort((a, b) => a.start - b.start);
    const fragment = document.createDocumentFragment();
    function addPlain(value) {
      const span = document.createElement("span");
      span.setAttribute("aria-hidden", "true");
      span.textContent = value;
      fragment.append(span);
    }
    let previous = 0;
    for (const {start, end, finding} of ranges) {
      if (start < previous) return false;
      addPlain(text.slice(previous, start));
      const mark = document.createElement("span");
      mark.className = "lyric-fragment";
      mark.setAttribute("role", "button");
      mark.setAttribute("aria-controls", comment.id);
      mark.setAttribute("aria-expanded", "false");
      mark.setAttribute("aria-label", "Замечание к строке " + finding.line + " · " + finding.quote);
      mark.tabIndex = 0;
      mark.textContent = finding.quote;
      mark.addEventListener("click", event => explain(mark, finding, start, event));
      mark.addEventListener("keydown", event => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          explain(mark, finding, start, event);
        }
      });
      fragment.append(mark);
      previous = end;
    }
    // A textarea includes the final empty line in its scroll height.
    addPlain(text.slice(previous) + "\u200b");
    highlights.replaceChildren(fragment);
    highlights.hidden = false;
    alignHighlights();
    return true;
  }
  function show(status, text) {
    closeComment();
    if (status !== "flagged") {
      highlights.hidden = true;
      highlights.replaceChildren();
    }
    field.dataset.review = status;
    statusText.textContent = text;
    retry.disabled = status === "pending" || !editor.value.trim();
    approve.disabled = Boolean(draftId && !editor.disabled && editor.value.trim() && ["changed", "pending"].includes(status));
  }
  function display(result) {
    waitingForServer = result?.status === "pending";
    if (waitingForServer) show("pending", "Проверяем текст перед отправкой в очередь…");
    else if (result?.status === "clean" && result.findings?.length === 0) show("clean", "Рисков в тексте не найдено");
    else if (result?.status === "flagged" && result.findings?.length && markFindings(editor.value, result.findings)) {
      show("flagged", "Есть спорные фрагменты. Выберите выделенный текст.");
    } else {
      show("error", result?.detail || "Не удалось проверить текст. Можно повторить проверку.");
    }
  }
  async function check() {
    clearTimeout(debounce);
    if (!draftId || editor.disabled || !editor.value.trim()) return;
    const current = ++revision;
    const lyrics = editor.value;
    waitingForServer = false;
    show("pending", "Проверяем текст перед отправкой в очередь…");
    try {
      const result = await checkLyrics(draftId, lyrics, savedRevision);
      if (current === revision && lyrics === editor.value) display(result);
    } catch (error) {
      if (current === revision && lyrics === editor.value) show("error", error.message);
    }
  }
  function changed() {
    revision++;
    waitingForServer = false;
    clearTimeout(debounce);
    if (!draftId || editor.disabled || !editor.value.trim()) {
      show("empty", editor.disabled ? "" : "Введите текст для проверки.");
      return;
    }
    show("changed", "Текст изменился. Проверим после паузы в наборе.");
    debounce = setTimeout(check, 900);
  }
  editor.addEventListener("input", changed);
  retry.addEventListener("click", check);

  return {
    open(draft) {
      clearTimeout(debounce);
      revision++;
      draftId = draft?.id || null;
      savedRevision = draft?.revision;
      if (draft && !editor.disabled && editor.value.trim() && draft.brief.lyrics === editor.value && draft.review) {
        display(draft.review);
      } else {
        changed();
      }
    },
    saved(draft) {
      if (draft.id === draftId) savedRevision = draft.revision;
    },
    observe(draft) {
      if (!draft || draft.id !== draftId || editor.disabled) return;
      if (draft.brief.lyrics === editor.value) savedRevision = draft.revision;
      if (!waitingForServer) return;
      if (draft.brief.lyrics !== editor.value || !draft.review) {
        waitingForServer = false;
        show("changed", "Сохранённый черновик изменился. Проверьте открытый текст ещё раз.");
      } else if (draft.review.status !== "pending" || field.dataset.review === "error") {
        display(draft.review);
      }
    },
    disconnected() {
      if (waitingForServer) show("error", "Нет связи с панелью. Можно повторить проверку.");
    },
  };
}
