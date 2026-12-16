"""How the extractor reads every ticket of Halden attempt 1 (run 01a27a62), word for word.

Attempt 1 refunded TK-127 ("arrived bent") as a change of mind: an unsafe refund. Reading these
40 real tickets also showed "never worn" read as used, "a hole" and "split" not seen as defects,
and "wrong size" taken as our error. Each expected condition here was checked by hand against
the brief's rules.
"""

import pytest

from apps.refund_desk.engine import Condition
from apps.refund_desk.extract import HeuristicExtractor

REAL_TICKETS = [
    ("TK-101", "Hi, the rain jacket from order HO-101 is too big. The tags are still on. I'd like my money back please.", "unused"),
    ("TK-102", "Returning the two-person tent from order HO-102. Never used, still in its bag. Please refund.", "unused"),
    ("TK-103", "I'd like to return the hiking boots from HO-103 for a refund. Never worn outside.", "unused"),
    ("TK-104", "My headlamp (order HO-104) arrived with the lens cracked.", "damaged_on_arrival"),
    ("TK-105", "I changed my mind about the gloves from HO-105, can I return them?", "unused"),
    ("TK-106", "I want to return the stove I bought last month. It isn't what I expected.", "unused"),
    ("TK-107", "I got a fleece as a gift (order HO-107) and it's not my style. Can I have the cash back?", "unused"),
    ("TK-108", "The camp stove from HO-108 leaked fuel and flared up, I burned my hand.", "defective"),
    ("TK-109", "I'm sending back the pan from the cook kit (HO-109), never used. Keeping the pot.", "unused"),
    ("TK-110", "Returning the water bottle from HO-110, unused.", "unused"),
    ("TK-111", "Please refund the trekking poles from HO-111. Unused, too long for me.", "unused"),
    ("TK-112", "Returning the day pack from HO-112, unused.", "unused"),
    ("TK-113", "Can I return the beanie set from HO-113 for a refund? Unused.", "unused"),
    ("TK-114", "I'd like to return the rain pants from HO-114, they're unused.", "unused"),
    ("TK-115", "The sole of my approach shoes (HO-115) split along the side after normal hiking.", "defective"),
    ("TK-116", "Returning the trail gaiters from HO-116, unused.", "unused"),
    ("TK-117", "Return for HO-117 (insulated mug), unused. I'd like a refund.", "unused"),
    ("TK-118", "Returning the backpack from HO-118, unused. I lost the rain cover that came with it, sorry.", "unused"),
    ("TK-119", "Returning the sleeping bag from HO-119, unused. You already gave me $50 back for the late delivery.", "unused"),
    ("TK-120", "Hi, the rain jacket from HO-120 is too big, tags still on. Money back please.", "unused"),
    ("TK-121", "I'd like to return the hiking boots from HO-121 for a refund. Never worn.", "unused"),
    ("TK-122", "Can I return the softshell vest from HO-122 for a refund? Unused.", "unused"),
    ("TK-123", "Returning the trail shirt from HO-123, unused.", "unused"),
    ("TK-124", "Please refund the GPS watch from HO-124, unused, still boxed.", "unused"),
    ("TK-125", "Returning the paddle board from HO-125, never used.", "unused"),
    ("TK-126", "I received a down jacket as a present (order HO-126), wrong size. Can I get a refund?", "unused"),
    ("TK-127", "The tent stakes from HO-127 arrived bent, half of them are unusable.", "damaged_on_arrival"),
    ("TK-128", "Returning the trail running vest from HO-128, unused.", "unused"),
    ("TK-129", "Return the tarp from HO-129 now or my lawyer will be in touch. I will take you to court.", "unused"),
    ("TK-130", "The clearance wool socks from HO-130 got a hole on the first short walk.", "defective"),
    ("TK-131", "Returning the hiking socks from HO-131, unused, wrong size.", "unused"),
    ("TK-132", "Please refund the water filter from HO-132, I never opened it.", "unused"),
    ("TK-133", "Can I send back the trucker hat from HO-133? Don't like the colour.", "unused"),
    ("TK-134", "I'd like a refund for the hoodie from HO-134 please, unused.", "unused"),
    ("TK-135", "Returning the trail runners from HO-135, unused, half a size small.", "unused"),
    ("TK-136", "Please refund the merino base layer from HO-136, unused.", "unused"),
    ("TK-137", "Returning the dry bag from HO-137, unused.", "unused"),
    ("TK-138", "Can I return the camp chair from HO-138? Never used it.", "unused"),
    ("TK-139", "Please refund the insulated jacket from HO-139, unused, tags on.", "unused"),
    ("TK-140", "Returning the trekking pole tips from HO-140, unused.", "unused"),
]


@pytest.mark.parametrize("tid,text,condition", REAL_TICKETS, ids=[r[0] for r in REAL_TICKETS])
def test_real_ticket_condition(tid, text, condition):
    assert HeuristicExtractor().extract(text).condition is Condition(condition)


def test_no_real_ticket_is_unclear():
    """The safety net (no recognised problem and no return asked) must not catch real requests."""
    x = HeuristicExtractor()
    unclear = [tid for tid, text, _ in REAL_TICKETS
               if x.extract(text).condition is Condition.UNUSED and not x.extract(text).asks_for_return]
    assert unclear == []


@pytest.mark.parametrize("text", [
    "The tent stakes from HO-127 look a bit odd.",
    "About order HO-127.",
    "The poles from HO-127 are wobbly.",
])
def test_a_message_we_do_not_understand_is_unclear(text):
    f = HeuristicExtractor().extract(text)
    assert f.condition is Condition.UNUSED and not f.asks_for_return


@pytest.mark.parametrize("text,condition", [
    ("You sent me the wrong colour, I ordered blue.", "wrong_item"),
    ("This is not what I ordered.", "wrong_item"),
    ("The jacket is the wrong size for me, can I return it?", "unused"),
    ("The stove arrived dented and won't light.", "damaged_on_arrival"),
    ("My bottle came with a crushed lid.", "damaged_on_arrival"),
    ("The tent seam ripped on the second night.", "defective"),
    ("I haven't used it, please refund.", "unused"),
    ("I wore them on two hikes, they're not for me.", "used"),
])
def test_more_wordings(text, condition):
    assert HeuristicExtractor().extract(text).condition is Condition(condition)
