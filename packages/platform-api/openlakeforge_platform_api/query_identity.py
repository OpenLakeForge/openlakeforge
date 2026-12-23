"""The person's identity at the query engine, built from the bearer token the API already validated (ADR 0019, ADR 0021).

Nothing is stored: the token is the one on this request, and the engine and Polaris
authorize the person from it. What Trino is sent matches `olf query`
(tools/olf/olf/platform/query.py): `X-Trino-User` is the e-mail, and the same
token is the bearer and the Polaris extra credential.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from fastapi import HTTPException, Request

from openlakeforge_platform_api.permissions import ANONYMOUS
from openlakeforge_platform_api.tokens import Principal


@dataclass(frozen=True)
class QueryIdentity:
    user: str
    # Excluded from repr so a log line or traceback of the identity cannot carry it. Empty for the anonymous
    # principal, which sends no bearer and no extra credential.
    token: str = field(repr=False)

    @property
    def extra_credential(self) -> str:
        """The value of `X-Trino-Extra-Credential`, read by Polaris at submission."""
        return f"token={self.token}"


def query_identity(request: Request) -> QueryIdentity:
    """A route's dependency. Refuses with 404 where query is off, and with 403 when the token lacks what a query needs."""
    if not request.app.state.settings.person_query:
        raise HTTPException(status_code=404, detail="per-person query is not available on this deployment")
    principal: Principal | None = getattr(request.state, "principal", None)
    if principal is not None and principal.subject == ANONYMOUS and request.app.state.settings.anonymous_role:
        # Authentication off (ADR 0021, decision 8): no token; the catalog's own credential serves the request.
        return QueryIdentity(user=ANONYMOUS, token="")
    token: str | None = getattr(request.state, "token", None)
    if principal is None or token is None or principal.role is None:
        raise HTTPException(status_code=403, detail="no OpenLakeForge role assigned; ask a platform-admin")
    if not principal.email:
        raise HTTPException(
            status_code=403, detail="the token carries no e-mail, which Trino names you by; sign in again"
        )
    if principal.federated_claims is None:
        raise HTTPException(status_code=403, detail="the token lacks the federated claims Polaris reads; sign in again")
    return QueryIdentity(user=principal.email, token=token)


def polaris_credentials(token: str) -> dict[str, str]:
    """The extra credentials a submission carries: the person's token, read by Polaris; none without one."""
    return {"token": token} if token else {}
