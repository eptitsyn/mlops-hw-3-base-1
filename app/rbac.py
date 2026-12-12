from enum import StrEnum

from .core import Identity


class Permission(StrEnum):
    READ_TENANT_TICKETS = "tickets:read:tenant"
    READ_OPERATOR_DOCUMENTS = "knowledge:read:operator"


ROLE_PERMISSIONS = {
    "user": frozenset(),
    "operator": frozenset(Permission),
}


def permissions(user: Identity) -> frozenset[Permission]:
    return ROLE_PERMISSIONS.get(user.role, frozenset())


def can_read_ticket(user: Identity, tenant: str, owner: str) -> bool:
    return tenant == user.tenant_id and (
        owner == user.user_id or Permission.READ_TENANT_TICKETS in permissions(user)
    )


def tenant_scopes(user: Identity) -> list[str]:
    scopes = ["tenant"]
    if Permission.READ_OPERATOR_DOCUMENTS in permissions(user):
        scopes.append("operator")
    return scopes


def can_read_document(user: Identity, scope: str | None, tenant: str | None) -> bool:
    return scope == "public" or (
        tenant == user.tenant_id and scope in tenant_scopes(user)
    )
