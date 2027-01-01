"""WIRE_HOME/audit.jsonl: one signed, hash-chained line per tool call.

Each line carries `prev`, the SHA-256 of the previous line, and `sig`, two signatures over the rest
of the line: Ed25519, then ML-DSA-65 (FIPS 204). Both must hold, so a forger would have to break the
classical and the post-quantum scheme. Editing, deleting or reordering a line breaks the chain; truncating the tail is
caught by comparing the last sequence number against an earlier export. A line holds the tool, the
caller, the decision, the hosts reached (never paths or query strings) and a hash of the arguments:
no page text, no secrets, no raw arguments.

Servers that share a WIRE_HOME take turns: each append holds audit.lock and continues the chain from
the last line on disk.
"""

import base64
import hashlib
import json
import os
import sys
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey, MLDSA65PublicKey

from agent_wire.auth.cookie_vault import _protect, _unprotect
from agent_wire.enterprise.policy import PolicyError

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

GENESIS = "0" * 64
LOCK_WAIT_S = 10.0
SEED, ED_KEY, ED_SIG, ML_KEY, ML_SIG = 32, 32, 64, 1952, 3309  # bytes


def _canon(record: dict) -> bytes:
    return json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def _digest(line: str) -> str:
    return hashlib.sha256(line.encode()).hexdigest()


class _Signer:
    """Both keys, made from two 32-byte seeds kept together in audit.key."""

    def __init__(self, seeds: bytes):
        if len(seeds) != 2 * SEED:
            raise PolicyError("audit.key is not a key pair this version made; move it aside")
        self.ed = Ed25519PrivateKey.from_private_bytes(seeds[:SEED])
        self.ml = MLDSA65PrivateKey.from_seed_bytes(seeds[SEED:])

    def sign(self, data: bytes) -> str:
        return base64.b64encode(self.ed.sign(data) + self.ml.sign(data)).decode()

    def public_hex(self) -> str:
        keys = self.ed.public_key().public_bytes_raw() + self.ml.public_key().public_bytes_raw()
        return keys.hex()


@contextmanager
def _file_lock(path: Path):
    """Hold an OS lock on `path`; the OS drops it if this process dies."""
    with path.open("a+b") as f:
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                f.seek(0)
                if sys.platform == "win32":
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise TimeoutError("the audit log is locked by another process") from None
                time.sleep(0.005)
        try:
            yield
        finally:
            if sys.platform == "win32":
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


class AuditLog:
    def __init__(self, home: Path):
        self.path = home / "audit.jsonl"
        self.key_path = home / "audit.key"
        self.pub_path = home / "audit.pub"
        self._lock = threading.Lock()
        home.mkdir(parents=True, exist_ok=True)
        with _file_lock(home / "audit.lock"):
            self._key = self._load_key()
            self._seq, self._prev = self._tail()
            self._size = self.path.stat().st_size if self.path.exists() else 0

    def _load_key(self) -> _Signer:
        if self.key_path.exists():
            return _Signer(_unprotect(self.key_path.read_bytes()))
        seeds = os.urandom(2 * SEED)
        key = _Signer(seeds)
        fd = os.open(self.key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(_protect(seeds))
        self.pub_path.write_text(key.public_hex() + "\n", encoding="ascii")
        return key

    @property
    def public_key(self) -> str:
        return self._key.public_hex()

    def _tail(self) -> tuple[int, str]:
        if not self.path.exists():
            return 0, GENESIS
        last = ""
        with self.path.open(encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    last = line.rstrip("\n")
        if not last:
            return 0, GENESIS
        try:
            return json.loads(last)["seq"], _digest(last)
        except (ValueError, KeyError, TypeError):  # cut short by a crash or a full disk
            raise PolicyError(
                f"{self.path}: the last line is incomplete; move the file aside to start a new log"
            ) from None

    def append(self, **fields) -> dict:
        with self._lock, _file_lock(self.path.with_name("audit.lock")):
            if (self.path.stat().st_size if self.path.exists() else 0) != self._size:
                self._seq, self._prev = self._tail()  # another server wrote since our last line
            record = {
                "seq": self._seq + 1,
                "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
                "prev": self._prev,
                **fields,
            }
            record["sig"] = self._key.sign(_canon(record))
            line = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
            with self.path.open("a", encoding="utf-8", newline="\n") as f:
                f.write(line + "\n")
                f.flush()
                os.fsync(f.fileno())
                self._size = f.tell()
            self._seq, self._prev = record["seq"], _digest(line)
            return record


def verify(path: Path, public_key_hex: str) -> tuple[int, str | None]:
    """(lines checked, None) for an intact log, or (lines checked before the fault, what broke)."""
    try:
        raw = bytes.fromhex(public_key_hex.strip())
        ed = Ed25519PublicKey.from_public_bytes(raw[:ED_KEY])
        ml = MLDSA65PublicKey.from_public_bytes(raw[ED_KEY:])
    except ValueError:
        return 0, f"the public key is not {ED_KEY + ML_KEY} bytes of hex (audit.pub)"
    prev, seq = GENESIS, 0
    with path.open(encoding="utf-8") as f:
        for raw in f:
            line = raw.rstrip("\n")
            if not line:
                continue
            try:
                rec = json.loads(line)
                sig = base64.b64decode(rec.pop("sig"), validate=True)
            except (ValueError, KeyError, TypeError):
                return seq, f"line {seq + 1} is not a signed record"
            if rec.get("seq") != seq + 1:
                return seq, f"line {seq + 1}: sequence {rec.get('seq')} breaks the order"
            if rec.get("prev") != prev:
                return seq, f"line {seq + 1}: chain broken (a line was changed, removed or moved)"
            try:
                if len(sig) != ED_SIG + ML_SIG:
                    raise InvalidSignature
                ed.verify(sig[:ED_SIG], _canon(rec))
                ml.verify(sig[ED_SIG:], _canon(rec))
            except InvalidSignature:
                return seq, f"line {seq + 1}: signature does not match"
            prev, seq = _digest(line), seq + 1
    return seq, None
