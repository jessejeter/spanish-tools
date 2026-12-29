"""Articles on noun cards (agreed Dec 29 2026): every noun shows its article in both
languages, so the learner always produces it: el umbral / the threshold, la mesa / the
table, los modales / the manners.

Spanish article from the part of speech:
- noun (M) -> el, noun (F) -> la; plural noun (M/F) -> los/las
- noun (FX): feminine with a stressed a- -> el (el agua, el aula, el arma)
- noun (CH): person nouns that change form by gender (despistado/despistada) -> el,
  the dictionary's masculine form
- noun (CO): one form for both genders (el/la albañil, el/la testigo) -> el/la
A few common-gender entries in the sheet are really one gender; FIXED_ARTICLE overrides.
"""

import re

FIXED_ARTICLE = {"coliflor": "la", "portátil": "el"}
_HAS_ES = re.compile(r"^(el|la|los|las|el/la|lo)\s", re.I)
_HAS_EN = re.compile(r"^(the|a|an)\s", re.I)


def is_noun(pos):
    return (pos or "").strip().lower().startswith(("noun", "plural noun"))


def spanish_article(spanish, pos):
    p = (pos or "").strip().lower()
    word = (spanish or "").strip().lower()
    if word in FIXED_ARTICLE:
        return FIXED_ARTICLE[word]
    plural = p.startswith("plural")
    if "(fx)" in p:
        return "el"
    if "(co)" in p:
        return "el/la"
    if "(f)" in p:
        return "las" if plural else "la"
    if "(m)" in p or "(ch)" in p:
        return "los" if plural else "el"
    return None


def with_article(spanish, pos):
    """'umbral' -> 'el umbral'; unchanged if it already has an article or isn't a noun.
    A feminine noun that takes el (stressed a-) says so on the Spanish side:
    'el arma · feminine'."""
    s = (spanish or "").strip()
    if not is_noun(pos) or not s or _HAS_ES.match(s):
        return s
    art = spanish_article(s, pos)
    if not art:
        return s
    note = " · feminine" if "(fx)" in (pos or "").lower() else ""
    return f"{art} {s}{note}"


def with_the(english, pos):
    """'threshold' -> 'the threshold'; unchanged if it already has an article."""
    e = (english or "").strip()
    if not is_noun(pos) or not e or _HAS_EN.match(e):
        return e
    return f"the {e}"


# Kept for older callers: every noun now shows its article
def needs_article(spanish, pos):
    return is_noun(pos) and with_article(spanish, pos) != (spanish or "").strip()
