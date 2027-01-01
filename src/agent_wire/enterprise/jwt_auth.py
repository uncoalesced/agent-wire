"""OAuth 2.0 bearer tokens: validate a JWT access token against an issuer's published keys.

Checks the signature against the issuer's JWKS (algorithm allow-list: no `none`, no HMAC, so a
public key can never be replayed as a secret), then `iss`, `aud`, `exp` (required) and `nbf`.
Post-quantum tokens signed with ML-DSA (RFC 9964, key type AKP) are accepted beside the classical ones;
joserfc does not know them yet, so they are checked here.
Scopes come from the `scope` (space separated) or `scp` (list) claim; a scope of `wire:*` or a tool
name such as `wire_read` allows that tool. A token with no scope claim is not restricted by scope.

The JWKS is fetched inside the request that needs it, at most once a minute, and cached for five.
BearerAuth runs this on a worker thread, so a slow issuer delays new callers only.
"""

import base64
import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric import mldsa
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet

from agent_wire.engine.http_pool import tls_options

ALGORITHMS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "EdDSA")
ML_DSA = {
    "ML-DSA-44": mldsa.MLDSA44PublicKey,
    "ML-DSA-65": mldsa.MLDSA65PublicKey,
    "ML-DSA-87": mldsa.MLDSA87PublicKey,
}
CACHE_S, REFRESH_GAP_S, MAX_JWKS_BYTES, MAX_TOKEN_CHARS = 300, 60, 1_000_000, 16_384


@dataclass(frozen=True)
class Principal:
    subject: str
    scopes: frozenset[str] | None = None  # None: not limited by scope

    def allows(self, tool: str) -> bool:
        return self.scopes is None or "wire:*" in self.scopes or tool in self.scopes


def _fetch_jwks(uri: str) -> dict:
    if not uri.lower().startswith("https://"):
        raise ValueError("the JWKS URI must be https")
    from curl_cffi import requests  # the issuer is the operator's choice, so a private one is fine

    with requests.Session() as s:
        s.curl_options = tls_options()
        r = s.get(uri, timeout=10, allow_redirects=False)
    if r.status_code != 200 or len(r.content) > MAX_JWKS_BYTES:
        raise ValueError(f"the JWKS endpoint answered {r.status_code}")
    return json.loads(r.content)


def _unb64(text: str) -> bytes:
    if "=" in text:
        raise ValueError("padded")
    return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)


def _ml_dsa_signed(presented: str, header: dict, keys: list[dict]) -> bool:
    """Whether one of `keys` made the token's ML-DSA signature."""
    if "crit" in header:  # an extension that must be understood, and none is
        return False
    signed, _, signature = presented.rpartition(".")
    alg, kid = header["alg"], header.get("kid")
    for k in keys:
        if k.get("alg") != alg or k.get("use", "sig") != "sig":
            continue
        if kid is not None and k.get("kid", kid) != kid:
            continue
        try:
            ML_DSA[alg].from_public_bytes(_unb64(k["pub"])).verify(
                _unb64(signature), signed.encode("ascii")
            )
        except (InvalidSignature, ValueError, KeyError, TypeError):
            continue
        return True
    return False


class _Keys:
    def __init__(self, jwks_uri: str | None, jwks_file: Path | None, clock):
        if bool(jwks_uri) == bool(jwks_file):
            raise ValueError("give exactly one of a JWKS URI or a JWKS file")
        self.uri, self.file, self.clock = jwks_uri, jwks_file, clock
        self._set: KeySet | None = None
        self.post_quantum: list[dict] = []
        self._at = self._tried = float("-inf")
        self._lock = threading.Lock()

    def get(self, force: bool = False) -> KeySet | None:
        with self._lock:  # callers that arrive during the first fetch wait for its keys
            return self._get(force)

    def _get(self, force: bool) -> KeySet | None:
        now = self.clock()
        stale = self._set is None or now - self._at > CACHE_S
        if (stale or force) and now - self._tried >= (0 if self.file else REFRESH_GAP_S):
            self._tried = now
            try:
                data = (json.loads(self.file.read_text(encoding="utf-8")) if self.file
                        else _fetch_jwks(self.uri))  # fmt: skip
                akp = [k for k in data["keys"] if k.get("kty") == "AKP"]
                rest = {**data, "keys": [k for k in data["keys"] if k.get("kty") != "AKP"]}
                # joserfc refuses an empty set, which is what an all-ML-DSA issuer leaves it
                classical = KeySet.import_key_set(rest) if rest["keys"] or not akp else KeySet([])
                self._set, self.post_quantum = classical, akp
                self._at = now
            except (OSError, ValueError, KeyError, TypeError, AttributeError, JoseError):
                pass  # keep serving the last good set; with none, every token is refused
        return self._set


def _scopes(claims: dict) -> frozenset[str] | None:
    for name in ("scope", "scp"):
        if name in claims:
            value = claims[name]
            # Any other type names no tool, so the token is allowed none.
            parts = value.split() if isinstance(value, str) else value
            parts = parts if isinstance(parts, list) else []
            return frozenset(p for p in parts if isinstance(p, str))
    return None


def jwt_authenticator(*, issuer: str, audience: str, jwks_uri: str | None = None,
                      jwks_file: Path | None = None, leeway: int = 30,
                      clock: Callable[[], float] = time.time) -> Callable[[str], Principal | None]:  # fmt: skip
    keys = _Keys(jwks_uri, jwks_file, clock)
    registry = jwt.JWTClaimsRegistry(
        now=lambda: int(clock()), leeway=leeway,
        iss={"essential": True, "value": issuer},
        aud={"essential": True, "value": audience},
        exp={"essential": True}, sub={"essential": True}, nbf={},
    )  # fmt: skip

    def authenticate(presented: str) -> Principal | None:
        if presented.count(".") != 2 or len(presented) > MAX_TOKEN_CHARS:  # not a compact JWS
            return None
        try:
            header = json.loads(_unb64(presented.split(".")[0]))
            ml_dsa = header["alg"] in ML_DSA
        except (ValueError, KeyError, TypeError, RecursionError):
            return None
        for force in (False, True):  # a second pass picks up a rotated key
            keyset = keys.get(force)
            if keyset is None:
                return None
            try:
                if ml_dsa:
                    if not _ml_dsa_signed(presented, header, keys.post_quantum):
                        continue
                    claims = json.loads(_unb64(presented.split(".")[1]))
                else:
                    claims = jwt.decode(presented, keyset, algorithms=list(ALGORITHMS)).claims
            except (JoseError, ValueError, KeyError, TypeError, RecursionError):
                continue
            if not isinstance(claims, dict):
                return None
            try:
                registry.validate(claims)
            except (JoseError, ValueError, TypeError):
                return None
            return Principal(str(claims["sub"]), _scopes(claims))
        return None

    return authenticate
