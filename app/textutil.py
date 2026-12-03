"""Deterministic text helpers shared by the guards, the decomposer and the offline mock models.

WHY THIS FILE EXISTS
--------------------
Some facts can be read from a message with plain code (numbers, dates, product names). Reading them
WITHOUT a model gives the backend an independent opinion that it can hold the AI's answer against.
Nothing here calls an LLM, so the same input always produces the same output.
"""
from __future__ import annotations

import re

_UNITS = (r"kg|kgs|kilograms?|g|grams?|l|litres?|liters?|ml|millilitres?|boxes|box|cartons?|crates?|bags?|tins?|"
          r"bottles?|packs?|pcs|pc|pieces?|units?|nos|items?")

# A quantity is a number followed by a unit, e.g. "20 kg", "1,000 kg", "2.5 kg".
#   (?<![\w.,])   the number must not start in the middle of another one. Without this, "2.5 kg" was once
#                 read as "5 kg" and an order for the wrong amount was confirmed.
#   the comma alternative accepts both 1,000 and the Indian style 1,00,000
QTY_UNIT_RE = re.compile(rf"(?<![\w.,])(\d{{1,3}}(?:,\d{{2,3}})+(?:\.\d+)?|\d{{1,9}}(?:\.\d+)?)\s*({_UNITS})\b", re.I)
_RANGE_RE = re.compile(rf"(?<![\w.,-])\d+(?:\.\d+)?\s*(?:-|–|to)\s*\d+(?:\.\d+)?\s*(?:{_UNITS})\b", re.I)
_NEGATIVE_RE = re.compile(rf"(?:(?<=\s)|^)[-−]\s?\d+(?:\.\d+)?\s*(?:{_UNITS})\b", re.I)
_ZERO_RE = re.compile(rf"(?<![\w.,])0+(?:\.0+)?\s*(?:{_UNITS})\b", re.I)

DATE_RE = re.compile(
    r"\b(\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|"
    r"\d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*)\b", re.I)
PCT_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")
SKU_RE = re.compile(r"\b[A-Z]{2,10}-[A-Z0-9]+\b", re.I)
NUMBER_WORDS = ("one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
                "seventeen eighteen nineteen twenty thirty forty fifty sixty seventy eighty ninety hundred thousand "
                "dozen half couple ek teen char paanch chhe saat aath nau bees tees pachas sau").split()

UNIT_ALIASES = {
    "kgs": "kg", "kilogram": "kg", "kilograms": "kg", "gram": "g", "grams": "g",
    "l": "litre", "liter": "litre", "liters": "litre", "litres": "litre", "millilitre": "ml", "millilitres": "ml",
    "boxes": "box", "cartons": "carton", "crates": "crate", "bags": "bag", "tins": "tin", "bottles": "bottle",
    "packs": "pack", "pcs": "unit", "pc": "unit", "piece": "unit", "pieces": "unit", "units": "unit",
    "nos": "unit", "item": "unit", "items": "unit",
}


def canonical_unit(value: str | None) -> str:
    """Map everyday wording ("litres", "kgs") to the unit name used in the catalog."""
    v = (value or "unit").lower().strip()
    return UNIT_ALIASES.get(v, v)


def to_number(text: str) -> float:
    return float(text.replace(",", ""))


def quantities(text: str) -> list[tuple[float, str]]:
    """Every (number, canonical unit) written in the text, in order."""
    return [(to_number(n), canonical_unit(u)) for n, u in QTY_UNIT_RE.findall(text)]


def quantity_problems(text: str) -> list[str]:
    """Quantities that must never be rounded or guessed: fractions, ranges, negatives and zero."""
    out = [f"{m.group(0).strip()} is a range" for m in _RANGE_RE.finditer(text)]
    out += [f"{m.group(0).strip()} is negative" for m in _NEGATIVE_RE.finditer(text)]
    out += [f"{m.group(0).strip()} is zero" for m in _ZERO_RE.finditer(text)]
    out += [f"{m.group(0).strip()} is not a whole number" for m in QTY_UNIT_RE.finditer(text)
            if to_number(m.group(1)) % 1 != 0]
    return list(dict.fromkeys(out))


