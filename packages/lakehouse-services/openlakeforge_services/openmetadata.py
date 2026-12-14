"""Unified OpenMetadata client for deploy and e2e paths."""

from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .base import JsonHttpClient, ServiceClientError, TransientServiceError


def fqn_part(name: str) -> str:
    """A name as OpenMetadata writes it inside a fully qualified name: quoted when it contains a dot."""
    return f'"{name}"' if "." in name else name


class OpenMetadataError(ServiceClientError):
    """OpenMetadata-specific client error."""

    pass


class OpenMetadataTransientError(TransientServiceError):
    """OpenMetadata transient error (5xx, connection, timeout)."""

    pass


@dataclass(frozen=True)
class DataProduct:
    name: str
    display_name: str
    # Names of the domains the product belongs to; OpenMetadata 1.13 allows several.
    domains: tuple[str, ...]


class OpenMetadataClient(JsonHttpClient):
    """Unified OpenMetadata REST API client with login and request methods."""

    def login(self, email: str, password: str) -> None:
        """Log in and set bearer token on the client."""
        encoded_password = base64.b64encode(password.encode("utf-8")).decode("ascii")
        try:
            response = self.request(
                "POST",
                "/api/v1/users/login",
                json_body={"email": email, "password": encoded_password},
            )
            token = response.get("accessToken")
            if not token:
                raise OpenMetadataError(f"OpenMetadata login did not return an access token: {response}")
            self.token = token
        except ServiceClientError as exc:
            raise OpenMetadataError(f"OpenMetadata login failed: {exc}") from exc

    def register_self(self, name: str, claim: str) -> None:
        """Create the token holder's own user, as its browser sign-in would have.

        OpenMetadata creates a user only on the browser SSO callback, so a
        person who has only used the CLI is unknown to it and every request
        fails. Self-signup (`enableSelfSignup`) lets a token create exactly
        the user it names; `name` is the `preferred_username` OpenMetadata
        keys users on (ADR 0021, decision 2). A 409 means it now exists.

        The email is the one OpenMetadata derives from the raw `claim`: the
        claim itself when it holds an `@`, else `<name>@<principalDomain>`
        (SecurityUtil.findEmailFromClaims). Its own sign-in rejects a user
        whose stored email differs ("Account already exists")."""
        if "@" in claim:
            email = claim
        else:
            domain = self.request("GET", "/api/v1/system/config/authorizer")["principalDomain"]
            email = f"{name}@{domain}"
        self.request("POST", "/api/v1/users", json_body={"name": name, "email": email}, ok_statuses=(200, 201, 409))

    def list_domains(self, *, page_size: int = 100) -> list[tuple[str, str]]:
        """Every domain's name and display name, following the `paging.after` cursor to the last page."""
        return [
            (domain["name"], domain.get("displayName") or "")
            for domain in self._list_all("/api/v1/domains", {}, page_size)
        ]

    def list_data_products(self, *, page_size: int = 100) -> list[DataProduct]:
        """Every data product with the domains it belongs to, across all pages."""
        return [
            DataProduct(
                name=product["name"],
                display_name=product.get("displayName") or "",
                domains=tuple(domain["name"] for domain in product.get("domains") or []),
            )
            # `domains` is not returned unless asked for; 1.13.6's DataProductResource lists it in FIELDS.
            for product in self._list_all("/api/v1/dataProducts", {"fields": "domains"}, page_size)
        ]

    def list_entities(self, path: str, params: Mapping[str, Any], page_size: int = 100) -> list[Mapping[str, Any]]:
        """Every entity of a collection under `params`, across all pages."""
        return self._list_all(path, params, page_size)

    def _list_all(self, path: str, params: Mapping[str, Any], page_size: int) -> list[Mapping[str, Any]]:
        """Every entity of a collection, following the `paging.after` cursor to the last page."""
        entities: list[Mapping[str, Any]] = []
        after = ""
        while True:
            query: dict[str, Any] = {**params, "limit": page_size}
            if after:
                query["after"] = after
            page = self.request("GET", path, params=query)
            entities += page.get("data", [])
            after = page.get("paging", {}).get("after") or ""
            if not after:
                return entities

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, Any] | list[Any] | None = None,
        params: Mapping[str, Any] | None = None,
        ok_statuses: tuple[int, ...] = (200,),
        content_type: str = "application/json",
    ) -> Mapping[str, Any]:
        """Make an HTTP request, wrapping errors in OpenMetadataError."""
        try:
            return super().request(
                method,
                path,
                json_body=json_body,
                params=params,
                ok_statuses=ok_statuses,
                content_type=content_type,
            )
        except TransientServiceError as exc:
            raise OpenMetadataTransientError(str(exc), status=exc.status) from exc
        except ServiceClientError as exc:
            raise OpenMetadataError(str(exc), status=exc.status) from exc
