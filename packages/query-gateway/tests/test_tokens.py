"""Token validation against a local issuer that serves a discovery document and a key set."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from openlakeforge_query_gateway.tokens import InvalidToken, IssuerUnavailable, TokenValidator

AUDIENCE = "openlakeforge"


class Issuer:
    def __init__(self) -> None:
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.raw: dict[str, bytes] = {}  # path suffix -> body served instead of the real one
        self.server = HTTPServer(("127.0.0.1", 0), self._handler())
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        issuer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path.endswith("openid-configuration"):
                    body: dict[str, Any] = {"issuer": issuer.url, "jwks_uri": f"{issuer.url}/keys"}
                else:
                    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(issuer.key.public_key()))
                    body = {"keys": [{**jwk, "kid": "k1", "use": "sig", "alg": "RS256"}]}
                payload = next((v for k, v in issuer.raw.items() if self.path.endswith(k)), json.dumps(body).encode())
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args: Any) -> None:
                pass

        return Handler

    def mint(self, **overrides: Any) -> str:
        now = int(time.time())
        claims = {"iss": self.url, "aud": AUDIENCE, "sub": "user-1", "iat": now, "exp": now + 300, **overrides}
        return jwt.encode(claims, self.key, algorithm="RS256", headers={"kid": "k1"})


@pytest.fixture
def issuer() -> Iterator[Issuer]:
    issuer = Issuer()
    yield issuer
    issuer.server.shutdown()
    issuer.server.server_close()


@pytest.fixture
def validator(issuer: Issuer) -> TokenValidator:
    return TokenValidator(issuer.url, (AUDIENCE,))


def test_a_valid_token_yields_its_subject(issuer: Issuer, validator: TokenValidator) -> None:
    assert validator.subject(issuer.mint()) == "user-1"


@pytest.mark.parametrize(
    "claims",
    [{"exp": 1}, {"aud": "another"}, {"iss": "http://elsewhere"}],
    ids=["expired", "wrong-audience", "wrong-issuer"],
)
def test_a_token_with_bad_claims_is_refused(issuer: Issuer, validator: TokenValidator, claims: dict[str, Any]) -> None:
    with pytest.raises(InvalidToken):
        validator.subject(issuer.mint(**claims))


def test_a_token_without_a_subject_is_refused(issuer: Issuer, validator: TokenValidator) -> None:
    now = int(time.time())
    token = jwt.encode(
        {"iss": issuer.url, "aud": AUDIENCE, "iat": now, "exp": now + 60}, issuer.key, "RS256", headers={"kid": "k1"}
    )

    with pytest.raises(InvalidToken):
        validator.subject(token)


def test_an_unsigned_token_is_refused(issuer: Issuer, validator: TokenValidator) -> None:
    def part(value: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    now = int(time.time())
    claims = {"iss": issuer.url, "aud": AUDIENCE, "sub": "user-1", "iat": now, "exp": now + 60}

    with pytest.raises(InvalidToken):
        validator.subject(f"{part({'alg': 'none', 'typ': 'JWT'})}.{part(claims)}.")


def test_a_token_signed_with_the_public_key_as_a_secret_is_refused(issuer: Issuer, validator: TokenValidator) -> None:
    public = issuer.key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    now = int(time.time())
    claims = {"iss": issuer.url, "aud": AUDIENCE, "sub": "admin", "iat": now, "exp": now + 60}

    def part(value: dict[str, Any]) -> bytes:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=")

    signing_input = part({"alg": "HS256", "typ": "JWT", "kid": "k1"}) + b"." + part(claims)
    signature = base64.urlsafe_b64encode(hmac.new(public, signing_input, hashlib.sha256).digest()).rstrip(b"=")
    forged = (signing_input + b"." + signature).decode()  # PyJWT refuses to build this token, an attacker would not

    with pytest.raises(InvalidToken):
        validator.subject(forged)


def test_an_unreachable_issuer_is_unavailable_not_accepted(issuer: Issuer) -> None:
    token = issuer.mint()
    issuer.server.shutdown()
    issuer.server.server_close()

    with pytest.raises(IssuerUnavailable):
        TokenValidator(issuer.url, (AUDIENCE,), timeout=1).subject(token)


@pytest.mark.parametrize("document", [b"[]", b"null", b"not json"])
def test_a_discovery_document_that_is_not_an_object_means_the_issuer_is_unavailable(
    issuer: Issuer, validator: TokenValidator, document: bytes
) -> None:
    issuer.raw["openid-configuration"] = document

    with pytest.raises(IssuerUnavailable):
        validator.subject(issuer.mint())


def test_a_key_set_that_is_not_json_means_the_issuer_is_unavailable(issuer: Issuer, validator: TokenValidator) -> None:
    issuer.raw["keys"] = b"<html>oops</html>"

    with pytest.raises(IssuerUnavailable):
        validator.subject(issuer.mint())


def test_a_token_signed_by_a_key_the_issuer_does_not_publish_is_invalid(
    issuer: Issuer, validator: TokenValidator
) -> None:
    now = int(time.time())
    claims = {"iss": issuer.url, "aud": AUDIENCE, "sub": "x", "iat": now, "exp": now + 60}
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    with pytest.raises(InvalidToken):
        validator.subject(jwt.encode(claims, other, algorithm="RS256", headers={"kid": "unknown"}))


def test_a_configured_key_url_replaces_discovery_and_the_public_issuer_is_still_checked(issuer: Issuer) -> None:
    # The public name is unreachable from a pod, so discovery would fail; the keys come from the in-cluster URL.
    public = "https://auth.example.test"
    validator = TokenValidator(public, (AUDIENCE,), jwks_url=f"{issuer.url}/keys")

    assert validator.subject(issuer.mint(iss=public)) == "user-1"
    with pytest.raises(InvalidToken):
        validator.subject(issuer.mint(iss=issuer.url))
