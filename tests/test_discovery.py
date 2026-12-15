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
    assert len(HALDEN_QUESTIONS) <= 30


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
