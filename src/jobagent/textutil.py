import re

_THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
_PUNCTUATION = re.compile(r"[^\w+#]|_")


def drop_thousands(text: str) -> str:
    """`1,000` -> `1000`."""
    return _THOUSANDS.sub("", text)


def normalize(text: str) -> str:
    """Lowercase words separated by single spaces; `&` is "and", `+` and `#` are kept."""
    text = drop_thousands(text.lower().replace("&", " and "))
    return " ".join(_PUNCTUATION.sub(" ", text).split())


def mentions(text: str, term: str) -> bool:
    """True if `term` appears in `text` as a whole word or phrase (see `normalize`)."""
    term = normalize(term)
    return bool(term) and f" {term} " in f" {normalize(text)} "
