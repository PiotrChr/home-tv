from hometv.auth import hash_password, sign_session, verify_password, verify_session


def test_password_hash_round_trip() -> None:
    stored = hash_password("correct horse battery staple")
    assert verify_password("correct horse battery staple", stored)
    assert not verify_password("wrong", stored)


def test_session_signature_rejects_tampering() -> None:
    token = sign_session({"uid": 123}, "secret")
    assert verify_session(token, "secret")["uid"] == 123
    body, sig = token.split(".", 1)
    assert verify_session(f"{body}x.{sig}", "secret") is None

