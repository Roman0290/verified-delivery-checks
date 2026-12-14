import pytest

from harness.signing import SignatureError, sign, verify_bearer, verify_signature

SECRET = "s3cret"
BODY = b'{"jsonrpc":"2.0","id":1}'


def test_valid_signature_passes():
    verify_signature(SECRET, sign(SECRET, BODY, t=1000), BODY, tolerance_s=300, now=1000)


def test_tampered_body_fails():
    with pytest.raises(SignatureError, match="mismatch"):
        verify_signature(SECRET, sign(SECRET, BODY, t=1000), BODY + b" ", tolerance_s=300, now=1000)


def test_wrong_secret_fails():
    with pytest.raises(SignatureError):
        verify_signature(SECRET, sign("other", BODY, t=1000), BODY, tolerance_s=300, now=1000)


def test_stale_signature_fails():
    with pytest.raises(SignatureError, match="stale"):
        verify_signature(SECRET, sign(SECRET, BODY, t=1000), BODY, tolerance_s=300, now=1301)


def test_signature_at_tolerance_edge_passes():
    verify_signature(SECRET, sign(SECRET, BODY, t=1000), BODY, tolerance_s=300, now=1300)


@pytest.mark.parametrize("header", [None, "", "v1=abc", "t=notanumber,v1=abc"])
def test_malformed_header_fails(header):
    with pytest.raises(SignatureError):
        verify_signature(SECRET, header, BODY, tolerance_s=300, now=1000)


def test_bearer():
    verify_bearer(SECRET, f"Bearer {SECRET}")
    for bad in (None, SECRET, "Bearer wrong", f"Basic {SECRET}"):
        with pytest.raises(SignatureError):
            verify_bearer(SECRET, bad)
