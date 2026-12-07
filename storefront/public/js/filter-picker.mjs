const openPickers = new WeakMap();

export function createFilterPicker(trigger, list, template, onSelect) {
  const field = trigger.parentElement;
  const dialog = field.closest("dialog");
  const valueLabel = trigger.querySelector(".filter-value");
  let options = [];
  let selected = -1;
  let active = -1;
  let prefix = "";
  let lastTyped = 0;

  const canChoose = (index) => options[index] && !options[index].disabled;

  function availableFrom(index, step) {
    for (; options[index]; index += step) {
      if (canChoose(index)) return index;
    }
    return -1;
  }

  function markSelected(index) {
    options[selected]?.element.setAttribute("aria-selected", "false");
    selected = index;
    const { element, label, value } = options[index];
    element.setAttribute("aria-selected", "true");
    valueLabel.textContent = label;
    trigger.classList.toggle("has-value", value !== "");
  }

  function moveTo(index) {
    if (!canChoose(index)) return;
    options[active]?.element.removeAttribute("data-active");
    active = index;
    const { element } = options[index];
    element.dataset.active = "";
    trigger.setAttribute("aria-activedescendant", element.id);
    element.scrollIntoView({ block: "nearest" });
  }

  function open(index = selected) {
    const first = canChoose(index) ? index : availableFrom(0, 1);
    if (first < 0) return;
    openPickers.get(dialog)?.();
    openPickers.set(dialog, close);
    list.hidden = false;
    trigger.setAttribute("aria-expanded", "true");
    trigger.focus({ preventScroll: true });
    list.scrollIntoView({ block: "nearest" });
    moveTo(first);
  }

  function close() {
    if (list.hidden) return;
    openPickers.delete(dialog);
    list.hidden = true;
    trigger.setAttribute("aria-expanded", "false");
    trigger.removeAttribute("aria-activedescendant");
    options[active]?.element.removeAttribute("data-active");
    active = -1;
    prefix = "";
  }

  function returnFocus() {
    trigger.focus({ preventScroll: true });
    trigger.scrollIntoView({ block: "nearest" });
  }

  function dismiss(event) {
    if (list.hidden) return;
    event.preventDefault();
    close();
    returnFocus();
  }

  function choose(index) {
    if (trigger.disabled || list.hidden || !canChoose(index)) return;
    markSelected(index);
    close();
    returnFocus();
    onSelect();
  }

  function reset(choices, value, disabled) {
    close();
    const fragment = trigger.ownerDocument.createDocumentFragment();
    options = choices.map(([key, label], index) => {
      const element = template.content.firstElementChild.cloneNode(true);
      element.id = `${list.id}-${index}`;
      element.firstElementChild.textContent = label;
      fragment.append(element);
      return { element, label, value: key, disabled: false };
    });
    list.replaceChildren(fragment);
    selected = -1;
    markSelected(Math.max(0, options.findIndex((option) => option.value === value)));
    trigger.disabled = disabled;
  }

  function setAvailability(isAvailable) {
    for (const option of options) {
      const disabled = !isAvailable(option.value);
      if (option.disabled === disabled) continue;
      option.disabled = disabled;
      if (disabled) option.element.setAttribute("aria-disabled", "true");
      else option.element.removeAttribute("aria-disabled");
    }
    if (!list.hidden && !canChoose(active)) {
      const first = availableFrom(0, 1);
      if (first < 0) close();
      else moveTo(first);
    }
  }

  function typeAhead(key, time) {
    const letter = key.toLocaleLowerCase("ru");
    prefix = time - lastTyped > 650 ? letter : prefix + letter;
    lastTyped = time;
    const repeated = [...prefix].every((character) => character === letter);
    const start = active + (repeated ? 1 : 0);
    for (let i = 0; i < options.length; i++) {
      const index = (start + i) % options.length;
      if (canChoose(index) && options[index].label.toLocaleLowerCase("ru").startsWith(repeated ? letter : prefix)) {
        moveTo(index);
        break;
      }
    }
  }

  trigger.addEventListener("click", () => {
    if (list.hidden) open();
    else {
      close();
      returnFocus();
    }
  });
  // Keep DOM focus on the combobox while its active option is announced.
  list.addEventListener("mousedown", (event) => {
    if (event.target.closest(".filter-option")) event.preventDefault();
  });
  list.addEventListener("click", ({ target }) => {
    const element = target.closest(".filter-option");
    const index = options.findIndex((option) => option.element === element);
    if (index >= 0) choose(index);
  });

  trigger.addEventListener("keydown", (event) => {
    if (trigger.disabled) return;
    const { key } = event;
    if (key === "Escape") return dismiss(event);
    if (key === "Tab") return close();
    if (event.ctrlKey || event.metaKey || event.altKey || event.isComposing) return;

    if (key === "Enter" || key === " ") {
      event.preventDefault();
      if (event.repeat) return;
      if (list.hidden) open();
      else choose(active);
    } else if (["ArrowUp", "ArrowDown", "Home", "End"].includes(key)) {
      event.preventDefault();
      prefix = "";
      const step = key === "ArrowUp" ? -1 : 1;
      const index = key === "Home" ? availableFrom(0, 1)
        : key === "End" ? availableFrom(options.length - 1, -1)
        : list.hidden ? selected : availableFrom(active + step, step);
      if (list.hidden) open(index);
      else moveTo(index);
    } else if ([...key].length === 1) {
      event.preventDefault();
      if (list.hidden) open();
      typeAhead(key, event.timeStamp);
    }
  });

  // Dismiss after the click, so an in-flow list doesn't move another control out
  // from under the pointer while that control is being pressed.
  dialog.addEventListener("click", ({ target }) => { if (!field.contains(target)) close(); });
  dialog.addEventListener("cancel", dismiss);
  dialog.addEventListener("close", close);

  return { get value() { return options[selected]?.value ?? ""; }, reset, setAvailability };
}
