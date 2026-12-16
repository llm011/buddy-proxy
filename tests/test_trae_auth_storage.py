"""Trae IDE 加密登录态解析测试。"""

from __future__ import annotations

import base64
import hashlib
import json

from buddy_proxy.core.aes_pure import aes_cbc_encrypt
from buddy_proxy.trae import auth_storage


def _make_tc_blob(plaintext: bytes) -> str:
    random_bytes = b"0" * 32
    salt = auth_storage._xor_bytes(auth_storage._SALT_A, auth_storage._SALT_B)
    final_hash = hashlib.sha512(
        hashlib.sha512(random_bytes).digest() + salt
    ).digest()
    key, iv = final_hash[:16], final_hash[16:32]
    body = hashlib.sha512(plaintext).digest() + plaintext
    encrypted = aes_cbc_encrypt(key, iv, body)
    header = b"tc\x05\x10\x00\x00"
    return base64.b64encode(header + random_bytes + encrypted).decode()


def test_decrypt_storage_value_hashes_unpadded_plaintext() -> None:
    payload = {"token": "jwt-secret", "userId": "u1"}
    blob = _make_tc_blob(json.dumps(payload, separators=(",", ":")).encode())

    decrypted = auth_storage.decrypt_storage_value(blob)

    assert json.loads(decrypted) == payload


def test_remove_pkcs7_padding_is_idempotent_for_json() -> None:
    plaintext = b'{"token":"jwt"}'
    padded = plaintext + bytes([16 - len(plaintext) % 16]) * (16 - len(plaintext) % 16)

    assert auth_storage._remove_pkcs7_padding(padded) == plaintext
    assert auth_storage._remove_pkcs7_padding(plaintext) == plaintext


def test_extract_auth_fields_reads_nested_data() -> None:
    fields = auth_storage._extract_auth_fields({
        "data": {
            "token": "nested-jwt",
            "userId": "nested-user",
            "expiredAt": "2099-11-02T11:41:14+08:00",
        }
    })

    assert fields == {
        "token": "nested-jwt",
        "userId": "nested-user",
        "expiredAt": "2099-11-02T11:41:14+08:00",
    }
