import re


def _squash(text: str) -> str:
    return " ".join(text.lower().split())


def mentions(text: str, term: str) -> bool:
    """True if `term` appears in `text` as a whole word or phrase (case and spacing ignored)."""
    term = _squash(term)
    if not term:
        return False
    return re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", _squash(text)) is not None
