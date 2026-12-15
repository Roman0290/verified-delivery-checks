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
