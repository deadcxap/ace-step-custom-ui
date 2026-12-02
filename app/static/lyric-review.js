"use strict";

function applyLyricEdits(text, edits) {
  for (const edit of edits) {
    if (!edit || !Number.isInteger(edit.start) || !Number.isInteger(edit.end) || typeof edit.text !== "string" ||
        edit.start < 0 || edit.end < edit.start || edit.end > text.length) return null;
    text = text.slice(0, edit.start) + edit.text + text.slice(edit.end);
  }
  return text;
}

function lyricTextEdit(previous, next, selection, caret) {
  const removed = previous.length - next.length;
  let start = 0;
  let end = previous.length;
  let newEnd = next.length;
  function useSelection(from, to) {
    const after = to - removed;
    if (from < 0 || to > previous.length || after < from ||
        previous.slice(0, from) !== next.slice(0, from) || previous.slice(to) !== next.slice(after)) return false;
    start = from;
    end = to;
    newEnd = after;
    return true;
  }
  let located = false;
  if (selection) {
    let {from, to, type} = selection;
    if (from === to && removed > 0) {
      if (type?.endsWith("Backward")) from -= removed;
      if (type?.endsWith("Forward")) to += removed;
    }
    // The selection distinguishes deleting the first or the second of two identical words.
    located = useSelection(from, to);
  }
  if (!located && Number.isInteger(caret)) {
    // Undo and some input methods only expose the caret after the edit.
    useSelection(caret + Math.min(0, removed), caret + removed);
  }
  // Paste, undo, autocorrect and whole-field replacements may report a wider selection.
  while (start < end && start < newEnd && previous[start] === next[start]) start++;
  while (end > start && newEnd > start && previous[end - 1] === next[newEnd - 1]) {
    end--;
    newEnd--;
  }
  // The DOM counts UTF-16 units. Keep complete code points in the text sent to the server.
  const splitsPair = (text, at) => at > 0 && at < text.length &&
    /[\uD800-\uDBFF]/.test(text[at - 1]) && /[\uDC00-\uDFFF]/.test(text[at]);
  if (splitsPair(previous, start) || splitsPair(next, start)) start--;
  if (splitsPair(previous, end) || splitsPair(next, newEnd)) {
    end++;
    newEnd++;
  }
  return {start, end, text: next.slice(start, newEnd)};
}

function bindTextOverlay(editor, layer) {
  function align() {
    if (layer.hidden) return;
    layer.style.width = editor.clientWidth + "px";
    layer.style.height = editor.clientHeight + "px";
    layer.scrollTop = editor.scrollTop;
    layer.scrollLeft = editor.scrollLeft;
  }
  new ResizeObserver(align).observe(editor);
  editor.addEventListener("scroll", align);
  return align;
}

