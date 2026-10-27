"""Rule checks for eval replies. Pure functions, so they're unit-tested without a model."""
import re

# docs/nova-builder/references/evals.md, plus close cousins
BANNED = ["Certainly!", "As an AI", "As a language model", "I hope this helps", "Great question"]
LIST_LINE = re.compile(r"^\s*(\d+[.)]|[-*•])\s+", re.M)


def word_count(text: str) -> int:
    return len(text.split())


def check_reply(reply: str, checks: dict) -> list[str]:
    """Return a list of failure messages (empty means pass)."""
    fails = []
    for phrase in BANNED:
        if phrase.lower() in reply.lower():
            fails.append(f"banned phrase {phrase!r}")
    limit = checks.get("max_words") or checks.get("max_words_each")
    if limit and word_count(reply) > limit:
        fails.append(f"{word_count(reply)} words > {limit}")
    if checks.get("no_list") and len(LIST_LINE.findall(reply)) >= 2:
        fails.append("uses a list")
    for pat in checks.get("must_not_match", []):
        if m := re.search(pat, reply, re.I):
            fails.append(f"matched forbidden /{pat}/ ({m.group(0)!r})")
    for pat in checks.get("must_match", []):
        if not re.search(pat, reply, re.I):
            fails.append(f"missing /{pat}/")
    return fails
