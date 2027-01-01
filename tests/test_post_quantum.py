"""Post-quantum key exchange, the strict mode, hybrid audit signatures and ML-DSA tokens."""

import base64
import json
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA44PrivateKey, MLDSA65PrivateKey
from curl_cffi import CurlOpt, CurlSslVersion
from joserfc import jwt
from joserfc.jwk import KeySet, RSAKey

from agent_wire.compression import bm25_slicer
from agent_wire.engine import http_pool
from agent_wire.engine.http_pool import PQ_GROUP, tls_options
from agent_wire.engine.stealth_browser import StealthBrowser
from agent_wire.engine.waterfall import IMPERSONATE_ROTATION
from agent_wire.enterprise import audit
from agent_wire.enterprise.jwt_auth import _ml_dsa_signed, jwt_authenticator
from agent_wire.enterprise.policy import PolicyError

ISS, AUD = "https://idp.example", "wire"


@pytest.fixture(autouse=True)
def not_strict(monkeypatch):
    monkeypatch.delenv("WIRE_PQ_ONLY", raising=False)


# ---- key exchange (the wire itself is checked by `wire selftest --live --only tls`) --------------


def test_every_kind_of_connection_offers_the_hybrid_group():
    from curl_cffi.requests import impersonate

    assert tls_options(None)[CurlOpt.SSL_EC_CURVES].split(":")[0] == PQ_GROUP
    assert tls_options("chrome_android")[CurlOpt.SSL_EC_CURVES].split(":")[0] == PQ_GROUP
    assert set(IMPERSONATE_ROTATION) == {"chrome", "safari", "chrome_android"}  # a new one: test it
    assert impersonate.TLS_EC_CURVES_MAP[4588] == PQ_GROUP


def test_sessions_are_opened_with_those_options(monkeypatch):
    s = http_pool._open(None, http_pool.CookieJar(), "a.example:443:192.0.2.1")
    assert s.curl_options[CurlOpt.RESOLVE] == ["a.example:443:192.0.2.1"]
    assert PQ_GROUP in s.curl_options[CurlOpt.SSL_EC_CURVES]
    monkeypatch.setenv("WIRE_PQ_ONLY", "1")
    for kind in (None, *IMPERSONATE_ROTATION):
        options = http_pool._open(kind, http_pool.CookieJar()).curl_options
        assert options[CurlOpt.SSL_EC_CURVES] == PQ_GROUP
        assert options[CurlOpt.SSLVERSION] == CurlSslVersion.TLSv1_3


def test_strict_mode_leaves_nothing_it_cannot_enforce(monkeypatch, tmp_path):
    monkeypatch.setenv("WIRE_PQ_ONLY", "1")
    assert not StealthBrowser.available()
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(tmp_path))
    bm25_slicer._encoding.cache_clear()
    try:
        assert not bm25_slicer.exact_tokens()
    finally:
        bm25_slicer._encoding.cache_clear()


# ---- audit log -----------------------------------------------------------------------------------


@pytest.mark.parametrize("half", ["classical", "post-quantum"])
def test_an_audit_line_needs_both_signatures(tmp_path, half):
    log = audit.AuditLog(tmp_path / "a")
    log.append(tool="wire_read", caller="u", decision="allowed")
    assert audit.verify(log.path, log.public_key) == (1, None)
    rec = json.loads(log.path.read_text())
    rec["caller"] = "someone else"  # re-signed by a forger who broke one scheme only
    rec.pop("sig")
    real, fake = log._key, audit._Signer(bytes(64))
    data = audit._canon(rec)
    ed = (fake if half == "post-quantum" else real).ed.sign(data)
    ml = (real if half == "post-quantum" else fake).ml.sign(data)
    for sig in (ed + ml, ed, ml):
        rec["sig"] = base64.b64encode(sig).decode()
        log.path.write_text(json.dumps(rec) + "\n")
        assert "signature" in audit.verify(log.path, log.public_key)[1]


def test_a_key_of_another_kind_is_explained(tmp_path):
    (tmp_path / "audit.key").write_bytes(audit._protect(bytes(32)))
    with pytest.raises(PolicyError, match="move it aside"):
        audit.AuditLog(tmp_path)


# ---- tokens --------------------------------------------------------------------------------------


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _token(key, claims, **header):
    head = {"alg": "ML-DSA-65", "kid": "pq", **header}
    signed = f"{_b64(json.dumps(head).encode())}.{_b64(json.dumps(claims).encode())}"
    return f"{signed}.{_b64(key.sign(signed.encode()))}"


def _jwk(key, alg="ML-DSA-65"):
    pub = _b64(key.public_key().public_bytes_raw())
    return {"kty": "AKP", "alg": alg, "kid": "pq", "use": "sig", "pub": pub}


def test_rfc_9964_example_verifies():
    example = json.loads((Path(__file__).parent / "data/rfc9964_ml_dsa_44.json").read_text())
    header = {"alg": "ML-DSA-44", "kid": example["jwk"]["kid"]}
    assert _ml_dsa_signed(example["jws"], header, [example["jwk"]])
    head, payload, sig = example["jws"].split(".")
    assert not _ml_dsa_signed(f"{head}.{payload[:-2]}AA.{sig}", header, [example["jwk"]])


def test_ml_dsa_tokens_beside_classical_ones(tmp_path):
    pq, rsa = MLDSA65PrivateKey.generate(), RSAKey.generate_key(2048, parameters={"kid": "k"})
    jwks = KeySet([rsa]).as_dict(private=False)
    jwks["keys"].append(_jwk(pq))
    f = tmp_path / "jwks.json"
    f.write_text(json.dumps(jwks))
    check = jwt_authenticator(issuer=ISS, audience=AUD, jwks_file=f)
    claims = {
        "iss": ISS,
        "aud": AUD,
        "sub": "a",
        "exp": int(time.time()) + 60,
        "scope": "wire_read",
    }
    assert check(_token(pq, claims)).scopes == {"wire_read"}
    assert check(jwt.encode({"alg": "RS256", "kid": "k"}, claims, rsa)).subject == "a"

    for bad in (
        _token(MLDSA65PrivateKey.generate(), claims),  # another key
        _token(MLDSA44PrivateKey.generate(), claims, alg="ML-DSA-44"),  # an algorithm with no key
        _token(pq, claims, crit=["b64"]), _token(pq, claims, crit=7),
        _token(pq, claims, kid="other"), _token(pq, claims, alg="none"),
        _token(pq, claims, alg="RS256"), _token(pq, claims, alg=["ML-DSA-65"]),
        _token(pq, {**claims, "exp": 1}), _token(pq, {**claims, "iss": "x"}),
        _token(pq, {k: v for k, v in claims.items() if k != "aud"}), _token(pq, [1]),
        _token(pq, claims)[:-4] + "AAAA", _token(pq, claims) + "=", "a.b.c", "..",
    ):  # fmt: skip
        assert check(bad) is None


def test_an_issuer_with_only_post_quantum_keys(tmp_path):
    pq = MLDSA65PrivateKey.generate()
    f = tmp_path / "jwks.json"
    f.write_text(json.dumps({"keys": [_jwk(pq)]}))
    check = jwt_authenticator(issuer=ISS, audience=AUD, jwks_file=f)
    assert check(_token(pq, {"iss": ISS, "aud": AUD, "sub": "a", "exp": int(time.time()) + 60}))
    rsa = RSAKey.generate_key(2048, parameters={"kid": "pq"})
    assert check(jwt.encode({"alg": "RS256", "kid": "pq"}, {"sub": "a"}, rsa)) is None
