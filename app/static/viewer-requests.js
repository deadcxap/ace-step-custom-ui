"use strict";

function createViewerInbox(loadPage) {
  const stages = {
    pending: "На модерации", preparing: "Готовим черновик…", draft: "Черновик готов",
    queued: "В очереди", generating: "Генерируем трек", ready: "Трек готов",
    retry: "Черновик или задача закрыты", failed: "Ошибка генерации",
    uncertain: "Генерация ожидает проверки", rejected: "Отклонена", closed: "Закрыта",
  };
  const dialog = el("viewer-edit");
  const viewerTab = el("viewer-request-tab");
  const tabs = [...el("request-tabs").querySelectorAll('[role="tab"]')];
  const prev = el("viewer-prev"), next = el("viewer-next");
  let editing;
  let current;
  let itemsSignature;

  function selectTab(tab) {
    for (const button of tabs) {
      const selected = button === tab;
      button.setAttribute("aria-selected", String(selected));
      button.tabIndex = selected ? 0 : -1;
      el(button.getAttribute("aria-controls")).hidden = !selected;
    }
  }
  for (const [index, tab] of tabs.entries()) {
    tab.addEventListener("click", () => selectTab(tab));
    tab.addEventListener("keydown", event => {
      const position = {ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: tabs.length - 1}[event.key];
      if (position === undefined) return;
      event.preventDefault();
      const target = tabs[(position + tabs.length) % tabs.length];
      selectTab(target);
      target.focus();
    });
  }
  prev.addEventListener("click", () => loadPage(current.page - 1));
  next.addEventListener("click", () => loadPage(current.page + 1));

  function edit(item) {
    editing = item;
    el("viewer-original").textContent = item.original_text || "Зритель прислал пустое описание.";
    el("viewer-description").value = item.request;
    message("viewer-edit-error");
    dialog.showModal();
  }
  el("viewer-edit-form").addEventListener("submit", async event => {
    event.preventDefault();
    const button = el("save-viewer");
    if (!editing || button.disabled) return;
    const request = el("viewer-description").value.trim();
    if (!request) { message("viewer-edit-error", "Добавьте описание трека."); return; }
    button.disabled = true;
    try {
      await api("/api/viewer-requests/" + editing.id, "PATCH", {request, revision: editing.revision});
      dialog.close();
      await refresh();
    } catch (error) { report(error, "viewer-edit-error"); }
    finally { button.disabled = false; }
  });

  function card(item) {
    const node = dom("article", "job viewer-item");
    const description = dom("p", "item-title viewer-text", item.request || "Описание отсутствует");
    const source = item.source === "twitch" ? "Twitch" : item.platform;
    const kind = {donation: "Донат", chat: "Чат", reward: "Баллы канала"}[item.event_type];
    const price = item.amount == null ? "" : item.source === "twitch" ? item.amount + " баллов" :
      [item.amount, item.currency].filter(Boolean).join(" ");
    const received = new Date(item.received * 1000).toLocaleString("ru-RU", {dateStyle: "short", timeStyle: "short"});
    node.append(description, dom("p", "meta", [source, kind, item.author, price, received].filter(Boolean).join(" · ")));
    if (item.original_text !== item.request) {
      const original = dom("details");
      original.append(dom("summary", null, "Исходное описание"),
                      dom("p", "viewer-text", item.original_text || "Пустое описание"));
      node.append(original);
    }
    const status = [stages[item.status]];
    if (item.twitch_sync_pending) status.push("Ожидает подтверждения Twitch");
    else if (item.remote_status === "CANCELED") status.push("Баллы возвращены");
    else if (item.remote_status === "FULFILLED") status.push("Награда выполнена");
    if (item.error) status.push(item.error);
    node.append(dom("p", "hint", status.join(" · ")));
    const path = "/api/viewer-requests/" + item.id;
    const decision = {revision: item.revision};
    const buttons = dom("div", "actions");
    if (item.status === "pending") buttons.append(action("Изменить", "", () => edit(item)));
    if (["pending", "retry", "failed", "draft"].includes(item.status)) {
      const title = {pending: "Принять", draft: "Открыть черновик"}[item.status] || "Повторить";
      const stop = item.source === "twitch" && item.remote_status === "UNFULFILLED"
        ? "Twitch получит запрос на возврат баллов." : "Заявка будет закрыта.";
      buttons.append(
        action(title, "primary", () => openViewerDraft(path, decision)),
        action("Отклонить", "", async () => {
          await api(path + "/reject", "POST", decision);
          await refresh();
        }, ["Отклонить заявку?", stop, "Отклонить"])
      );
    }
    if (buttons.childElementCount) node.append(buttons);
    return node;
  }

  return function render(snapshot) {
    if (!snapshot) return;
    if (snapshot.pending !== current?.pending) {
      el("viewer-count").textContent = String(snapshot.pending);
      viewerTab.setAttribute("aria-description", `${snapshot.pending} на модерации`);
    }
    const {page, pages, items} = snapshot;
    if (page !== current?.page || pages !== current?.pages) {
      prev.disabled = page <= 1;
      next.disabled = page >= pages;
      el("viewer-page").textContent = `Страница ${page} из ${pages}`;
      el("viewer-pages").hidden = pages <= 1;
    }
    current = snapshot;
    const signature = JSON.stringify(items);
    if (signature !== itemsSignature) {
      itemsSignature = signature;
      el("viewer-requests").replaceChildren(...items.map(card));
      message("viewer-empty", items.length ? "" : "Заявок зрителей пока нет.");
    }
  };
}
