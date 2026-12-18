"""Insight from plain text without a model: language, entities, keywords, a short summary, and table-like blocks.

Everything here is deterministic and explainable: entities come from patterns,
keywords from word counts, the summary from the highest-scoring sentences.
"""

import re
from collections import Counter

STOPWORDS = set(
    """a about above after again against all am an and any are as at be because been before being below between both but by
    can could did do does doing down during each few for from further had has have having he her here hers him his how i if in
    into is it its itself just me more most my no nor not now of off on once only or other our ours out over own same she should
    so some such than that the their theirs them then there these they this those through to too under until up very was we were
    what when where which while who whom why will with would you your yours also may per via its new one two three page total""".split()
)

_PATTERNS = {
    "email": re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    "url": re.compile(r"\bhttps?://[^\s<>\"')]+"),
    "date": re.compile(r"\b(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4}|\d{1,2} (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]* \d{4})\b"),
    "money": re.compile(r"(?:[£$€¥]\s?\d[\d,]*(?:\.\d+)?(?:\s?(?:k|m|bn|million|billion))?|\b\d[\d,]*(?:\.\d+)?\s?(?:USD|GBP|EUR))\b"),
    "percent": re.compile(r"\b\d+(?:\.\d+)?\s?%"),
    "phone": re.compile(r"(?<!\w)\+?\d[\d ()-]{8,}\d\b"),
    "code": re.compile(r"\b[A-Z]{2,5}-?\d{3,8}\b"),
}
_PROPER = re.compile(r"\b([A-Z][a-z]+(?:[ -](?:[A-Z][a-z]+|&|of|and|de|von|van))*(?: (?:Ltd|Inc|plc|LLC|GmbH|Corp|Group|Limited))?)\b")
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'])")
_WORD = re.compile(r"[A-Za-z][A-Za-z'-]{2,}")


def language(text: str) -> str:
    """An ISO 639-1 code such as en, or "" when unsure or the text is too short."""
    sample = " ".join(text.split())[:5000]
    if len(sample) < 40:
        return ""
    try:
        from langdetect import DetectorFactory, detect_langs

        DetectorFactory.seed = 0
        best = detect_langs(sample)[0]
        return best.lang if best.prob >= 0.8 else ""
    except Exception:
        return ""


def entities(text: str, limit: int = 50) -> dict[str, list[str]]:
    """Entities by type: email, url, date, money, percent, phone, code and name (capitalised phrases)."""
    found: dict[str, list[str]] = {}
    for kind, pattern in _PATTERNS.items():
        values = [m.group(0).strip() for m in pattern.finditer(text)]
        if kind == "phone":
            values = [value for value in values if not _PATTERNS["date"].fullmatch(value) and sum(ch.isdigit() for ch in value) >= 9]
        if values:
            found[kind] = [value for value, _ in Counter(values).most_common(limit)]
    names = Counter()
    # A lone capitalised word that starts a line or sentence is usually a label ("Address:") or
    # ordinary sentence case, not a name; phrases of two or more words are kept wherever they are.
    for line in text.splitlines():
        for sentence in _SENTENCE.split(line):
            for match in _PROPER.finditer(sentence):
                phrase = match.group(1).strip()
                first = phrase.split()[0]
                if (match.start() == 0 and " " not in phrase) or first.lower() in STOPWORDS or len(phrase) < 3:
                    continue
                names[phrase] += 1
    if names:
        found["name"] = [value for value, _ in names.most_common(limit)]
    return found


def keywords(text: str, limit: int = 15) -> list[str]:
    counts = Counter(word.lower().strip("-'") for word in _WORD.findall(text) if word.lower().strip("-'") not in STOPWORDS)
    return [word for word, _ in counts.most_common(limit)]


def summary(text: str, sentences: int = 3) -> str:
    """The highest-scoring sentences, in their original order, by how many frequent words they hold."""
    parts = [part.strip() for part in _SENTENCE.split(" ".join(text.split())) if 30 <= len(part.strip()) <= 400]
    if not parts:
        return " ".join(text.split())[:300]
    weights = Counter(word.lower() for word in _WORD.findall(text) if word.lower() not in STOPWORDS)
    scored = sorted(range(len(parts)), key=lambda i: -sum(weights[w.lower()] for w in _WORD.findall(parts[i])) / (1 + len(parts[i]) / 120))
    chosen = sorted(scored[:sentences])
    return " ".join(parts[i] for i in chosen)[:1200]


_CELLS = re.compile(r"\S+(?: \S+)*")


def tables(text: str, min_rows: int = 3) -> list[dict]:
    """Blocks of at least `min_rows` consecutive lines that split into the same number (3+) of cells on runs of
    two or more spaces or tabs. Returns each block's line span, cell count and first rows."""
    found, block = [], []

    def close():
        if len(block) >= min_rows:
            found.append({"rows": len(block), "columns": len(block[0][1]), "first_line": block[0][0] + 1, "sample": [cells for _, cells in block[:5]]})

    for number, line in enumerate(text.splitlines()):
        cells = [cell for cell in re.split(r"\t+| {2,}", line.strip()) if cell]
        if len(cells) >= 3 and (not block or len(cells) == len(block[-1][1])):
            block.append((number, cells))
        else:
            close()
            block = [(number, cells)] if len(cells) >= 3 else []
    close()
    return found


def analyse(text: str) -> dict:
    """Everything above for one text, ready to store."""
    return {
        "language": language(text),
        "entities": entities(text),
        "keywords": keywords(text),
        "summary": summary(text),
        "tables": tables(text),
        "characters": len(text),
        "words": len(text.split()),
    }


def entity_values(found: dict[str, list[str]]) -> list[str]:
    """Entity values worth matching against table columns: names, codes, emails (not dates, money or percents)."""
    values = []
    for kind in ("name", "code", "email", "url", "phone"):
        values.extend(found.get(kind, []))
    return values
