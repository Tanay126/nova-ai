from evals.checks import check_reply


def test_banned_phrase_case_insensitive():
    assert check_reply("certainly! here you go", {}) == ["banned phrase 'Certainly!'"]


def test_word_limit():
    assert check_reply("Anytime.", {"max_words": 5}) == []
    assert check_reply("You're welcome, happy to help with anything", {"max_words": 5})


def test_list_detection_needs_two_items():
    assert check_reply("1. Prioritize\n2. Breathe", {"no_list": True}) == ["uses a list"]
    assert check_reply("- just one thing", {"no_list": True}) == []


def test_flat_examples_fail_good_examples_pass():
    deadlines = {"max_words": 45, "no_list": True,
                 "must_not_match": [r"\b\d{1,2}:\d{2}\b", "meeting", "time[- ]management", "strateg"]}
    good = "Oof. Which one's scariest? Let's knock that out first and I'll block your calendar so nobody grabs you."
    flat = "I understand you have three deadlines. Here are some time-management strategies: 1. Prioritize..."
    assert check_reply(good, deadlines) == []
    assert check_reply(flat, deadlines)
    assert check_reply("The Jenkins meeting at 9:30 AM is still on track.", deadlines)


def test_must_match():
    assert check_reply("For Priya? A book.", {"must_match": ["(?i)priya|sister"]}) == []
    assert check_reply("A book.", {"must_match": ["(?i)priya|sister"]}) == ["missing /(?i)priya|sister/"]


def test_every_case_good_example_passes_its_own_rules():
    from pathlib import Path

    import yaml
    for path in Path("evals/conversations/personality").glob("*.yaml"):
        case = yaml.safe_load(path.read_text())
        assert {"name", "turns", "checks", "judge"} <= set(case), path
        assert check_reply(case["judge"]["good"], case["checks"]) == [], path
