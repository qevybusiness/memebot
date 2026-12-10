"""Wallet signing for live trading, using only the `cryptography` library.

The private key is read from the WALLET_PRIVATE_KEY environment variable, held in memory only,
and never written to logs, the database or the dashboard. Use a DEDICATED wallet that holds only
what you are prepared to lose. Never put your main wallet's key in this bot.
"""
from __future__ import annotations

import base64
import json

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58encode(data: bytes) -> str:
    n = int.from_bytes(data, "big")
    out = ""
    while n > 0:
        n, r = divmod(n, 58)
        out = _ALPHABET[r] + out
    pad = len(data) - len(data.lstrip(b"\0"))
    return "1" * pad + out


def b58decode(s: str) -> bytes:
    n = 0
    for ch in s:
        i = _ALPHABET.find(ch)
        if i < 0:
            raise ValueError("invalid base58 character")
        n = n * 58 + i
    body = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    pad = len(s) - len(s.lstrip("1"))
    return b"\0" * pad + body


def _read_shortvec(buf: bytes, pos: int) -> tuple[int, int]:
    val = shift = 0
    while True:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not b & 0x80:
            return val, pos
        shift += 7


class SignerError(Exception):
    pass


class Wallet:
    def __init__(self, secret: str):
        """Accepts a base58 secret key (Phantom export) or a JSON byte array (Solana CLI keyfile)."""
        secret = secret.strip().strip("\"'").strip()
        # Say what is wrong in plain words (never echo the value itself).
        if secret.lower().startswith("0x"):
            raise SignerError("WALLET_PRIVATE_KEY starts with 0x, so it is an Ethereum address or key, not a Solana one. "
                              "In Phantom choose Show Private Key and then pick Solana")
        if len(secret.split()) >= 12:
            raise SignerError("WALLET_PRIVATE_KEY looks like a recovery phrase (words). The bot needs the private key instead: "
                              "one long string with no spaces. Never put the recovery phrase on a server")
        if "<" in secret or ">" in secret or "paste" in secret.lower():
            raise SignerError("WALLET_PRIVATE_KEY still holds the placeholder text. Replace it with the Solana private key itself")
        try:
            raw = bytes(json.loads(secret)) if secret.startswith("[") else b58decode(secret)
        except Exception:
            raise SignerError("WALLET_PRIVATE_KEY is not a Solana private key (it has characters a key never has). "
                              "It should be one long string of letters and numbers, about 88 characters, from Phantom's Show Private Key > Solana") from None
        if len(raw) not in (32, 64):
            raise SignerError(f"WALLET_PRIVATE_KEY has the wrong length ({len(secret)} characters; a Solana private key from Phantom is about 88)")
        self._key = Ed25519PrivateKey.from_private_bytes(raw[:32])
        from cryptography.hazmat.primitives import serialization as ser
        self._pub = self._key.public_key().public_bytes(ser.Encoding.Raw, ser.PublicFormat.Raw)
        if len(raw) == 64 and raw[32:] != self._pub:
            raise SignerError("WALLET_PRIVATE_KEY is corrupt (public half does not match)")
        self.address = b58encode(self._pub)

    def __repr__(self) -> str:
        return f"<Wallet {self.address[:4]}...{self.address[-4:]}>"

    def sign_transaction(self, tx_b64: str) -> str:
        """Sign a serialized (legacy or versioned) Solana transaction in the slot that belongs to
        this wallet, leaving any other signatures untouched."""
        try:
            tx = bytearray(base64.b64decode(tx_b64))
            n_sigs, pos = _read_shortvec(tx, 0)
            sig_start = pos
            msg_start = pos + 64 * n_sigs
            message = bytes(tx[msg_start:])
            hdr = 1 if message[0] & 0x80 else 0          # versioned messages start with a version byte
            n_required = message[hdr]
            n_keys, kpos = _read_shortvec(message, hdr + 3)
            keys = [message[kpos + 32 * i: kpos + 32 * (i + 1)] for i in range(n_keys)]
        except (IndexError, ValueError) as e:
            raise SignerError(f"could not parse transaction ({type(e).__name__})") from None
        if n_required != n_sigs or n_required > len(keys):
            raise SignerError("transaction signature layout is inconsistent")
        try:
            idx = keys[:n_required].index(self._pub)
        except ValueError:
            raise SignerError("this wallet is not a signer of the transaction") from None
        sig = self._key.sign(message)
        tx[sig_start + 64 * idx: sig_start + 64 * (idx + 1)] = sig
        return base64.b64encode(bytes(tx)).decode()
