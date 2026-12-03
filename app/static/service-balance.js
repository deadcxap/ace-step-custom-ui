"use strict";

function createBalanceReadout(service, api, onResize) {
  const element = document.createElement("div");
  element.className = "service-balance meta";
  element.dataset.balance = service;
  const cloud = service === "runware";
  const label = cloud ? "Баланс Runware" : "Остаток лимита ключа OpenRouter";
  const dollars = new Intl.NumberFormat("ru", {
    style: "currency", currency: "USD", currencyDisplay: "narrowSymbol", maximumFractionDigits: 6,
  });
  const plurals = new Intl.PluralRules("ru");
  let data;
  let revision = 0;
  let nextRead = 0;

  function render() {
    const lines = [];
    if (!data) lines.push(label + " · загружаем…");
    else if (data.status === "unconfigured") lines.push(label + " · " + (data.detail || "ключ не задан"));
    else if (data.status === "unavailable") lines.push(label + " · данные недоступны");
    else if (Number.isFinite(data.remaining_usd)) {
      let amount = dollars.format(data.remaining_usd);
      if (!cloud && Number.isFinite(data.limit_usd)) amount += " из " + dollars.format(data.limit_usd);
      lines.push(label + " · " + amount);
    } else if (!cloud && (data.status === "unlimited" || data.status === "stale")) {
      lines.push("Лимит ключа OpenRouter не установлен");
    }

    if (cloud && data?.statistics) {
      const rate = data.statistics.cost_per_minute_usd;
      if (Number.isFinite(rate)) {
        const tracks = data.statistics.tracks;
        const sample = tracks.toLocaleString("ru") + (plurals.select(tracks) === "one" ? " треку" : " трекам");
        lines.push("Средняя цена минуты · " + dollars.format(rate) + " по " + sample);
        if (Number.isFinite(data.estimated_minutes)) {
          const minutes = data.estimated_minutes;
          lines.push(minutes > 0 && minutes < 1 ? "Хватит меньше чем на минуту" :
            "Хватит примерно на " + Math.floor(minutes).toLocaleString("ru") + " мин");
        } else if (rate === 0) lines.push("Для прогноза нужна хотя бы одна платная генерация.");
      } else {
        lines.push("Для прогноза нужен готовый трек с известной стоимостью.");
      }
    }
    if (data?.updated_at != null) {
      const time = new Date(data.updated_at * 1000).toLocaleString("ru", {
        day: "numeric", month: "short", hour: "2-digit", minute: "2-digit",
      });
      lines.push((data.status === "stale" ? "Не удалось обновить · данные на " : "Обновлено ") + time);
    }
    element.textContent = lines.join("\n");
    onResize?.();
  }

  async function refresh() {
    if (document.hidden || performance.now() < nextRead) return;
    const request = ++revision;
    nextRead = Infinity;
    try {
      const result = await api("/api/admin/balances?service=" + service);
      if (request === revision) data = result;
    } catch {
      if (request === revision) data = data?.updated_at != null ? {...data, status: "stale"} : {status: "unavailable"};
    } finally {
      if (request === revision) {
        nextRead = performance.now() + 60000;
        render();
      }
    }
  }

  function invalidate() {
    revision++;
    nextRead = 0;
  }
  function clear() {
    invalidate();
    data = null;
    render();
  }
  render();
  return {element, refresh, clear, invalidate};
}
