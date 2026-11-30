"""Small local table of context-limited cooking substitutions."""
from azella_core.search import fold

_RULES = (
    {
        "source": ("сметана", "sour cream", "skābais krējums"),
        "target": "Greek yogurt / grieķu jogurts / греческий йогурт",
        "aliases": ("греческий йогурт", "greek yogurt", "grieķu jogurts"),
        "contexts": ("cold sauce", "соус", "холодный соус", "aukstā mērce", "cold dressing", "заправка"),
        "taste": "Less tangy; choose plain unsweetened yogurt.",
        "texture": "Thinner and lighter; drain first if a thick texture matters.",
        "method": "Stir in cold; avoid boiling, which can split it.",
        "caution": "Both may contain dairy; check the product label for allergies.",
        "allergens": ("dairy", "milk", "lactose"),
    },
    {
        "source": ("сливочное масло", "butter", "sviests"),
        "target": "neutral vegetable oil / neitrāla augu eļļa / нейтральное растительное масло",
        "aliases": ("растительное масло", "vegetable oil", "augu eļļa"),
        "contexts": ("sauté", "жарка", "обжарка", "cepšana", "frying", "roasting", "запекание"),
        "taste": "Less buttery and usually more neutral.",
        "texture": "Can make baked goods denser or greasier; not a universal baking swap.",
        "method": "Use only for sautéing or roasting; start with a little less oil and adjust.",
        "caution": "Oil type and processing vary; check the label for restrictions.",
        "allergens": (),
    },
    {
        "source": ("панировочные сухари", "breadcrumbs", "rīvmaize"),
        "target": "crushed unsweetened plain crackers / sasmalcināti nesaldināti sausiņi / измельчённые несладкие сухари",
        "aliases": ("несладкие сухари", "plain unsweetened crackers", "nesaldināti sausiņi"),
        "contexts": ("coating", "панировка", "мясные шарики", "meatballs", "kotletes"),
        "taste": "May be saltier; use plain, unsweetened crackers.",
        "texture": "Crush to a similar fine crumb; moisture absorption can differ.",
        "method": "Add gradually and allow the mixture to rest before adjusting.",
        "caution": "Often contains wheat/gluten; verify the exact package ingredients.",
        "allergens": ("wheat", "gluten"),
    },
    {
        "source": ("лимонный сок", "lemon juice", "citronu sula"),
        "target": "lime juice / laima sula / сок лайма",
        "aliases": ("сок лайма", "lime juice", "laima sula"),
        "contexts": ("dressing", "заправка", "маринад", "marinade", "mērce"),
        "taste": "More aromatic and sometimes more bitter; keep tasting.",
        "texture": "Liquid acidity is similar, but intensity varies by fruit.",
        "method": "Add a little at a time and taste before adding more.",
        "caution": "Citrus sensitivities can overlap; do not treat this as allergen-safe.",
        "allergens": ("citrus",),
    },
)


def _words(value):
    return set(fold(value).split())


def suggest(ingredient: str, *, context: str = "", avoid: tuple[str, ...] | list[str] = ()) -> list[dict]:
    """Return reviewed substitutions only for an exact source and matching context.

    `avoid` is a user-supplied list of allergens/restrictions. Any lexical overlap
    with a candidate suppresses that suggestion; this is a conservative aid, not a
    food-safety guarantee.
    """
    if not isinstance(ingredient, str) or not 1 <= len(ingredient.strip()) <= 120:
        raise ValueError("Invalid ingredient")
    if not isinstance(context, str) or len(context) > 200:
        raise ValueError("Invalid cooking context")
    if not isinstance(avoid, (tuple, list)) or len(avoid) > 30 or any(not isinstance(x, str) or len(x) > 100 for x in avoid):
        raise ValueError("Invalid restrictions")
    name = fold(ingredient).strip()
    context_folded = fold(context)
    restrictions = set().union(*(_words(x) for x in avoid)) if avoid else set()
    if 'dairy' in restrictions or 'milk' in restrictions:
        restrictions.update(('dairy', 'milk', 'lactose'))
    if 'gluten' in restrictions or 'wheat' in restrictions:
        restrictions.update(('gluten', 'wheat'))
    result = []
    for rule in _RULES:
        if name not in {fold(value) for value in rule["source"]}:
            continue
        if not context or not any(fold(term) in context_folded for term in rule["contexts"]):
            continue
        candidate_words = _words(" ".join(rule["aliases"]))
        if restrictions and (candidate_words & restrictions or restrictions & set(rule['allergens'])):
            continue
        result.append({"replacement": rule["target"], "taste": rule["taste"],
                       "texture": rule["texture"], "method": rule["method"],
                       "caution": rule["caution"], "requires_context": True})
    return result
