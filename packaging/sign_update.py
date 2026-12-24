"""Detached Ed25519 signing helper for SpeedForge release installers.

Usage:
    # Generate a new keypair locally (store private key ONLY in GitHub Secrets):
    python packaging/sign_update.py --generate-keypair /path/outside/repo

    # Sign a release artifact using SPEEDFORGE_UPDATE_SIGNING_KEY env var:
    python packaging/sign_update.py --sign dist/SpeedForge-Setup-1.4.2-win64.exe
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import os
from pathlib import Path
import sys

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def _load_private_key(raw: str) -> Ed25519PrivateKey:
    text = raw.strip()
    if "BEGIN PRIVATE KEY" in text:
        key = serialization.load_pem_private_key(text.encode("utf-8"), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError("PEM key is not an Ed25519 private key")
        return key
    seed = base64.b64decode(text)
    if len(seed) != 32:
        raise ValueError("Raw Ed25519 private key seed must be 32 bytes (base64-encoded)")
    return Ed25519PrivateKey.from_private_bytes(seed)


def generate_keypair(out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_raw = pub.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    pub_b64 = base64.b64encode(pub_raw).decode("ascii")
    priv_path = out_dir / "update_private_key.pem"
    priv_path.write_bytes(priv_pem)
    with contextlib.suppress(OSError):
        os.chmod(priv_path, 0o600)
    print(f"Private key saved (DO NOT COMMIT): {priv_path}")
    print(f"Public key (base64, paste into PINNED_UPDATE_PUBLIC_KEY_B64): {pub_b64}")


def sign_file(target: Path, *, key_raw: str) -> Path:
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"Target file not found: {target}")
    priv = _load_private_key(key_raw)
    sig_bytes = priv.sign(target.read_bytes())
    sig_path = target.with_name(target.name + ".sig")
    sig_path.write_text(base64.b64encode(sig_bytes).decode("ascii") + "\n", encoding="ascii")
    print(f"Signed {target.name} -> {sig_path.name}")
    return sig_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate Ed25519 update keypair or sign release artifacts.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--generate-keypair", type=Path, help="Output directory for private key PEM")
    group.add_argument("--sign", type=Path, help="File path to sign (writes <file>.sig)")
    args = parser.parse_args()
    if args.generate_keypair is not None:
        generate_keypair(args.generate_keypair)
        return 0
    key_raw = os.environ.get("SPEEDFORGE_UPDATE_SIGNING_KEY", "").strip()
    if not key_raw:
        print("Error: SPEEDFORGE_UPDATE_SIGNING_KEY env var is not set", file=sys.stderr)
        return 2
    sign_file(args.sign, key_raw=key_raw)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
