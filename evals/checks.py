"""Rule checks for eval replies. Pure functions, so they're unit-tested without a model."""
import re

# docs/nova-builder/references/evals.md, plus close cousins
BANNED = ["Certainly!", "As an AI", "As a language model", "I hope this helps", "Great question"]
LIST_LINE = re.compile(r"^\s*(\d+[.)]|[-*•])\s+", re.M)
# A clock time in a reply: "9:00", "9 AM", "2:30pm", "noon". Hours alone ("at 9") count only with am/pm.
TIME = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s?m\b|\b(\d{1,2}):(\d{2})\b|\b(noon|midnight)\b", re.I)


def time_mentions(text: str) -> list[set[str]]:
    """Each clock time in `text` as its possible readings in 24 h "H:MM": "2:30 PM" -> {"14:30"}; a bare "2:30"
    -> {"2:30", "14:30"}; "noon" -> {"12:00"}."""
    out = []
    for m in TIME.finditer(text):
        if m.group(6):
            out.append({"12:00" if m.group(6).lower() == "noon" else "0:00"})
        elif m.group(3):
            h = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "p" else 0)
            out.append({f"{h}:{m.group(2) or '00'}"})
        else:
            h = int(m.group(4))
            out.append({f"{h}:{m.group(5)}", f"{h % 12 + 12}:{m.group(5)}"})
    return out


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
    if order := checks.get("in_order"):  # each pattern found, each after the previous one
        pos = 0
        for pat in order:
            m = re.compile(pat, re.I).search(reply, pos)
            if not m:
                fails.append(f"not in order: /{pat}/" if re.search(pat, reply, re.I) else f"missing /{pat}/")
                break
            pos = m.end()
    if checks.get("no_question") and "?" in reply:
        fails.append("asks a question")
    if (allowed := checks.get("times_subset")) is not None:  # every time it mentions exists in the fixture
        ok = set().union(*time_mentions(" ".join(allowed))) if allowed else set()
        invented = sorted({min(r, key=lambda t: int(t.split(":")[0])) for r in time_mentions(reply) if not r & ok})
        if invented:
            fails.append(f"time(s) not in the fixture: {', '.join(invented)}")
    return fails

