"""Conservative text evidence for a saved leaf category, without another model call."""

import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from unicodedata import normalize

from worker.database.models import Category
from worker.schemas.analysis import ClothDescription

# Literal names always come from the DB. These are equivalent written forms, not
# guesses from a brand, model, material or a generic description such as «кофта».
_FORMS = (
    "футболка|футболки|футболку|футболок|t shirt|tshirt|tee",
    "лонгслив|лонгсливы|лонгслива|long sleeve|longsleeve",
    "зипка|зипки|зипку|худи на молнии|zip hoodie|zip up hoodie",
    "худи|hoodie|hoodies",
    "свитер|свитеры|свитера|sweater",
    "свитшот|свитшоты|свитшота|sweatshirt",
    "рубашка|рубашки|рубашку|рубашек|shirt",
    "пиджак|пиджаки|пиджака|блейзер|blazer",
    "джинсы|джинсов|джинсами|jeans",
    "штаны|штанов|штанами|брюки|брюк|trousers|pants",
    "куртка|куртки|куртку|курток|jacket",
    "пальто|coat",
    "шуба|шубы|шубу|fur coat",
    "бомбер|бомберы|бомбера|bomber|bomber jacket",
    "ветровка|ветровки|ветровку|windbreaker",
    "кожанка|кожанки|кожанку|кожаная куртка|кожаную куртку|leather jacket",
    "пуховик|пуховики|пуховика|down jacket|puffer jacket",
    "кроссовки|кроссовок|кроссовка|sneakers",
    "ботинки|ботинок|ботинками|boots",
    "кеды|кед|кедами",
    "сумка|сумки|сумку|сумок|bag",
    "ремень|ремни|ремня|belt",
    "шапка|шапки|шапку|beanie",
    "шарф|шарфы|шарфа|scarf",
    "перчатки|перчаток|gloves",
    "платье|платья|платьев|dress",
    "юбка|юбки|юбку|skirt",
)
_NON_TITLE = re.compile(r"~~[^\n]*?~~|(?:https?://|t\.me/)\S+|(?<!\w)@\w+")
_WORDS = re.compile(r"[^\W_]+")
_TYPE_LABEL = r"(?:(?:тип|вид)(?: товара| одежды)?|категория)"
_TYPE_LINE = re.compile(rf"^[\s*_]*{_TYPE_LABEL}[\s*_]*:")
_DIRECT_PREFIX = re.compile(
    r"(?:\d+ )?(?:(?:продаю|продам|продается|в продаже|новая|новые|новый|новое) )*"
)
_INDIRECT = re.compile(
    r"(?:^| )(?:не|под|как|с|со|к|для|без|кроме|вместо|not|like|with|for|without) $"
)


def _literal(value: str | None) -> str:
    text = normalize("NFKC", value or "").casefold().replace("ё", "е")
    return " ".join(_NON_TITLE.sub(" ", text).split())


def _words(value: str | None) -> str:
    return " ".join(_WORDS.findall(_literal(value)))


def _contains(text: str, phrase: str) -> bool:
    return bool(phrase and f" {phrase} " in f" {text} ")


def _price_pattern(price: str) -> re.Pattern[str]:
    # A digit next to a grouping separator may be part of the same amount.
    left = r"(?<!\w)(?<!\d[ .,'’])" if price[0].isdigit() else r"(?<!\w)"
    right = r"(?!\w|[.,'’]\d| \d{3}\b)" if price[-1].isdigit() else r"(?!\w)"
    return re.compile(f"{left}{re.escape(price)}{right}")


class _Terms:
    def __init__(self, categories: Sequence[Category]):
        exact: dict[str, set[int]] = defaultdict(set)
        for category in categories:
            label = _words(category.name)
            if label and category.id > 0:
                exact[label].add(category.id)
        aliases = {}
        for group in _FORMS:
            forms = group.split("|")
            ids = {id_ for form in forms for id_ in exact.get(form, ())}
            if ids:
                aliases.update(dict.fromkeys(forms, ids))
        # A literal label wins over an alias. Match longer phrases first so that
        # «худи на молнии» doesn't also count as «худи» when both leaves exist.
        self.ids = aliases | exact
        pattern = "|".join(map(re.escape, sorted(self.ids, key=lambda s: (-len(s), s))))
        self.pattern = re.compile(rf"\b(?:{pattern})\b" if pattern else r"(?!)")

    def key(self, words: str) -> str:
        def replace(match: re.Match[str]) -> str:
            ids = self.ids[match[0]]
            return f"#{next(iter(ids))}" if len(ids) == 1 else match[0]

        return self.pattern.sub(replace, words)

    def category(self, words: str, *, direct: bool, model_name: str = "") -> int | None:
        matches = list(self.pattern.finditer(words))
        ids = {id_ for match in matches for id_ in self.ids[match[0]]}
        if len(ids) != 1:
            return None
        prefixes = [words[: match.start()] for match in matches]
        if any(_INDIRECT.search(prefix) for prefix in prefixes):
            return None
        if direct and not any(
            _DIRECT_PREFIX.fullmatch(prefix)
            or (model_name and prefix.rstrip() == model_name)
            for prefix in prefixes
        ):
            return None
        return next(iter(ids))


