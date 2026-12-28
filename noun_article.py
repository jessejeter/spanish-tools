"""Which nouns show their article (el/la) on the card: the ones whose gender an
upper-intermediate learner can't tell from the ending.

Shown with the article:
- nouns ending in -e, except reliable suffixes (-umbre feminine, -aje masculine)
- nouns ending in a consonant, except reliable suffixes (-ción/-sión/-dad/-tad/-tud/
  -ez/-itis/-sis feminine; -or/-ón masculine) and plurals in -os/-as
- exceptions to the -o/-a pattern (la mano, el mapa, el problema)
Not shown: regular -o masculine / -a feminine nouns, reliable suffixes, people nouns
whose gender follows the person (no single gender in the part of speech).
"""

import re

FEM_SUFFIXES = ("ción", "sión", "dad", "tad", "tud", "umbre", "ez", "eza", "itis", "sis")
MASC_SUFFIXES = ("aje", "or", "ón")


def gender_of(pos):
    pos = (pos or "").lower()
    if "(m)" in pos and "(f)" not in pos:
        return "M"
    if "(f)" in pos and "(m)" not in pos:
        return "F"
    return None


def head_word(spanish):
    """The noun itself: drop a leading article and anything after the first word."""
    w = re.sub(r"^(el|la|los|las)\s+", "", (spanish or "").strip().lower())
    return w.split()[0] if w else ""


def needs_article(spanish, pos):
    g = gender_of(pos)
    if not g or not (pos or "").lower().lstrip().startswith(("noun", "plural noun")):
        return False
    w = head_word(spanish)
    if not w or re.match(r"^(el|la|los|las)\s", (spanish or "").strip().lower()):
        return False  # already shows its article
    if w.endswith(("os", "as")):
        return False
    if w.endswith("o"):
        return g == "F"
    if w.endswith("a"):
        return g == "M" and not w.endswith(("eza",))
    if g == "F" and w.endswith(FEM_SUFFIXES):
        return False
    if g == "M" and w.endswith(MASC_SUFFIXES):
        return False
    return True


def with_article(spanish, pos):
    """'umbral' -> 'el umbral'; plural nouns get los/las."""
    plural = (pos or "").lower().startswith("plural")
    art = {("M", False): "el", ("F", False): "la", ("M", True): "los", ("F", True): "las"}[(gender_of(pos), plural)]
    return f"{art} {spanish.strip()}"
