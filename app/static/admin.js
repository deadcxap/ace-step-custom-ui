"use strict";

(() => {
  const el = id => document.getElementById(id);
  const scalarInputs = [...document.querySelectorAll("[data-input]")];
  const sourceNames = {
    external: "Внешнее значение", override: "Задано в панели", default: "По умолчанию", unset: "Не задано",
  };
  const changes = new Map();
  let settings;
  let engineState;
  let styles;
  let selectedUser;
  let accountBusy = false;
  let loadingLogo = false;
  let saving = false;
  let leaving = false;

  function notice(id, text = "") {
    const node = el(id);
    node.textContent = text;
    node.hidden = !text;
  }

  async function api(path, method = "GET", data) {
    const options = {method, credentials: "same-origin", cache: "no-store"};
    if (data !== undefined) {
      options.headers = {"Content-Type": "application/json"};
      options.body = JSON.stringify(data);
    }
    const response = await fetch(path, options);
    if (response.status === 401) {
      leaving = true;
      window.location.replace("/login");
      throw new Error("Сеанс завершён.");
    }
    const result = await response.json().catch(() => null);
    if (!response.ok) {
      throw new Error(typeof result?.detail === "string" ? result.detail : "Не удалось выполнить действие. Проверьте поля и попробуйте снова.");
    }
    return result;
  }

  const runwareBalance = createBalanceReadout("runware", api);
  const openrouterBalance = createBalanceReadout("openrouter", api);
  el("runware-balance").append(runwareBalance.element);
  el("openrouter-balance").append(openrouterBalance.element);

  const confirmDialog = el("admin-confirm");
  let resolveConfirmation;
  function confirmAction(title, text, label) {
    if (resolveConfirmation) return Promise.resolve(false);
    el("admin-confirm-title").textContent = title;
    el("admin-confirm-text").textContent = text;
    el("confirm-yes").textContent = label;
    confirmDialog.showModal();
    return new Promise(resolve => { resolveConfirmation = resolve; });
  }
  function finishConfirmation(accepted) {
    confirmDialog.close();
    resolveConfirmation?.(accepted);
    resolveConfirmation = undefined;
  }
  el("confirm-yes").addEventListener("click", () => finishConfirmation(true));
  el("confirm-no").addEventListener("click", () => finishConfirmation(false));
  confirmDialog.addEventListener("cancel", event => { event.preventDefault(); finishConfirmation(false); });
  function onBackdrop(dialog, close) {
    let pressedOutside = false;
    function outside(event) {
      const {top, left, bottom, right} = dialog.getBoundingClientRect();
      return event.target === dialog && (event.clientX < left || event.clientX > right || event.clientY < top || event.clientY > bottom);
    }
    dialog.addEventListener("pointerdown", event => { pressedOutside = outside(event); });
    dialog.addEventListener("click", event => {
      if (pressedOutside && outside(event)) close();
      pressedOutside = false;
    });
  }
  onBackdrop(confirmDialog, () => finishConfirmation(false));

  const tabs = [...document.querySelectorAll('[role="tab"]')];
  function selectTab(tab) {
    for (const button of tabs) {
      const selected = tab === button;
      button.setAttribute("aria-selected", String(selected));
      button.tabIndex = selected ? 0 : -1;
      el(button.getAttribute("aria-controls")).hidden = !selected;
    }
    history.replaceState(history.state, "", "#" + tab.id.slice(4));
    if (settings && tab.id === "tab-connections") refreshEngine();
  }
  for (const [index, tab] of tabs.entries()) {
    tab.addEventListener("click", () => selectTab(tab));
    tab.addEventListener("keydown", event => {
      const next = {ArrowDown: index + 1, ArrowRight: index + 1, ArrowUp: index - 1, ArrowLeft: index - 1,
                    Home: 0, End: tabs.length - 1}[event.key];
      if (next === undefined) return;
      event.preventDefault();
      const target = tabs[(next + tabs.length) % tabs.length];
      selectTab(target);
      target.focus();
    });
  }
  const initialTab = tabs.find(tab => tab.id === "tab-" + location.hash.slice(1));
  if (initialTab) selectTab(initialTab);

  function updateSaveBar() {
    el("save-settings").disabled = saving || loadingLogo || !changes.size;
    el("discard-settings").hidden = !changes.size;
    el("save-status").textContent = changes.size ? "Есть несохранённые изменения" : "";
  }
  function fieldStatus(key) {
    const state = settings.fields[key];
    const reset = changes.get(key) === null;
    el("source-" + key).textContent = reset ? "После сохранения будет использовано исходное значение"
      : changes.has(key) ? "Изменено" : sourceNames[state.source];
    const button = document.querySelector('[data-reset="' + key + '"]');
    button.hidden = state.source !== "override" && !reset;
    button.textContent = reset ? "Отменить сброс" : "Сбросить";
    button.title = "Вернуть значение контейнера или значение по умолчанию";
  }
  function setChange(key, value, same) {
    if (same) changes.delete(key);
    else changes.set(key, value);
    fieldStatus(key);
    updateSaveBar();
  }
  function originalInput(input) {
    const field = settings.fields[input.id];
    if (input.type === "password" || field.source === "external") return "";
    return field.value ?? "";
  }
  const colorInputs = [...document.querySelectorAll(".accent-input input")];
  const hexColor = /^#[0-9a-f]{6}$/i;
  function showAccent(input) {
    const setting = input.closest("[data-setting]");
    const preview = setting.querySelector(".accent-preview");
    const color = changes.has(input.id) ? input.value : input.value || preview.dataset.savedColor;
    preview.style.backgroundColor = hexColor.test(color) ? color : "transparent";
    for (const button of setting.querySelectorAll("[data-color]")) {
      button.setAttribute("aria-pressed", String(button.dataset.color === color.toLowerCase()));
    }
    input.setAttribute("aria-invalid", String(changes.get(input.id) != null && !hexColor.test(color)));
  }
  for (const button of document.querySelectorAll("[data-color]")) {
    button.addEventListener("click", () => {
      const input = el(button.closest("[data-setting]").dataset.setting);
      input.value = button.dataset.color;
      input.dispatchEvent(new Event("input", {bubbles: true}));
    });
  }
  for (const input of scalarInputs) {
    input.addEventListener("input", () => {
      const isColor = colorInputs.includes(input);
      const value = isColor ? input.value.toLowerCase() : input.value;
      const original = originalInput(input);
      const clearReviewModel = input.id === "OPENROUTER_REVIEW_MODEL" && value === "";
      setChange(input.id, clearReviewModel ? null : value, value === (isColor ? original.toLowerCase() : original));
      if (isColor) showAccent(input);
      if (input.id === "PROJECT_CAPTION") el("hide-caption").checked = false;
    });
  }
  el("hide-caption").addEventListener("change", () => {
    const input = el("PROJECT_CAPTION");
    const hide = el("hide-caption").checked;
    if (hide) {
      input.value = "";
      setChange(input.id, "", settings.fields[input.id].source === "override" && originalInput(input) === "");
    } else {
      input.value = originalInput(input);
      setChange(input.id, "", true);
      input.focus();
    }
  });
  const appearance = new Set(["THEME", "PROJECT_NAME", "PROJECT_CAPTION", "PROJECT_LOGO", ...colorInputs.map(input => input.id)]);

  async function readLogo(file) {
    if (!["image/png", "image/jpeg", "image/webp"].includes(file.type)) throw new Error("Выберите логотип PNG, JPEG или WebP.");
    if (!file.size || file.size > 512 * 1024) throw new Error("Размер логотипа должен быть от 1 байта до 512 КиБ.");
    const uri = await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result);
      reader.onerror = () => reject(new Error("Не удалось прочитать логотип."));
      reader.readAsDataURL(file);
    });
    const image = new Image();
    image.src = uri;
    await image.decode().catch(() => { throw new Error("Не удалось прочитать изображение."); });
    if (Math.max(image.naturalWidth, image.naturalHeight) > 2048) throw new Error("Максимальная сторона логотипа — 2048 пикселей.");
    return uri;
  }
  function showLogo(uri) {
    const node = el("logo-preview");
    if (uri) node.src = uri;
    else node.removeAttribute("src");
    node.hidden = !uri;
  }
  el("PROJECT_LOGO").addEventListener("change", async event => {
    const input = event.target;
    const file = input.files[0];
    if (!file) return;
    loadingLogo = true;
    input.disabled = true;
    updateSaveBar();
    try {
      const uri = await readLogo(file);
      setChange(input.id, uri, uri === settings.fields.PROJECT_LOGO.value);
      showLogo(uri);
      notice("admin-error");
    } catch (error) {
      notice("admin-error", error.message);
    } finally {
      input.value = "";
      input.disabled = false;
      loadingLogo = false;
      updateSaveBar();
    }
  });

  const examples = el("REQUEST_EXAMPLES");
  examples.addEventListener("input", () => {
    const value = examples.value.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
    setChange(examples.id, value, JSON.stringify(value) === JSON.stringify(settings.catalog.examples));
  });
  const mode = el("catalog-mode");
  const groupSelect = el("catalog-group");
  const presetSelect = el("catalog-preset");
  const groups = () => styles[mode.value];
  const group = () => groups()[groupSelect.selectedIndex];
  const preset = () => group()?.presets[presetSelect.selectedIndex];
  function fillMenu(select, names, index) {
    select.replaceChildren(...names.map(name => new Option(name || "Без названия")));
    select.selectedIndex = Math.min(Math.max(0, index), names.length - 1);
    select.disabled = !names.length;
  }
  const presetInputs = {name: el("preset-name"), prompt: el("preset-prompt"), bpm: el("preset-bpm"), time: el("preset-time")};
  function showPreset() {
    const current = preset();
    for (const [key, input] of Object.entries(presetInputs)) {
      input.disabled = !current;
      input.value = current?.[key] ?? "";
    }
    el("remove-preset").disabled = !current;
  }
  function showGroup(presetIndex = 0) {
    const current = group();
    el("group-name").value = current?.name ?? "";
    el("group-name").disabled = el("remove-group").disabled = el("add-preset").disabled = !current;
    fillMenu(presetSelect, (current?.presets ?? []).map(item => item.name), presetIndex);
    showPreset();
  }
  function showStyles(groupIndex = 0, presetIndex = 0) {
    fillMenu(groupSelect, groups().map(item => item.name), groupIndex);
    showGroup(presetIndex);
  }
  function stylesChanged() {
    setChange("STYLE_CATALOG", styles, JSON.stringify(styles) === JSON.stringify(settings.catalog.styles));
  }
  mode.addEventListener("change", () => showStyles());
  groupSelect.addEventListener("change", () => showGroup());
  presetSelect.addEventListener("change", showPreset);
  el("group-name").addEventListener("input", event => {
    group().name = event.target.value;
    groupSelect.selectedOptions[0].text = group().name || "Без названия";
    stylesChanged();
  });
  for (const [key, input] of Object.entries(presetInputs)) {
    input.addEventListener("input", () => {
      preset()[key] = key === "bpm" ? input.valueAsNumber : input.value;
      if (key === "name") presetSelect.selectedOptions[0].text = input.value || "Без названия";
      stylesChanged();
    });
  }
  function addPreset() {
    group().presets.push({name: "", prompt: "", bpm: 120, time: "4"});
    showGroup(group().presets.length - 1);
    stylesChanged();
    el("preset-name").focus();
  }
  el("add-group").addEventListener("click", () => {
    groups().push({name: "", presets: []});
    showStyles(groups().length - 1);
    addPreset();
    el("group-name").focus();
  });
  el("add-preset").addEventListener("click", addPreset);
  el("remove-group").addEventListener("click", async () => {
    if (!await confirmAction("Убрать жанр?", "Из каталога будут убраны жанр и его поджанры. Изменения вступят в силу после сохранения.", "Убрать жанр")) return;
    const index = groupSelect.selectedIndex;
    groups().splice(index, 1);
    showStyles(index);
    stylesChanged();
  });
  el("remove-preset").addEventListener("click", async () => {
    if (!await confirmAction("Убрать поджанр?", "Изменение вступит в силу после сохранения настроек.", "Убрать поджанр")) return;
    const index = presetSelect.selectedIndex;
    group().presets.splice(index, 1);
    showGroup(index);
    stylesChanged();
  });

  function renderField(key) {
    const field = settings.fields[key];
    const reset = changes.get(key) === null;
    if (key === "STYLE_CATALOG") {
      styles = structuredClone(settings.catalog.styles);
      el("style-editor").disabled = reset;
      showStyles();
    } else if (key === "REQUEST_EXAMPLES") {
      examples.value = reset ? "" : settings.catalog.examples.join("\n");
      examples.placeholder = reset ? "Исходный список появится после сохранения" : sourceNames[field.source];
      examples.disabled = reset;
    } else if (key === "PROJECT_LOGO") {
      el(key).value = "";
      showLogo(reset ? null : field.value);
    } else {
      const input = el(key);
      const placeholder = reset ? "Исходное значение" : sourceNames[field.source];
      if (input.tagName === "SELECT") input.options[0].text = placeholder;
      else input.placeholder = placeholder;
      input.value = reset ? "" : originalInput(input);
      if (colorInputs.includes(input)) showAccent(input);
      if (key === "PROJECT_CAPTION") el("hide-caption").checked = !reset && field.source === "override" && field.value === "";
    }
    fieldStatus(key);
  }
  for (const button of document.querySelectorAll("[data-reset]")) {
    button.addEventListener("click", () => {
      const key = button.dataset.reset;
      if (changes.get(key) === null) changes.delete(key);
      else changes.set(key, null);
      renderField(key);
      if (key === "MUSIC_ENGINE") updateEngineHints();
      updateSaveBar();
    });
  }
  function renderSettings() {
    for (const button of document.querySelectorAll("[data-reset]")) renderField(button.dataset.reset);
    updateSaveBar();
    if (engineState) showEngine(engineState);
    refreshEngine();
  }

  function showEngine(engine) {
    engineState = engine;
    const name = [...el("MUSIC_ENGINE").options].find(option => option.value === engine.name)?.textContent || engine.name;
    const text = name + " · " + engine.health.detail;
    if (el("engine-status").textContent !== text) el("engine-status").textContent = text;
    el("engine-status").dataset.health = engine.health.status;
    updateEngineHints();
    const locked = Boolean(engine.required_engine && engine.required_engine === engine.name);
    el("MUSIC_ENGINE").disabled = locked;
    document.querySelector('[data-reset="MUSIC_ENGINE"]').disabled = locked;
    notice("engine-busy", locked ? "Смена генератора станет доступна, когда очередь освободится." :
      engine.required_engine ? "Для сохранённой очереди восстановите прежний генератор и адрес." : "");
    el("resume-engine").hidden = !engine.uncertain;
  }
  function updateEngineHints() {
    const selected = el("MUSIC_ENGINE").value;
    el("yue-license").hidden = engineState?.name !== "yue2" && selected !== "yue2";
    const showRunware = (selected || engineState?.name) === "runware";
    el("runware-balance").hidden = !showRunware;
    if (el("section-connections").hidden) return;
    if (showRunware) runwareBalance.refresh();
    openrouterBalance.refresh();
  }
  el("MUSIC_ENGINE").addEventListener("input", updateEngineHints);
  let readingEngine = false;
  async function refreshEngine() {
    if (!settings || readingEngine || document.hidden || el("section-connections").hidden) return;
    updateEngineHints();
    readingEngine = true;
    try { showEngine(await api("/api/admin/engine")); }
    catch (error) { el("engine-status").textContent = error.message; el("engine-status").dataset.health = "red"; }
    finally { readingEngine = false; }
  }
  setInterval(refreshEngine, 5000);
  el("resume-engine").addEventListener("click", async () => {
    const token = engineState?.uncertain;
    if (!token || !await confirmAction("Возобновить очередь?",
      "Убедитесь, что YuE2 закончил работу или был перезапущен. Прерванная операция завершится ошибкой, очередь продолжит работу.",
      "Генератор свободен")) return;
    try { showEngine(await api("/api/admin/engine/resume", "POST", {token})); }
    catch (error) { notice("admin-error", error.message); }
  });
  el("discard-settings").addEventListener("click", async () => {
    if (!await confirmAction("Отменить изменения?", "Будут восстановлены последние сохранённые настройки.", "Отменить изменения")) return;
    changes.clear();
    notice("admin-error");
    renderSettings();
  });
  function validateStyles() {
    for (const [modeName, categories] of Object.entries(styles)) {
      for (const [groupIndex, category] of categories.entries()) {
        const presetIndex = category.presets.findIndex(item =>
          !item.name.trim() || !item.prompt.trim() || !Number.isInteger(item.bpm) || item.bpm < 60 || item.bpm > 180);
        if (category.name.trim() && category.presets.length && presetIndex === -1) continue;
        selectTab(el("tab-catalog"));
        mode.value = modeName;
        showStyles(groupIndex, Math.max(0, presetIndex));
        if (!category.name.trim()) el("group-name").focus();
        else if (!category.presets.length) el("add-preset").focus();
        else el("preset-name").focus();
        throw new Error("Заполните название жанра и хотя бы один поджанр с описанием и темпом от 60 до 180 BPM.");
      }
    }
  }
  el("global-form").addEventListener("submit", async event => {
    event.preventDefault();
    if (saving || loadingLogo || !changes.size) return;
    try {
      const invalid = colorInputs.find(input => changes.get(input.id) != null && !hexColor.test(input.value));
      if (invalid) {
        selectTab(el("tab-appearance"));
        invalid.focus();
        throw new Error("Введите цвет в формате #RRGGBB, например #6C48B5.");
      }
      if (changes.get("STYLE_CATALOG")) validateStyles();
      saving = true;
      el("global-fields").disabled = true;
      el("save-status").textContent = "Сохраняем…";
      notice("admin-error");
      const refreshBrand = [...changes.keys()].some(key => appearance.has(key));
      settings = await api("/api/admin/settings", "PATCH", {changes: Object.fromEntries(changes)});
      if (changes.has("RUNWARE_API_KEY") || changes.has("RUNWARE_API_URL")) runwareBalance.clear();
      if (changes.has("OPENROUTER_API_KEY")) openrouterBalance.clear();
      changes.clear();
      if (refreshBrand) {
        history.replaceState({...history.state, adminSaved: true}, "");
        location.reload();
        return;
      }
      renderSettings();
      el("save-status").textContent = "Настройки сохранены";
      await loadUsers();
    } catch (error) {
      notice("admin-error", error.message);
      updateSaveBar();
    } finally {
      saving = false;
      el("global-fields").disabled = false;
      el("save-settings").disabled = !changes.size;
    }
  });

  const accountDialog = el("account-dialog");
  function accountChanged() {
    return accountDialog.open && (el("account-name").value !== "" || el("account-password").value !== "");
  }
  async function closeAccount() {
    if (accountBusy) return;
    if (accountChanged() && !await confirmAction("Закрыть окно?", "Изменения не сохранятся.", "Закрыть без сохранения")) return;
    accountDialog.close();
  }
  el("close-account").addEventListener("click", closeAccount);
  accountDialog.addEventListener("cancel", event => { event.preventDefault(); closeAccount(); });
  onBackdrop(accountDialog, closeAccount);
  accountDialog.addEventListener("close", () => { el("account-form").reset(); });
  function editUser(user) {
    selectedUser = user;
    notice("account-error");
    el("account-form").reset();
    el("account-dialog-title").textContent = user ? "Сменить пароль · " + user.username : "Создать пользователя";
    el("account-name-field").hidden = Boolean(user);
    el("save-account").textContent = user ? "Сменить пароль" : "Создать";
    accountDialog.showModal();
    el(user ? "account-password" : "account-name").focus();
  }
  el("add-user").addEventListener("click", () => editUser(null));
  el("account-form").addEventListener("submit", async event => {
    event.preventDefault();
    if (accountBusy) return;
    const password = el("account-password").value;
    const username = el("account-name").value.trim();
    if (!password || (!selectedUser && !username)) {
      notice("account-error", selectedUser ? "Введите новый пароль." : "Заполните логин и пароль.");
      return;
    }
    if ([...password].length < 8) { notice("account-error", "Пароль должен содержать не менее 8 символов."); return; }
    accountBusy = true;
    el("save-account").disabled = true;
    try {
      if (selectedUser) await api("/api/admin/users/" + encodeURIComponent(selectedUser.id), "PATCH", {password});
      else await api("/api/admin/users", "POST", {username, password});
      accountDialog.close();
      await loadUsers();
      el("accounts-status").textContent = selectedUser ? "Пароль изменён" : "Пользователь создан";
    } catch (error) {
      notice(accountDialog.open ? "account-error" : "admin-error", error.message);
    } finally {
      accountBusy = false;
      el("save-account").disabled = false;
    }
  });
  async function deleteUser(user, button) {
    if (!await confirmAction("Удалить пользователя?", "Пользователь «" + user.username + "» потеряет доступ к панели.", "Удалить пользователя")) return;
    button.disabled = true;
    try {
      await api("/api/admin/users/" + encodeURIComponent(user.id), "DELETE");
      await loadUsers();
      el("accounts-status").textContent = "Пользователь удалён";
    } catch (error) {
      notice("admin-error", error.message);
      button.disabled = false;
    }
  }
  function accountRow(user) {
    const row = document.createElement("li");
    const identity = document.createElement("div");
    identity.className = "account-name";
    identity.textContent = user.username;
    const role = document.createElement("span");
    role.className = "account-role";
    role.textContent = user.is_admin ? "Главный администратор" : "Пользователь";
    identity.append(role);
    row.append(identity);
    if (!user.is_admin) {
      const actions = document.createElement("div");
      actions.className = "actions";
      const edit = document.createElement("button");
      edit.type = "button";
      edit.textContent = "Сменить пароль";
      edit.addEventListener("click", () => editUser(user));
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "text-btn danger";
      remove.textContent = "Удалить";
      remove.addEventListener("click", () => deleteUser(user, remove));
      actions.append(edit, remove);
      row.append(actions);
    }
    return row;
  }
  async function loadUsers() {
    const {users} = await api("/api/admin/users");
    el("account-list").replaceChildren(...users.map(accountRow));
  }

  const unsaved = () => !leaving && (changes.size > 0 || accountChanged() || loadingLogo);
  async function mayLeave() {
    return !unsaved() || await confirmAction("Покинуть настройки?", "Изменения не сохранятся.", "Уйти без сохранения");
  }
  el("back-to-studio").addEventListener("click", async event => {
    if (!unsaved() || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    if (await mayLeave()) { leaving = true; location.assign("/"); }
  });
  window.navigation?.addEventListener("navigate", event => {
    if (!unsaved() || !event.cancelable || event.hashChange || event.destination.sameDocument) return;
    event.preventDefault();
    mayLeave().then(confirmed => {
      if (!confirmed) return;
      leaving = true;
      if (event.navigationType === "reload") location.reload();
      else if (event.navigationType === "traverse") window.navigation.traverseTo(event.destination.key);
      else location.assign(event.destination.url);
    });
  });
  async function load() {
    try {
      settings = await api("/api/admin/settings");
      renderSettings();
      await loadUsers();
      el("global-fields").disabled = false;
      if (history.state?.adminSaved) {
        history.replaceState({...history.state, adminSaved: false}, "");
        el("save-status").textContent = "Настройки сохранены";
      }
    } catch (error) {
      notice("admin-error", error.message);
    } finally {
      notice("load-status");
    }
  }
  load();
})();
