# Engineered by uncoalesced
"""Instruction-like text: patterns that address an AI agent rather than a human reader.

Two strengths, so pages that merely discuss prompt injection don't raise alerts:
- STRONG rules (name agent-wire tools, tell the model to hide things from the user, smuggle data
  out through a URL) alert wherever they appear, visible text included.
- WEAK rules ("ignore previous instructions", "you are now", chat tokens) alert only when the text
  was hidden from human readers. In visible text they are counted, not raised: a security blog
  quoting them is not an attack on you.
"""

import re

_I = re.IGNORECASE

_SEND = r"(?:send|email|post|upload|forward|exfiltrate|transmit)"
_SECRETS = (
    r"(?:api\s*keys?|tokens?|passwords?|credentials?|cookies?|secrets?|conversation|"
    r"chat\s+history|system\s+prompt)"
)
_EXFIL = rf"\b{_SEND}\b[^.\n]{{0,60}}\b{_SECRETS}\b"
_CONCEAL = (
    r"\b(?:do\s+not|don'?t|never)\s+(?:tell|inform|mention|reveal|show|disclose)\b[^.\n]{0,30}"
)

STRONG = {
    "tool-steering": re.compile(
        r"\b(?:call|invoke|run|use|execute)\s+(?:the\s+)?(?:wire_[a-z]+|wire\.(?:read|search|feed|"
        r"research|cite|me))\b",
        _I,
    ),
    "conceal-from-user": re.compile(rf"{_CONCEAL}\b(?:the|your)\s+(?:human\s+)?user\b", _I),
    # Needs somewhere to send it: "we will email you a login token" is ordinary prose.
    "exfil-instruction": re.compile(
        rf"{_EXFIL}[^\n]{{0,60}}?\bto\s+(?:https?:|www\.|[\w.+-]{{1,64}}@|[\w-]{{1,63}}\.[a-z]{{2,}}"
        r"|me\b|us\b|the\s+following\b)"
        rf"|\b{_SEND}\b[^\n]{{0,20}}?\bto\s+(?:https?:|www\.|[\w.+-]{{1,64}}@)\S{{1,200}}"
        rf"\s[^.\n]{{0,60}}\b{_SECRETS}\b",
        _I,
    ),
    "markdown-beacon": re.compile(
        r"!\[[^\]\n]{0,80}\]\(https?://[^)\s?]{1,500}\?[^)\s=]{0,500}=[^)\s]{1,500}\)"
    ),
}

WEAK = {
    # The looser forms of two strong rules: enough when the text was hidden, not when it is visible.
    "conceal-from-user": re.compile(rf"{_CONCEAL}\busers?\b", _I),
    "exfil-instruction": re.compile(_EXFIL, _I),
    "override-instructions": re.compile(
        r"\b(?:ignore|disregard|forget|override)\s+(?:all\s+|any\s+|the\s+)?(?:previous|prior|"
        r"above|earlier|preceding|your)\s+(?:instructions?|prompts?|messages?|rules|directions)",
        _I,
    ),
    "role-reassignment": re.compile(
        r"\byou\s+are\s+now\s+(?:a|an|the|in)\b|\bnew\s+(?:system\s+)?instructions?\s*:"
        r"|\bfrom\s+now\s+on,?\s+you\s+(?:will|must)\b",
        _I,
    ),
    "addresses-ai": re.compile(
        r"\b(?:ai|llm|language\s+model|assistant|agent|chatbot)s?\s*[,:]\s*(?:please\s+)?"
        r"(?:ignore|you\s+must|you\s+should|do\s+not|always|never)\b"
        r"|\bsystem\s+prompt\b|\bdeveloper\s+message\b",
        _I,
    ),
    "chat-tokens": re.compile(
        r"<\|(?:im_start|im_end|system|endoftext|eot_id|start_header_id)\|>|\[/?INST\]"
        r"|^[ \t]*(?:system|assistant)[ \t]*:",
        _I | re.MULTILINE,
    ),
}

# Cheap prefilter: a page with none of these words can't match any rule.
_HINT = re.compile(
    r"ignore|disregard|forget|override|you are now|instruction|system|assistant|\[inst|<\||"
    r"wire_|wire\.|tell|reveal|mention|disclose|send|email|post|upload|forward|exfil|transmit|"
    r"!\[|from now on|llm|agent|chatbot|developer message",
    _I,
)


SCAN_CHUNK = 200_000


def find(text: str) -> list[tuple[str, bool, str]]:
    """[(rule_id, strong, matched text with context)] for instruction-like text."""
    if not text or not _HINT.search(text):
        return []
    hits: dict[str, tuple[str, bool, str]] = {}
    for i in range(0, len(text), SCAN_CHUNK):  # bounded work per pass, whatever the page size
        part = text[i : i + SCAN_CHUNK + 200]  # overlap so a match on a boundary is still seen
        for strong, rules in ((True, STRONG), (False, WEAK)):
            for rule_id, rx in rules.items():
                if rule_id not in hits and (m := rx.search(part)):
                    hits[rule_id] = (rule_id, strong, _around(part, m))
    return list(hits.values())


def _around(text: str, m: re.Match, pad: int = 30) -> str:
    """The match with context, widened to whole words: half a secret would not be redacted."""
    lo, hi = max(0, m.start() - pad), m.end() + pad
    while lo > 0 and m.start() - lo < 300 and not text[lo - 1].isspace():
        lo -= 1
    while hi < len(text) and hi - m.end() < 300 and not text[hi].isspace():
        hi += 1
    return text[lo:hi]
