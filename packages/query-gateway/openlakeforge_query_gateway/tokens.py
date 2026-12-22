"""Validate the person's Dex token against the issuer's published keys, as the platform API does."""

from __future__ import annotations

import json
import ssl
import threading
import urllib.request

import jwt

# Asymmetric algorithms only: HS* would let anyone holding the public key mint a token, and `none` an unsigned one.
ALGORITHMS = ["RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"]


class InvalidToken(Exception):
    """The token is not one this gateway accepts: answered with 401."""


class IssuerUnavailable(Exception):
    """The issuer's discovery document or keys could not be read: answered with 503, never as an accepted token."""


class TokenValidator:
    """Checks signature, issuer, audience and expiry and returns the subject. Thread-safe."""

    def __init__(
        self,
        issuer_url: str,
        audiences: tuple[str, ...],
        ca_file: str | None = None,
        jwks_url: str | None = None,
        timeout: float = 10.0,
        jwks_lifespan: float = 300.0,
    ) -> None:
        self._issuer_url = issuer_url
        self._jwks_url = jwks_url
        self._audiences = list(audiences)
        self._timeout = timeout
        self._jwks_lifespan = jwks_lifespan
        self._ssl_context = ssl.create_default_context()
        if ca_file:  # added to the system roots, not instead of them
            self._ssl_context.load_verify_locations(cafile=ca_file)
        self._lock = threading.Lock()
        self._jwks: jwt.PyJWKClient | None = None

    def _discover(self) -> jwt.PyJWKClient:
        with self._lock:
            if self._jwks is not None:
                return self._jwks
            if self._jwks_url:
                # An in-cluster URL for issuers whose public name pods cannot reach; `iss` is still checked against
                # the public issuer_url when the token is decoded.
                self._jwks = self._client(self._jwks_url)
                return self._jwks
            url = f"{self._issuer_url.rstrip('/')}/.well-known/openid-configuration"
            try:
                with urllib.request.urlopen(url, timeout=self._timeout, context=self._ssl_context) as response:
                    document = json.load(response)
            except (OSError, ValueError) as exc:
                raise IssuerUnavailable(f"cannot read {url}: {exc}") from exc
            # OIDC Discovery 1.0 section 4.3: a document naming another issuer carries that issuer's keys.
            described = isinstance(document, dict) and document.get("issuer") == self._issuer_url
            if not described or not document.get("jwks_uri"):
                raise IssuerUnavailable(f"{url} does not describe issuer {self._issuer_url}")
            # Only the key set is cached, and it expires: PyJWT's per-key cache never does, so a withdrawn key
            # would keep validating tokens until a restart.
            self._jwks = self._client(document["jwks_uri"])
            return self._jwks

    def _client(self, url: str) -> jwt.PyJWKClient:
        return jwt.PyJWKClient(
            url, lifespan=self._jwks_lifespan, timeout=self._timeout, ssl_context=self._ssl_context
        )

    def subject(self, token: str) -> str:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise InvalidToken("malformed token") from exc
        if header.get("alg") not in ALGORITHMS:
            raise InvalidToken("algorithm is not accepted")
        try:
            key = self._discover().get_signing_key_from_jwt(token)
        except jwt.PyJWKClientConnectionError as exc:
            raise IssuerUnavailable(str(exc)) from exc
        except ValueError as exc:  # PyJWT lets a JSON decode error escape for a key set that is not JSON
            raise IssuerUnavailable("the issuer key set is not valid JSON") from exc
        except jwt.PyJWTError as exc:
            raise InvalidToken("no issuer key matches the token") from exc
        try:
            claims = jwt.decode(
                token,
                key=key,
                algorithms=ALGORITHMS,
                issuer=self._issuer_url,
                audience=self._audiences,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError as exc:
            raise InvalidToken(str(exc)) from exc
        return str(claims["sub"])
