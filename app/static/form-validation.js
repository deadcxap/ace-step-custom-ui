"use strict";

// Keep errors in the form while preserving HTML constraints and keyboard submission.
for (const form of document.querySelectorAll("form[data-validation-message]")) {
  const notice = document.getElementById(form.dataset.validationMessage);
  form.noValidate = true;
  form.addEventListener("submit", event => {
    const input = Array.from(form.elements).find(field => field.willValidate && !field.validity.valid);
    if (!input) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    const label = input.labels?.[0]?.firstChild?.textContent.trim() || "Поле";
    let hint = "проверьте значение.";
    if (input.validity.valueMissing) hint = "заполните поле.";
    else if (input.validity.badInput) hint = "введите число.";
    else if (input.validity.rangeUnderflow) hint = "минимум " + input.min + ".";
    else if (input.validity.rangeOverflow) hint = "максимум " + input.max + ".";
    else if (input.validity.stepMismatch) hint = "введите целое число.";
    notice.textContent = label + " — " + hint;
    notice.hidden = false;
    input.setAttribute("aria-invalid", "true");
    input.focus();
    input.addEventListener("input", () => {
      input.removeAttribute("aria-invalid");
      notice.hidden = true;
    }, {once: true});
  }, true);
}
