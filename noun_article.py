"""Articles on noun cards (agreed Dec 29 2026): every noun shows its article in both
languages, so the learner always produces it: el umbral / the threshold, la mesa / the
table, los modales / the manners.

Spanish article from the part of speech:
- noun (M) -> el, noun (F) -> la; plural noun (M/F) -> los/las
- noun (FX): feminine with a stressed a- -> el (el agua, el aula, el arma)
- noun (CH): person nouns that change form by gender -> both forms:
  el despistado / la despistada (one that doesn't change: el/la baterista · either gender)
- noun (CO): one form for both genders -> el/la albañil · either gender
A few common-gender entries in the sheet are really one gender; FIXED_ARTICLE overrides.
"""

import re

FIXED_ARTICLE = {"coliflor": "la", "portátil": "el"}
# Tagged one-form in the sheet but they do change: show both forms
CHANGES_FORM = {"gruñón"}
# Person nouns SpanishDict tags with one gender that have a form for the other
BOTH_FORMS = {"alcalde": "el alcalde / la alcaldesa", "nieto": "el nieto / la nieta",
              "sacerdote": "el sacerdote / la sacerdotisa", "azafata": "la azafata / el azafato",
              "sicario": "el sicario / la sicaria"}
_HAS_ES = re.compile(r"^(el|la|los|las|el/la|lo)\s", re.I)
_HAS_ES_ART = _HAS_ES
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


_ACCENT = str.maketrans("áéíóú", "aeiou")


def feminine_form(word):
    """Feminine of a person noun's first word: despistado -> despistada, asesor ->
    asesora, anfitrión -> anfitriona, alemán -> alemana; None if it doesn't change."""
    first, _, rest = word.partition(" ")
    tail = (" " + rest) if rest else ""
    if first.endswith("o"):
        return first[:-1] + "a" + tail
    if first.endswith("or"):
        return first + "a" + tail
    if re.search(r"[áéó]n$", first):
        return first[:-2] + first[-2].translate(_ACCENT) + "na" + tail
    if first.endswith("és"):
        return first[:-2] + "esa" + tail
    return None


def with_article(spanish, pos):
    """'umbral' -> 'el umbral'; unchanged if it already has an article or isn't a noun.
    A feminine noun that takes el (stressed a-) says so on the Spanish side:
    'el arma · feminine'."""
    s = (spanish or "").strip()
    if not is_noun(pos) or not s or _HAS_ES.match(s):
        return s
    if s.lower() in BOTH_FORMS:
        return BOTH_FORMS[s.lower()]
    art = spanish_article(s, pos)
    if not art:
        return s
    p = (pos or "").lower()
    if "(ch)" in p or s.lower() in CHANGES_FORM:  # person noun that changes form: show both
        fem = feminine_form(s)
        return f"el {s} / la {fem}" if fem else f"el/la {s} · either gender"
    if art == "el/la":
        return f"el/la {s} · either gender"
    note = " · feminine" if "(fx)" in p else ""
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