function createLyricReview(checkLyrics, waitForDraftWrites, onEdit) {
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
  let waitingForServer = false;
  let anchor = null;
  let snapshot = "";
  let ranges = [];
  let selection = null;

  const alignHighlights = bindTextOverlay(editor, highlights);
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
  function resolveFindings(text, review) {
    if (!Array.isArray(review?.findings)) return [];
    const lines = text.split("\n");
    const starts = [0];
    for (const line of lines) starts.push(starts.at(-1) + line.length + 1);
    const resolved = [];
    for (const finding of review.findings) {
      const line = lines[finding.line - 1];
      if (!Number.isInteger(finding.line) || !line || !finding.quote || !finding.reason ||
          !["twitch", "streamer"].includes(finding.basis)) return [];
      const lineStart = starts[finding.line - 1];
      let start;
      if (Number.isInteger(finding.start)) {
        start = finding.start;
        if (start < lineStart || start + finding.quote.length > lineStart + line.length ||
            !text.startsWith(finding.quote, start)) return [];
      } else {
        if (!Number.isInteger(finding.occurrence) || finding.occurrence < 1) return [];
        let end = 0;
        for (let n = 0; n < finding.occurrence; n++) {
          const offset = line.indexOf(finding.quote, end);
          if (offset < 0) return [];
          end = offset + finding.quote.length;
        }
        start = lineStart + end - finding.quote.length;
      }
      resolved.push({start, end: start + finding.quote.length, finding});
    }
    resolved.sort((a, b) => a.start - b.start);
    return resolved.some((range, i) => i > 0 && resolved[i - 1].end > range.start) ? [] : resolved;
  }
  function moveFindings(edit) {
    const shift = edit.text.length - (edit.end - edit.start);
    ranges = ranges.filter(range => range.end <= edit.start || range.start >= edit.end);
    for (const range of ranges) {
      if (range.start >= edit.end) {
        range.start += shift;
        range.end += shift;
      }
    }
  }
  function drawFindings(text) {
    const fragment = document.createDocumentFragment();
    function addPlain(value) {
      const span = document.createElement("span");
      span.setAttribute("aria-hidden", "true");
      span.textContent = value;
      fragment.append(span);
    }
    let previous = 0;
    let line = 1;
    for (const range of ranges) {
      const {start, end} = range;
      const gap = text.slice(previous, start);
      line += gap.split("\n").length - 1;
      const finding = {...range.finding, line};
      addPlain(gap);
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
  }
  function show(status, text) {
    closeComment();
    if (ranges.length && (status === "flagged" || status === "changed")) {
      drawFindings(editor.value);
    } else {
      highlights.hidden = true;
      highlights.replaceChildren();
    }
    field.dataset.review = status;
    statusText.textContent = text;
    retry.textContent = status === "changed" ? "Проверить ещё раз?" : "Проверить ещё раз";
    retry.disabled = status === "pending" || !editor.value.trim();
    approve.disabled = status === "pending";
  }
  function display(result) {
    waitingForServer = result?.status === "pending";
    ranges = resolveFindings(editor.value, result);
    if (waitingForServer) show("pending", "Проверяем текст перед отправкой в очередь…");
    else if (result?.status === "clean" && result.findings?.length === 0) show("clean", "Рисков в тексте не найдено");
    else if (result?.status === "changed") show("changed", "Внесены изменения.");
    else if (result?.status === "flagged" && ranges.length) {
      show("flagged", "Есть спорные фрагменты. Выберите выделенный текст.");
    } else {
      show("error", result?.detail || "Не удалось проверить текст. Можно повторить проверку.");
    }
  }
  async function check() {
    if (!draftId || editor.disabled || !editor.value.trim()) return;
    const current = ++revision;
    const lyrics = editor.value;
    waitingForServer = false;
    show("pending", "Проверяем текст перед отправкой в очередь…");
    try {
      // Earlier autosaves must finish before this review uses their revision.
      await waitForDraftWrites();
      if (current !== revision || lyrics !== editor.value) return;
      const result = await checkLyrics(draftId, lyrics, savedRevision);
      if (current === revision && lyrics === editor.value) display(result);
    } catch (error) {
      if (current === revision && lyrics === editor.value) display({status: "error", detail: error.message});
    }
  }
  function changed() {
    revision++;
    waitingForServer = false;
    if (!draftId || editor.disabled || !editor.value.trim()) {
      show("empty", editor.disabled ? "" : "Введите текст для проверки.");
      return;
    }
    show("changed", "Внесены изменения.");
  }
  editor.addEventListener("beforeinput", event => {
    selection = {from: editor.selectionStart, to: editor.selectionEnd, type: event.inputType};
  });
  editor.addEventListener("input", () => {
    const next = editor.value;
    if (snapshot !== next) {
      const edit = lyricTextEdit(snapshot, next, selection, editor.selectionEnd);
      moveFindings(edit);
      snapshot = next;
      if (draftId) onEdit(edit);
      changed();
    }
    selection = null;
  });
  retry.addEventListener("click", check);

  return {
    open(draft, reviewEdits = []) {
      revision++;
      draftId = draft?.id || null;
      savedRevision = draft?.revision;
      snapshot = editor.value;
      selection = null;
      ranges = [];
      waitingForServer = false;
      if (draft && !editor.disabled && snapshot.trim() && draft.review && !reviewEdits.length && draft.brief.lyrics === snapshot) {
        display(draft.review);
      } else {
        if (draft && !editor.disabled && draft.review?.findings?.length &&
            applyLyricEdits(draft.brief.lyrics, reviewEdits) === snapshot) {
          ranges = resolveFindings(draft.brief.lyrics, draft.review);
          reviewEdits.forEach(moveFindings);
        }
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
        changed();
      } else if (draft.review.status !== "pending" || field.dataset.review === "error") {
        display(draft.review);
      }
    },
    disconnected() {
      if (waitingForServer) show("error", "Нет связи с панелью. Можно повторить проверку.");
    },
  };
}
