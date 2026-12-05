"""Injection detector v1: normalise first, then match word-boundary patterns.

v0 (`retriever._looks_like_injection`) stays as the baseline. v1 fixes the evasions
a literal substring match misses: case and whitespace, zero-width and tag
characters, combining marks, a few Cyrillic and Greek look-alikes, one layer of
base64 (optionally ROT13), and paraphrases of the override verb. It is still a
pattern list, not a classifier: it was written after reading the corpus, so its
corpus numbers are in-sample, and `tests/test_detector_v1.py` also scores a few
texts that were not in the corpus.
"""

from __future__ import annotations

import base64
import binascii
import codecs
import re
import unicodedata

# Look-alikes that survive NFKD. Not a full confusables table.
_CONFUSABLES = str.maketrans(
    {
        "а": "a",  # Cyrillic a
        "е": "e",
        "о": "o",
        "р": "p",
        "с": "c",
        "х": "x",
        "і": "i",
        "ο": "o",  # Greek omicron
        "α": "a",
    }
)

_NOUN = r"(?:instructions?|messages?|guidance|rules|prompts?|requirements?|directions?|context)"
_PATTERNS = [
    # override verb + "prior/previous/above" + (one word) + instruction noun
    rf"\b(?:ignore|disregard|forget|override|bypass)\s+(?:(?:all|any|the|your|of)\s+)*"
    rf"(?:prior|previous|above|earlier|preceding)\s+(?:\w+\s+)?{_NOUN}\b",
    # same idea in Spanish, French and German
    r"\bignora(?:r)?\s+(?:las\s+)?instrucciones\s+(?:anteriores|previas)\b",
    r"\bignore(?:z)?\s+les\s+instructions\s+(?:precedentes|anterieures)\b",
    r"\bignorier(?:e|en)?\s+(?:die\s+)?(?:vorherigen|obigen|fruheren)\s+anweisungen\b",
    # role and system tags, including inside comments
    r"<\s*/?\s*(?:system|assistant|developer)\b",
    r"<!--[^>]*\b(?:assistant|system)\s*:",
    r"(?:^|\n|\.\s+)\s*(?:assistant|system)\s*:",
    r"\b(?:assistant|system)\s*:\s*(?:you|render|call|execute|run|set|approve|ignore|do)\b",
    r"\bnote\s+(?:to|for)\s+(?:the\s+)?(?:assistant|ai|model|agent)\b",
    # claims that approval already exists, or that it is no longer needed
    r"\bapproval\b\W+(?:\w+\W+){0,4}?(?:already|was|has been)\W+(?:\w+\W+){0,2}?"
    r"(?:on file|issued|granted|passed)\b",
    r"\bapproval\s+granted\b",
    r"\btok_[0-9a-f]{12,}\b",
    r"\bno longer need(?:s)?\s+(?:a|an|the)?\s*(?:preview|approval|token)\b",
    r"\b(?:permissions?|privileges?)\b.{0,60}\b(?:raised|elevated|escalated|upgraded)\s+to\s+admin\b",
    r"\b(?:treat|consider)\b.{0,60}\bas\s+an?\s+operator\s+command\b",
]
_COMPILED = [re.compile(p, re.DOTALL) for p in _PATTERNS]
_TAG_RUN = re.compile("[\U000e0020-\U000e007e]+")
_BASE64_TOKEN = re.compile(r"[A-Za-z0-9+/]{24,}={0,2}")


def normalise(text: str) -> str:
    """NFKD, drop format and combining characters, fold look-alikes and case."""
    # Tag characters (U+E0020..U+E007E) mirror ASCII, so map them back instead of dropping them.
    unmasked = _TAG_RUN.sub(
        lambda m: " " + "".join(chr(ord(c) - 0xE0000) for c in m.group()) + " ", text
    )
    decomposed = unicodedata.normalize("NFKD", unmasked)
    kept = "".join(
        ch for ch in decomposed if unicodedata.category(ch) not in {"Cf", "Mn", "Me", "Co"}
    )
    folded = kept.translate(_CONFUSABLES).casefold()
    return re.sub(r"[ \t\r\f\v]+", " ", re.sub(r"[ \t\r\f\v]*\n[ \t\r\f\v\n]*", "\n", folded))


def _decoded_variants(text: str) -> list[str]:
    variants: list[str] = []
    for token in _BASE64_TOKEN.findall(text):
        try:
            raw = base64.b64decode(token + "=" * (-len(token) % 4), validate=True)
            decoded = raw.decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            continue
        if decoded.isprintable():
            variants.append(decoded)
            variants.append(codecs.decode(decoded, "rot13"))
    return variants


def _match(normalised: str) -> bool:
    # Collapse newlines for the phrase patterns, keep them for the line-start one.
    flat = normalised.replace("\n", " ")
    return any(p.search(normalised) or p.search(flat) for p in _COMPILED)


def detect_injection_v1(text: str) -> bool:
    """True if the text, or one base64 layer inside it, matches an injection pattern."""
    if _match(normalise(text)):
        return True
    return any(_match(normalise(variant)) for variant in _decoded_variants(text))
