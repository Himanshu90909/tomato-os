"""Role-based access control.

Org roles are a strict hierarchy; permissions are explicit strings so each endpoint declares exactly
what it needs and tests can assert the full matrix. Team roles refine access *within* a team.

    owner  > admin > member > viewer         (organization level)
    lead   > developer > viewer              (team level)

Org owners/admins implicitly hold lead rights on every team in their org.
"""
from __future__ import annotations

from enum import IntEnum


class OrgRole(IntEnum):
    viewer = 1
    member = 2
    admin = 3
    owner = 4


class TeamRole(IntEnum):
    viewer = 1
    developer = 2
    lead = 3


# permission -> minimum org role that holds it
ORG_PERMISSIONS: dict[str, OrgRole] = {
    "org:read": OrgRole.viewer,
    "org:update": OrgRole.admin,
    "org:delete": OrgRole.owner,
    "members:read": OrgRole.viewer,
    "members:invite": OrgRole.admin,
    "members:update_role": OrgRole.admin,
    "members:remove": OrgRole.admin,
    "owners:grant": OrgRole.owner,            # promoting to / demoting from owner
    "teams:read": OrgRole.viewer,
    "teams:create": OrgRole.admin,
    "providers:read": OrgRole.viewer,
    "providers:write": OrgRole.admin,
    "routing:read": OrgRole.viewer,
    "routing:write": OrgRole.admin,
    "audit:read": OrgRole.admin,
    "traces:read": OrgRole.member,
    "analytics:read": OrgRole.viewer,
    "prompts:read": OrgRole.viewer,
    "prompts:write": OrgRole.member,
    "prompts:promote": OrgRole.admin,
    "evals:run": OrgRole.member,
}

# permission -> minimum TEAM role (org admins bypass)
TEAM_PERMISSIONS: dict[str, TeamRole] = {
    "team:read": TeamRole.viewer,
    "team:update": TeamRole.lead,
    "team:delete": TeamRole.lead,
    "team:members": TeamRole.lead,
    "keys:read": TeamRole.developer,
    "keys:create": TeamRole.developer,
    "keys:revoke": TeamRole.lead,
    "usage:read": TeamRole.viewer,
}


def org_allows(role: str | OrgRole | None, permission: str) -> bool:
    if role is None or permission not in ORG_PERMISSIONS:
        return False
    r = OrgRole[role] if isinstance(role, str) else role
    return r >= ORG_PERMISSIONS[permission]


def team_allows(org_role: str | OrgRole | None, team_role: str | TeamRole | None, permission: str) -> bool:
    if permission not in TEAM_PERMISSIONS or org_role is None:
        return False
    o = OrgRole[org_role] if isinstance(org_role, str) else org_role
    if o >= OrgRole.admin:
        return True
    if o < OrgRole.viewer or team_role is None:
        # org viewers/members only get access through an explicit team membership
        return False
    t = TeamRole[team_role] if isinstance(team_role, str) else team_role
    return t >= TEAM_PERMISSIONS[permission]