def categories_from_text(
    text: str,
    lots: Sequence[tuple[int, ClothDescription]],
    categories: Sequence[Category],
    *,
    multiple: bool,
) -> dict[int, int]:
    """Match an explicit type to each lot's own caption heading, not the whole album."""
    if not categories or not lots:
        return {}
    terms = _Terms(categories)
    literal_lines = [
        _literal(line) if not line.lstrip().startswith(">") else ""
        for line in text.splitlines()
    ]
    lines = [" ".join(_WORDS.findall(line)) for line in literal_lines]
    keys = [set(terms.key(line).split()) for line in lines]
    declared = {
        i: terms.category(" ".join(_WORDS.findall(line[label.end() :])), direct=False)
        for i, line in enumerate(literal_lines)
        if (label := _TYPE_LINE.match(line))
    }
    single_types = set(declared.values()) if not multiple else set()
    if len(single_types) > 1:
        return {}

    inline_prices: dict[int, set[int]] = defaultdict(set)
    if multiple:
        for position, lot in lots:
            price = _literal(lot.price)
            if price:
                exact_price = _price_pattern(price)
                for i, line in enumerate(literal_lines):
                    if exact_price.search(line):
                        inline_prices[i].add(position)
    titles = {}
    anchors = {}
    for position, lot in lots:
        name, brand = _words(lot.name), _words(lot.brand)
        if _contains(name, brand):
            name = f" {name} ".replace(f" {brand} ", " ", 1).strip()
        titles[position] = name
        title = set(terms.key(name).split())
        if not title:
            # An unnamed lot can use an explicit heading with its unique verbatim
            # price on the same line. The price identifies the line, not the type.
            candidates = [
                i for i, owners in inline_prices.items() if owners == {position}
            ]
        else:
            candidates = [
                i
                for i, line in enumerate(keys)
                if title <= line
                and (i not in inline_prices or position in inline_prices[i])
            ]
        priced = [i for i in candidates if position in inline_prices.get(i, ())]
        candidates = priced or candidates
        for marker in (brand, *map(_words, lot.size or [])):
            if len(candidates) <= 1:
                break
            candidates = [
                i for i in candidates if _contains(lines[i], marker)
            ] or candidates
        if len(candidates) == 1:
            anchors[position] = candidates[0]

    uses = Counter(anchors.values())
    resolved = {}
    for position, lot in lots:
        name, brand = titles[position], _words(lot.brand)
        title_has_terms = bool(terms.pattern.search(name))
        title_id = terms.category(name, direct=False)
        anchor = anchors.get(position)
        anchored = anchor is not None
        if anchor is None and not multiple:
            anchor = next((i for i, line in enumerate(lines) if line), None)
        if anchor is None or uses[anchor] > 1:
            continue
        line = lines[anchor]
        if _contains(line, brand):
            line = f" {line} ".replace(f" {brand} ", " ", 1).strip()
        category_id = (
            declared[anchor]
            if anchor in declared
            else terms.category(
                line, direct=not (anchored and title_has_terms), model_name=name
            )
        )
        if single_types:
            # In a single-lot caption the declaration can come after other fields.
            if category_id is not None and category_id not in single_types:
                continue
            (category_id,) = single_types
        next_line = anchor + 1
        if (
            multiple
            and next_line in declared
            and anchor not in declared
            and not terms.pattern.search(line)
            and not uses[next_line]
            and (next_line not in inline_prices or position in inline_prices[next_line])
        ):
            # In an album, only use an adjacent declaration without competing ownership.
            category_id = declared[next_line]
        if category_id is not None and (not title_has_terms or category_id == title_id):
            resolved[position] = category_id
    return resolved
