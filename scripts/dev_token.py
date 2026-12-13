"""Sign a login token for local use, like G4's Users service does (`make token`).

    make token                                   # a client (a fixed demo user)
    make token roles=admin                       # an administrator
    make token user=<uuid> roles=client,admin    # any user and roles

Prints only the token, so `TOKEN=$(make -s token)` works; paste it in Swagger's Authorize. The key
pair is made on first use and kept in .local/ (git-ignored); its public half is served by the
Gateway stand-in in compose.yaml, which the API checks tokens against.
"""

import argparse
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from review_service.auth import AUDIENCE
from review_service.config import settings, token_issuer

ROOT = Path(__file__).resolve().parent.parent
KEY_FILE = ROOT / ".local" / "gateway-key.pem"
JWKS_FILE = ROOT / "mocks" / "gateway" / "__files" / "jwks.json"
KEY_ID = "local-dev"
DEMO_USER = UUID("6b0f6a5e-2c1d-4e8b-9a37-5d2f1c0b7e41")


def signing_key() -> rsa.RSAPrivateKey:
    """This machine's key pair, made on first use; (re)publishes the public half as a JWKS."""
    if KEY_FILE.exists():
        key = serialization.load_pem_private_key(KEY_FILE.read_bytes(), password=None)
        assert isinstance(key, rsa.RSAPrivateKey)
    else:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        KEY_FILE.parent.mkdir(exist_ok=True)
        KEY_FILE.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    public = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    JWKS_FILE.parent.mkdir(exist_ok=True)
    JWKS_FILE.write_text(
        json.dumps({"keys": [{**public, "kid": KEY_ID, "alg": "RS256", "use": "sig"}]})
    )
    return key


def mint(user_id: UUID = DEMO_USER, roles: str = "client") -> str:
    """A token with the claims G4's tokens carry, valid for 1 hour."""
    now = datetime.now(UTC)
    claims = {
        "iss": token_issuer(),
        "aud": AUDIENCE,
        "sub": str(user_id),
        "roles": roles,
        "iat": now,
        "exp": now + timedelta(hours=1),
    }
    return jwt.encode(claims, signing_key(), algorithm="RS256", headers={"kid": KEY_ID})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--user", type=UUID, default=DEMO_USER, help="the user's id (sub)")
    parser.add_argument("--roles", default="client", help="comma-separated: client, admin, ...")
    parser.add_argument("--keys-only", action="store_true", help="only make the key pair")
    args = parser.parse_args()

    if not settings.gateway_url:
        sys.exit("GATEWAY_URL is not set. Use ENV=local (config/local.env sets it).")
    if args.keys_only:
        signing_key()
        return
    print(mint(args.user, args.roles))
    print(f"user {args.user}, roles {args.roles!r}, valid for 1 hour", file=sys.stderr)


if __name__ == "__main__":
    main()
