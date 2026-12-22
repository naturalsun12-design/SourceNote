#!/usr/bin/env python3
"""Small stdlib-only authenticated encryption for secrets stored in SQLite.

Format: enc:v1:<base64(nonce[16] || ciphertext || hmac_sha256[32])>
Master key: WORKBENCH_SECRET_KEY (base64 32 bytes) or auto-generated
file at WORKBENCH_SECRET_KEY_FILE (default: <project>/secret.key, chmod 600).
Stdlib-only so deployment needs no extra dependency; decrypt() is backward
compatible with existing plaintext values and migrates on next write.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import threading
from pathlib import Path

PREFIX = "enc:v1:"
_KEY_LOCK = threading.Lock()
_KEY_CACHE: dict[str, bytes] = {}


def _key_path() -> Path:
    explicit = os.environ.get("WORKBENCH_SECRET_KEY_FILE", "").strip()
    if explicit:
        return Path(explicit)
    return Path(__file__).resolve().parent.parent / "secret.key"


def _load_key() -> bytes:
    env_key = os.environ.get("WORKBENCH_SECRET_KEY", "").strip()
    if env_key:
        try:
            raw = base64.b64decode(env_key)
        except Exception as exc:
            raise RuntimeError("WORKBENCH_SECRET_KEY 必须是 Base64 编码的 32 字节密钥") from exc
        if len(raw) != 32:
            raise RuntimeError("WORKBENCH_SECRET_KEY 解码后必须为 32 字节")
        return raw
    path = _key_path()
    cache_id = str(path.resolve())
    if cache_id in _KEY_CACHE:
        return _KEY_CACHE[cache_id]
    with _KEY_LOCK:
        if cache_id in _KEY_CACHE:
            return _KEY_CACHE[cache_id]
        if path.exists():
            raw = base64.b64decode(path.read_text(encoding="utf-8").strip())
            if len(raw) != 32:
                raise RuntimeError(f"密钥文件长度不正确：{path}")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            raw = secrets.token_bytes(32)
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, base64.b64encode(raw))
            finally:
                os.close(fd)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        _KEY_CACHE[cache_id] = raw
        return raw


def _subkeys(master: bytes) -> tuple[bytes, bytes]:
    enc_key = hmac.new(master, b"sourcenote-enc-v1", hashlib.sha256).digest()
    mac_key = hmac.new(master, b"sourcenote-mac-v1", hashlib.sha256).digest()
    return enc_key, mac_key


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out.extend(hmac.new(enc_key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest())
        counter += 1
    return bytes(out[:length])


def is_encrypted(value: str) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def encrypt_text(plain: str) -> str:
    if plain is None or plain == "":
        return ""
    if is_encrypted(plain):
        return plain
    master = _load_key()
    enc_key, mac_key = _subkeys(master)
    nonce = secrets.token_bytes(16)
    data = str(plain).encode("utf-8")
    cipher = bytes(a ^ b for a, b in zip(data, _keystream(enc_key, nonce, len(data))))
    mac = hmac.new(mac_key, b"v1" + nonce + cipher, hashlib.sha256).digest()
    return PREFIX + base64.b64encode(nonce + cipher + mac).decode("ascii")


def decrypt_text(value: str) -> str:
    if value is None or value == "":
        return ""
    if not is_encrypted(value):
        return value  # backward compatible plaintext; re-encrypted on next write
    try:
        blob = base64.b64decode(value[len(PREFIX):])
    except Exception as exc:
        raise ValueError("加密配置格式损坏") from exc
    if len(blob) < 16 + 32:
        raise ValueError("加密配置长度不足")
    nonce, cipher, mac = blob[:16], blob[16:-32], blob[-32:]
    master = _load_key()
    enc_key, mac_key = _subkeys(master)
    expect = hmac.new(mac_key, b"v1" + nonce + cipher, hashlib.sha256).digest()
    if not hmac.compare_digest(mac, expect):
        raise ValueError("加密配置校验失败（密钥不匹配或数据被篡改）")
    data = bytes(a ^ b for a, b in zip(cipher, _keystream(enc_key, nonce, len(cipher))))
    return data.decode("utf-8")