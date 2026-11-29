"""CodeArts P-256 密钥协商及 SM4-GCM 传输加密。

cryptography 提供 SM4 分组算法，但当前版本不提供 GCM 模式；这里按 NIST SP
800-38D 实现 GHASH 与 CTR，密码学分组运算仍由 cryptography 完成。固定测试向量
会与 Node/OpenSSL 的 sm4-gcm 交叉校验，避免自实现悄悄漂移。
"""

from __future__ import annotations

import base64
import hashlib
import os
import time
from dataclasses import dataclass

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

_IV_BYTES = 12
_TAG_BYTES = 16
_R = 0xE1000000000000000000000000000000


@dataclass(frozen=True)
class SessionKey:
    key_id: str
    key: bytes
    expires_at: float


def _sm4_block(key: bytes, block: bytes) -> bytes:
    enc = Cipher(algorithms.SM4(key), modes.ECB()).encryptor()
    return enc.update(block) + enc.finalize()


def _gf_mul(x: int, y: int) -> int:
    z = 0
    for i in range(128):
        if (x >> (127 - i)) & 1:
            z ^= y
        y = (y >> 1) ^ (_R if y & 1 else 0)
    return z


def _ghash(key: bytes, aad: bytes, ciphertext: bytes) -> bytes:
    h = int.from_bytes(_sm4_block(key, bytes(16)), "big")
    y = 0
    padded = aad + bytes(-len(aad) % 16) + ciphertext + bytes(-len(ciphertext) % 16)
    padded += (len(aad) * 8).to_bytes(8, "big") + (len(ciphertext) * 8).to_bytes(8, "big")
    for offset in range(0, len(padded), 16):
        y = _gf_mul(y ^ int.from_bytes(padded[offset:offset + 16], "big"), h)
    return y.to_bytes(16, "big")


def _inc32(block: bytes) -> bytes:
    return block[:12] + ((int.from_bytes(block[12:], "big") + 1) & 0xFFFFFFFF).to_bytes(4, "big")


def sm4_gcm_encrypt(key: bytes, iv: bytes, plaintext: bytes, aad: bytes) -> tuple[bytes, bytes]:
    if len(key) != 16 or len(iv) != _IV_BYTES:
        raise ValueError("SM4-GCM 需要 16 字节 key 和 12 字节 IV")
    j0 = iv + b"\x00\x00\x00\x01"
    counter = j0
    ciphertext = bytearray()
    for offset in range(0, len(plaintext), 16):
        counter = _inc32(counter)
        chunk = plaintext[offset:offset + 16]
        mask = _sm4_block(key, counter)
        ciphertext.extend(a ^ b for a, b in zip(chunk, mask))
    tag = bytes(a ^ b for a, b in zip(_sm4_block(key, j0), _ghash(key, aad, bytes(ciphertext))))
    return bytes(ciphertext), tag


def sm4_gcm_decrypt(key: bytes, iv: bytes, ciphertext: bytes, tag: bytes, aad: bytes) -> bytes:
    if len(tag) != _TAG_BYTES:
        raise ValueError("SM4-GCM tag 必须为 16 字节")
    j0 = iv + b"\x00\x00\x00\x01"
    expected = bytes(a ^ b for a, b in zip(_sm4_block(key, j0), _ghash(key, aad, ciphertext)))
    import hmac
    if not hmac.compare_digest(tag, expected):
        raise ValueError("SM4-GCM 认证失败")
    return sm4_gcm_encrypt(key, iv, ciphertext, aad)[0]


def new_key_exchange() -> tuple[ec.EllipticCurvePrivateKey, str]:
    private = ec.generate_private_key(ec.SECP256R1())
    public = private.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    return private, base64.b64encode(public).decode()


def finish_key_exchange(private: ec.EllipticCurvePrivateKey, payload: dict) -> SessionKey:
    public_raw = base64.b64decode(str(payload.get("serverPublicKey") or ""), validate=True)
    public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), public_raw)
    shared = private.exchange(ec.ECDH(), public)
    expires = int(payload.get("expiresIn") or 7200)
    return SessionKey(
        key_id=str(payload.get("keyId") or ""),
        key=hashlib.sha256(shared).digest()[:16],
        expires_at=time.time() + max(expires, 60),
    )


def encrypt_chat(key: SessionKey, plaintext: bytes, timestamp: int) -> tuple[bytes, dict[str, str]]:
    iv = os.urandom(_IV_BYTES)
    aad = f"POST|/api/v2/chat/completions|{timestamp}".encode()
    ciphertext, tag = sm4_gcm_encrypt(key.key, iv, plaintext, aad)
    return base64.b64encode(ciphertext), {
        "Content-Type": "application/octet-stream",
        "X-Encrypt-Algo": "sm4-gcm",
        "X-Encrypt-Key-Id": key.key_id,
        "X-Encrypt-Iv": base64.b64encode(iv).decode(),
        "X-Encrypt-Tag": base64.b64encode(tag).decode(),
        "X-Encrypt-Ts": str(timestamp),
    }


def decrypt_chat_chunk(key: SessionKey, block: str, index: int) -> str:
    fields = block.strip().split(":")
    if len(fields) != 3:
        raise ValueError("CodeArts 加密响应块格式错误")
    iv, tag, ciphertext = (base64.b64decode(v, validate=True) for v in fields)
    plain = sm4_gcm_decrypt(key.key, iv, ciphertext, tag, f"{key.key_id}|{index}".encode())
    return plain.decode("utf-8")
