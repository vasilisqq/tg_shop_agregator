const ALL_CATEGORIES = "Все категории";

function setExpanded(button, list, expanded) {
  if (!expanded && list.contains(document.activeElement)) button.focus();
  button.setAttribute("aria-expanded", String(expanded));
  list.hidden = !expanded;
}

export function createCategoryPicker(trigger, list, template, onSelect) {
  const valueLabel = trigger.querySelector(".category-value");
  const choices = new Map();
  let value = "all";

  function setChoice(id) {
    choices.get(value)?.removeAttribute("aria-current");
    value = id;
    const choice = choices.get(id);
    choice?.setAttribute("aria-current", "true");
    valueLabel.textContent = choice?.querySelector(".category-name").textContent ?? (
      id === "all" ? ALL_CATEGORIES : trigger.disabled ? "Категория из ссылки" : "Недоступная категория"
    );
    trigger.classList.toggle("has-category", id !== "all");
  }

  function reset(tree, selected) {
    setExpanded(trigger, list, false);
    choices.clear();
    trigger.disabled = !tree;
    if (!tree) {
      list.replaceChildren();
      setChoice(selected);
      return;
    }

    const opened = new Set(tree.path(selected).slice(0, -1).map(({ id }) => String(id)));
    function itemFor(id, name) {
      const item = template.content.firstElementChild.cloneNode(true);
      const choice = item.querySelector(".category-choice");
      const expand = item.querySelector(".category-expand");
      choice.value = id;
      choice.querySelector(".category-name").textContent = name;
      choices.set(id, choice);

      const children = id === "all" ? [] : tree.children(id);
      if (children.length) {
        const group = document.createElement("ul");
        group.id = `category-branch-${id}`;
        group.className = "category-children";
        group.setAttribute("role", "list");
        expand.setAttribute("aria-controls", group.id);
        expand.setAttribute("aria-label", `Подкатегории: ${name}`);
        setExpanded(expand, group, opened.has(id));
        group.append(...children.map(({ id, name }) => itemFor(String(id), name)));
        item.append(group);
      } else expand.remove();
      return item;
    }

    list.replaceChildren(
      itemFor("all", ALL_CATEGORIES),
      ...tree.children("all").map(({ id, name }) => itemFor(String(id), name)),
    );
    setChoice(selected);
  }

  function setAvailability(isAvailable) {
    for (const [id, choice] of choices) {
      choice.disabled = id !== "all" && !isAvailable(id);
    }
  }

  trigger.addEventListener("click", () => setExpanded(trigger, list, list.hidden));
  list.addEventListener("click", ({ target }) => {
    const button = target.closest("button");
    if (!button || button.disabled) return;
    if (button.matches(".category-expand")) {
      const group = document.getElementById(button.getAttribute("aria-controls"));
      setExpanded(button, group, group.hidden);
      return;
    }
    const changed = button.value !== value;
    if (changed) setChoice(button.value);
    setExpanded(trigger, list, false);
    if (document.activeElement !== trigger) trigger.focus();
    if (changed) onSelect(value);
  });

  trigger.parentElement.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || list.hidden) return;
    event.preventDefault();
    setExpanded(trigger, list, false);
  });

  return { get value() { return value; }, reset, setAvailability };
}
