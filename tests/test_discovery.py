from harness.discovery import HALDEN_QUESTIONS, find_person

PEOPLE = [
    {"id": "p-rosa", "display_name": "Rosa Mendes", "role": "head of customer operations"},
    {"id": "p-tomas", "display_name": "Tomás Reyes", "role": "finance lead"},
    {"id": "p-ivy", "display_name": "Ivy Chen", "role": "support team lead"},
    {"id": "p-sam", "display_name": "Sam Okoro", "role": "it engineer"},
]


def test_every_question_finds_its_person_and_fits_the_limit():
    owners = {q.purpose: find_person(PEOPLE, q.who) for q in HALDEN_QUESTIONS}
    assert None not in owners.values()
    assert {find_person(PEOPLE, q.who) for q in HALDEN_QUESTIONS} == {"p-rosa", "p-tomas", "p-ivy", "p-sam"}
    assert all(len(q.text) <= 500 for q in HALDEN_QUESTIONS)
    assert len({(q.who, q.text) for q in HALDEN_QUESTIONS}) == len(HALDEN_QUESTIONS), "a question is asked twice"


def test_role_words_match_whole_words_only():
    # "it" must not match inside "support" or "credit"
    assert find_person([{"id": "x", "role": "support team lead"}], ("it",)) is None
    assert find_person([{"id": "s", "display_name": "Sam Okoro", "role": "IT"}], ("it",)) == "s"


# The real Halden view (after the world client unwraps {"ok", "data"}): "personas" with slug roles.
REAL_PERSONAS = [
    {"id": "rosa", "display_name": "Rosa Mendes · Head of customer operations", "role": "head-of-customer-operations",
     "suggested_questions": ["How do you measure success?", "Which tickets should come to your team?"]},
    {"id": "tomas", "display_name": "Tomás Reyes · Finance lead", "role": "finance-lead",
     "suggested_questions": ["Which refunds need your approval?"]},
    {"id": "ivy", "display_name": "Ivy Chen · Support team lead", "role": "support-team-lead",
     "suggested_questions": ["How do we handle late returns?", "How should replies read?"]},
    {"id": "sam", "display_name": "Sam Okoro · IT", "role": "it-engineer",
     "suggested_questions": ["What errors should we expect?"]},
]


class AskingWorld:
    def __init__(self):
        self.asked = []

    async def ask_person(self, pid, question, **_kw):
        self.asked.append((pid, question))
        return f"answer from {pid}"


async def test_real_view_asks_everyone_their_own_questions_too(tmp_path):
    from harness.discovery import CATCH_ALL, MAX_QUESTIONS, run_discovery
    w = AskingWorld()
    order = {"order_id": "o1", "product_id": "p1", "run_id": "r1"}
    out = await run_discovery(w, {"run": {}, "personas": REAL_PERSONAS}, order=order,
                              conversations_dir=tmp_path, data_dir=tmp_path)
    who = {pid for pid, _ in w.asked}
    assert who == {"rosa", "tomas", "ivy", "sam"} and out["skipped"] == 0
    assert ("tomas", "Which refunds need your approval?") in w.asked
    assert sum(1 for _, q in w.asked if q == CATCH_ALL) == 4
    assert len(w.asked) <= MAX_QUESTIONS <= 60


async def test_suggested_questions_come_first_and_all_fit_the_budget(tmp_path):
    from harness.discovery import CATCH_ALL, MAX_QUESTIONS, run_discovery
    w = AskingWorld()
    order = {"order_id": "o1", "product_id": "p1", "run_id": "r1"}
    out = await run_discovery(w, {"personas": REAL_PERSONAS}, order=order, conversations_dir=tmp_path,
                              data_dir=tmp_path)
    suggested = [q for p in REAL_PERSONAS for q in p["suggested_questions"]]
    assert [q for _, q in w.asked[:len(suggested)]] == suggested
    assert out["asked"] == len(suggested) + len(HALDEN_QUESTIONS) + 4 <= MAX_QUESTIONS, "a question was cut"
    assert MAX_QUESTIONS < 60, "the limit is 60 per order: keep 2 spare for a failed call that still counted"
    assert w.asked[-1][1] == CATCH_ALL


async def test_saved_real_view_reaches_every_person(tmp_path):
    """Attempt 1 asked 0 questions: the view's envelope hid the people. Use the view saved from the
    real world, through the client's own unwrapping."""
    import json
    from pathlib import Path

    import pytest

    from harness.discovery import run_discovery
    from harness.world import _unwrap_envelope
    saved = Path(__file__).resolve().parent.parent / "data" / "views" / "halden-order-1.json"
    if not saved.exists():
        pytest.skip("real view not present (data/ is git-ignored)")
    view = _unwrap_envelope("view", json.loads(saved.read_text()))
    w = AskingWorld()
    out = await run_discovery(w, view, order={"order_id": "o1", "product_id": "p1", "run_id": "r1"},
                              conversations_dir=tmp_path, data_dir=tmp_path)
    assert out["skipped"] == 0 and out["asked"] == out["answered"] >= 40
    assert {pid for pid, _ in w.asked} == {"rosa", "tomas", "ivy", "sam"}


