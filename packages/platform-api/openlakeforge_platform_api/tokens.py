"""The platform API's caller: the claims `openlakeforge_core.oidc` verified, as a `Principal`."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from openlakeforge_core import oidc
from openlakeforge_core.oidc import InvalidToken, IssuerUnavailable

from openlakeforge_platform_api.settings import Settings

__all__ = ["InvalidToken", "IssuerUnavailable", "Principal", "TokenValidator", "canonical_role"]


@dataclass(frozen=True)
class Principal:
    subject: str
    role: str | None
    email: str | None
    name: str | None
    audience: str
    # The `preferred_username` claim alone, which OpenMetadata names its users by (ADR 0021, decision 2).
    username: str | None = None
    # Dex's `federated_claims` (needs the `federated:id` scope); Polaris names the person's principal from it.
    federated_claims: Mapping[str, Any] | None = None
    # Set instead of `role` for a service principal (ADR 0021, decision 3), which holds no canonical role.
    service: str | None = None


def canonical_role(claim: Any, role_mapping: Mapping[str, tuple[str, ...]], precedence: tuple[str, ...]) -> str | None:
    """The highest canonical role whose mapped claim values the token carries, or None.

    ADR 0014: several roles are a union, and grants are monotonic, so the union
    is the highest held role. A claim may be one string or a list of them.
    """
    values = {claim} if isinstance(claim, str) else {value for value in claim or () if isinstance(value, str)}
    for role in precedence:
        if values & set(role_mapping.get(role, ())):
            return role
    return None


class TokenValidator:
    """Verifies the token, then derives the canonical role. Thread-safe."""

    def __init__(self, settings: Settings, *, timeout: float = 10.0, jwks_lifespan: float = 300.0) -> None:
        self._settings = settings
        self._verifier = oidc.TokenValidator(
            settings.issuer_url, settings.audiences, settings.ca_file, settings.jwks_url, timeout, jwks_lifespan
        )

    def validate(self, token: str) -> Principal:
        claims = self._verifier.claims(token)
        audiences = [claims["aud"]] if isinstance(claims["aud"], str) else list(claims["aud"])
        return Principal(
            subject=str(claims["sub"]),
            role=canonical_role(
                claims.get(self._settings.role_claim), self._settings.role_mapping, self._settings.precedence
            ),
            email=claims.get("email"),
            name=claims.get("preferred_username") or claims.get("name"),
            audience=next(audience for audience in audiences if audience in self._settings.audiences),
            username=claims.get("preferred_username"),
            federated_claims=claims["federated_claims"] if isinstance(claims.get("federated_claims"), dict) else None,
        )
