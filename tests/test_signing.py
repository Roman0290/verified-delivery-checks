import base64
import hashlib
import hmac

import pytest

from harness.signing import SignatureError, sign, verify_signature

SECRET = "whsec_" + base64.b64encode(b"sixteen byte key").decode()
BODY = b'{"jsonrpc":"2.0","id":1}'


def test_valid_signature_passes_and_returns_the_id():
    assert verify_signature(SECRET, sign(SECRET, "msg_1", BODY, t=1000), BODY, tolerance_s=300, now=1000) == "msg_1"


def test_matches_the_standard_webhooks_reference_computation():
    # Independent of sign(): base64(HMAC-SHA256(base64decode(secret after whsec_), "id.ts.body"))
    key = base64.b64decode(SECRET[len("whsec_"):])
    sig = base64.b64encode(hmac.new(key, b"msg_2.1000." + BODY, hashlib.sha256).digest()).decode()
    headers = {"webhook-id": "msg_2", "webhook-timestamp": "1000", "webhook-signature": f"v1,{sig}"}
    verify_signature(SECRET, headers, BODY, tolerance_s=300, now=1000)


def test_raw_secret_keying_is_also_accepted():
    sig = base64.b64encode(hmac.new(SECRET.encode(), b"m.1000." + BODY, hashlib.sha256).digest()).decode()
    verify_signature(SECRET, {"webhook-id": "m", "webhook-timestamp": "1000", "webhook-signature": f"v1,{sig}"},
                     BODY, tolerance_s=300, now=1000)


def test_one_of_several_signatures_may_match():
    h = sign(SECRET, "m", BODY, t=1000)
    h["webhook-signature"] = "v1,AAAA " + h["webhook-signature"]
    verify_signature(SECRET, h, BODY, tolerance_s=300, now=1000)


def test_tampered_body_fails():
    with pytest.raises(SignatureError, match="mismatch"):
        verify_signature(SECRET, sign(SECRET, "m", BODY, t=1000), BODY + b" ", tolerance_s=300, now=1000)


def test_changed_webhook_id_fails():
    h = sign(SECRET, "m", BODY, t=1000)
    h["webhook-id"] = "other"
    with pytest.raises(SignatureError, match="mismatch"):
        verify_signature(SECRET, h, BODY, tolerance_s=300, now=1000)


def test_wrong_secret_fails():
    with pytest.raises(SignatureError):
        verify_signature(SECRET, sign("whsec_b3RoZXI=", "m", BODY, t=1000), BODY, tolerance_s=300, now=1000)


@pytest.mark.parametrize("now", [1301, 699])
def test_more_than_five_minutes_off_fails(now):
    with pytest.raises(SignatureError, match="too far"):
        verify_signature(SECRET, sign(SECRET, "m", BODY, t=1000), BODY, tolerance_s=300, now=now)


def test_at_tolerance_edge_passes():
    verify_signature(SECRET, sign(SECRET, "m", BODY, t=1000), BODY, tolerance_s=300, now=1300)


@pytest.mark.parametrize("headers", [
    {},
    {"webhook-id": "m", "webhook-timestamp": "1000"},
    {"webhook-id": "m", "webhook-timestamp": "x", "webhook-signature": "v1,abc"},
    {"webhook-id": "m", "webhook-timestamp": "1000", "webhook-signature": "v2,abc"},
])
def test_malformed_headers_fail(headers):
    with pytest.raises(SignatureError):
        verify_signature(SECRET, headers, BODY, tolerance_s=300, now=1000)