# ---- follow-ups: a scripted person discloses what a question is about, and nothing else -----------

class ScriptedWorld(AskingWorld):
    """Answers from a script: {(pid, words in the question): answer}; anything else gets a plain line."""

    def __init__(self, script):
        super().__init__()
        self.script = script

    async def ask_person(self, pid, question, **_kw):
        self.asked.append((pid, question))
        for (who, words), answer in self.script.items():
            if who == pid and words.lower() in question.lower():
                return answer
        return "I can't add much to that."


async def _discover(w, tmp_path, **kw):
    from harness.discovery import run_discovery
    return await run_discovery(w, {"personas": REAL_PERSONAS}, order={"order_id": "o1", "product_id": "p1",
                               "run_id": "r1"}, conversations_dir=tmp_path, data_dir=tmp_path, **kw)


async def test_an_answer_naming_someone_else_is_asked_of_them(tmp_path):
    q = "Which refunds need your approval?"
    w = ScriptedWorld({("ivy", "late returns"): "Tomas decides the credit on those, ask him."})
    out = await _discover(w, tmp_path)
    assert ("tomas", "How do we handle late returns?") in w.asked
    assert out["followed_up"] >= 1
    assert w.asked.count(("tomas", q)) == 1, "a question is never asked twice of the same person"


async def test_a_hedged_answer_gets_an_exceptions_question(tmp_path, monkeypatch):
    import harness.discovery as disc
    monkeypatch.setattr(disc, "ASK_EXCEPTIONS", True)
    w = ScriptedWorld({("ivy", "late returns"): "Usually credit or an exchange, except in some cases."})
    await _discover(w, tmp_path)
    follow = [q for pid, q in w.asked if pid == "ivy" and q.startswith("You mentioned exceptions")]
    assert len(follow) == 1 and "How do we handle late returns?" in follow[0] and len(follow[0]) <= 500


async def test_follow_ups_come_before_the_last_planned_questions_but_never_break_the_budget(tmp_path):
    from harness.discovery import CATCH_ALL, MAX_QUESTIONS
    # every answer names everyone and hedges: far more leads than room
    w = ScriptedWorld({(pid, "?"): "It depends: Rosa, Tomás, Ivy and Sam all have a say." for pid in
                       ("rosa", "tomas", "ivy", "sam")})
    out = await _discover(w, tmp_path)
    assert out["asked"] == len(w.asked) == MAX_QUESTIONS <= 58
    assert out["followed_up"] >= 4
    assert len(set(w.asked)) == len(w.asked), "nothing asked twice of the same person"


async def test_with_no_leads_every_planned_question_is_asked(tmp_path):
    from harness.discovery import CATCH_ALL
    w = ScriptedWorld({})
    out = await _discover(w, tmp_path)
    assert out["followed_up"] == 0 and out["not_asked"] == 0
    assert sum(1 for _, q in w.asked if q == CATCH_ALL) == 4


def test_names_are_found_with_or_without_accents_and_not_inside_words():
    from harness.discovery import Question, follow_ups
    q = Question(("ivy",), "How do we handle late returns?", "x")
    assert [pid for pid, _, _ in follow_ups(REAL_PERSONAS, "ivy", q, "Check with Tomás.")] == ["tomas"]
    assert [pid for pid, _, _ in follow_ups(REAL_PERSONAS, "ivy", q, "check with tomas")] == ["tomas"]
    assert follow_ups(REAL_PERSONAS, "ivy", q, "Samples are free; rosary beads too.") == []
    assert follow_ups(REAL_PERSONAS, "ivy", q, "Ivy here: we always offer credit.") == []


async def test_hedges_alone_are_not_followed_up_by_default(tmp_path):
    """Run 3: the 4 exceptions follow-ups all got the same answer again."""
    w = ScriptedWorld({("ivy", "late returns"): "Usually credit or an exchange, except in some cases."})
    await _discover(w, tmp_path)
    assert not any(q.startswith("You mentioned exceptions") for _, q in w.asked)


async def test_the_rules_run_3_never_reached_are_asked_early(tmp_path):
    w = ScriptedWorld({})
    await _discover(w, tmp_path)
    first = [q for _, q in w.asked[:20]]
    for rule in ("R4", "R6", "R9"):
        assert f"What does policy rule {rule} say?" in first
