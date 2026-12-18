"""Key pairs a gateway generates for itself, for venues that sign requests
with a PRIVATE KEY the user makes and register only its PUBLIC half (Revolut
X: an Ed25519 key; its API key is created on the venue's site FROM the
public key, the private one never leaves this server).

The private key is kept in the gateway's own ``gateway.env`` as ONE line,
``<id>_private_key = <base64 PKCS#8 DER>`` — the body of the PEM file
``openssl genpkey -algorithm ed25519`` writes, so a key made with openssl can
be pasted in too (with or without the ``-----BEGIN/END-----`` lines). The
public key is derived from it whenever it is shown, so the two can never
disagree; it is the only half anything here ever returns.
"""
from __future__ import annotations

import base64
import re

ALGORITHMS = ("ed25519",)

_PRIVATE = "PRIVATE KEY"
_PUBLIC = "PUBLIC KEY"


class KeyPairError(ValueError):
    """A private key that is not one (never says its value)."""


def env_name(exchange_id: str, account: str = "") -> str:
    """The gateway.env NAME the private key is stored under: ``<id>_private_key``,
    ``_<account>`` appended for an account other than main (as
    :func:`atjte.credentials.key_names` does for the API key)."""
    cid = exchange_id.lower().replace("-", "").replace("_", "")
    return f"{cid}_private_key" + (f"_{account}" if account else "")


def _pem(kind: str, body: str) -> str:
    lines = [body[i:i + 64] for i in range(0, len(body), 64)]
    return f"-----BEGIN {kind}-----\n" + "\n".join(lines) + f"\n-----END {kind}-----\n"


def _body(text: str) -> str:
    """The base64 body of a PEM private key, its armour and white space gone."""
    t = re.sub(r"-----(BEGIN|END) [A-Z ]+-----", "", str(text or ""))
    return re.sub(r"\s+", "", t)


def _load(text: str):
    from cryptography.hazmat.primitives.asymmetric import ed25519
    from cryptography.hazmat.primitives.serialization import load_der_private_key
    body = _body(text)
    if not body:
        raise KeyPairError("no private key")
    try:
        key = load_der_private_key(base64.b64decode(body, validate=True), None)
    except Exception:                                        # noqa: BLE001
        raise KeyPairError("the private key is not a PKCS#8 key (the body of an "
                        "'openssl genpkey -algorithm ed25519' file)") from None
    if not isinstance(key, ed25519.Ed25519PrivateKey):
        raise KeyPairError("the private key is not an Ed25519 key")
    return key


def generate(algorithm: str = "ed25519") -> str:
    """A new private key, as the one line ``gateway.env`` keeps."""
    if algorithm not in ALGORITHMS:
        raise ValueError(f"key algorithm {algorithm!r}: one of {', '.join(ALGORITHMS)}")
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519
    der = ed25519.Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption())
    return base64.b64encode(der).decode("ascii")


def private_pem(text: str) -> str:
    """The stored line (or a pasted PEM) as the PEM CCXT signs with."""
    _load(text)
    return _pem(_PRIVATE, _body(text))


def public_pem(text: str) -> str:
    """The PUBLIC key of a stored private key, as PEM (what the venue asks for)."""
    from cryptography.hazmat.primitives import serialization
    der = _load(text).public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return _pem(_PUBLIC, base64.b64encode(der).decode("ascii"))