# ------------------------------------------------------------------ product mentions and clauses
# Adjectives that appear in product names but do not identify a product on their own.
_GENERIC = {"premium", "fresh", "frozen", "compostable", "takeaway", "cooking", "organic", "large", "small", "pack"}
# "deliver to 5 Oil Mill Road" names a street, not a product, so addresses are removed before matching.
_ADDRESS_RE = re.compile(r"\b(?:to|at|address(?: is|:)?)\s+(?:no\.?\s*)?\d+\w?\s+[^,;\n]*", re.I)


def _keywords(catalog: list[dict]) -> dict[str, set[str]]:
    """SKU -> words that identify only that product. A word shared by two products identifies neither."""
    words = {p["sku"]: {w for w in re.findall(r"[a-z]+", p["name"].lower()) if len(w) >= 3 and w not in _GENERIC}
             for p in catalog}
    return {sku: {w for w in ws if sum(w in other for other in words.values()) == 1} for sku, ws in words.items()}


def _word_pattern(word: str) -> str:
    stem = re.sub(r"(?<=o)es$|(?<=[a-z]{3})s$", "", word)  # tomatoes -> tomato, cups -> cup
    return rf"\b{re.escape(stem)}(?:e?s)?\b"


def find_products(text: str, catalog: list[dict]) -> list[str]:
    """SKUs the text mentions by code or by name, in order of first appearance."""
    searchable = _ADDRESS_RE.sub(" ", text)
    hits: dict[str, int] = {}
    for sku, words in _keywords(catalog).items():
        for pattern in [rf"\b{re.escape(sku)}\b", *map(_word_pattern, words)]:
            m = re.search(pattern, searchable, re.I)
            if m:
                hits[sku] = min(hits.get(sku, m.start()), m.start())
    return sorted(hits, key=hits.get)


_CLAUSE_RE = re.compile(r"[,;\n&]+|\band\b|\bplus\b|\balso\b|\baur\b|\.\s", re.I)


def clauses_by_product(text: str, catalog: list[dict]) -> tuple[dict[str, str], str]:
    """Split "20 kg rice, actually 10 kg, and 5 litres oil" into {rice: "20 kg rice actually 10 kg", oil: "..."}.

    Rule: a clause that names a product belongs to it; a clause that names none belongs to the product before it.
    Returns the mapping and the leading text that came before any product was named.
    """
    parts: dict[str, list[str]] = {}
    lead: list[str] = []
    current: str | None = None
    for clause in _CLAUSE_RE.split(re.sub(r"(?<=\d),(?=\d)", "", text)):  # keep 1,000 together
        found = find_products(clause, catalog)
        if found:
            current = found[0]
        (parts.setdefault(current, []) if current else lead).append(clause)
    return {k: " ".join(v) for k, v in parts.items()}, " ".join(lead)


# ------------------------------------------------------------------ questions about a product
ATTR_KEYWORDS = {
    "storage": ["storage", "store", "refrigerat", "frozen", "temperature"],
    "unit": ["what unit", "which unit", "per kg", "per litre", "per liter", "sold as", "sold by"],
    "category": ["category", "type of product"],
    "warranty": ["warranty", "guarantee"],
    "stock": ["in stock", "stock", "available", "availability"],
    "price": ["price", "cost", "how much", "rate"],
    "minimum": ["minimum", "min order", "moq"],
    "description": ["description", "feature", "spec", "details", "tell me about"],
}
UNKNOWN_ATTRS = ["weight", "colour", "color", "dimension", "size", "material", "battery", "power",
                 "delivery time", "shipping", "return policy", "brand", "origin", "expiry", "shelf life",
                 "allergen", "lead time", "supplier name", "calorie", "nutrition", "certif", "halal", "organic"]


def asked_attrs(text: str) -> tuple[list[str], list[str]]:
    """(catalog attributes asked about, attributes asked about that the catalog does not hold)."""
    low = text.lower()
    known = [a for a, kws in ATTR_KEYWORDS.items() if any(re.search(rf"\b{re.escape(k)}", low) for k in kws)]
    if re.search(r"\bfrozen\b", low) and not re.search(r"stor|temperature|refrigerat|keep", low) and "storage" in known:
        known.remove("storage")  # "frozen chicken" names a product; it is not a storage question
    unknown = [u for u in UNKNOWN_ATTRS if re.search(rf"\b{re.escape(u)}", low)]
    return known, unknown
