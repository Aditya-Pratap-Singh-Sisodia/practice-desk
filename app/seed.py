"""Idempotent demo tenant, user, workspace, and membership seeder.
Seeds two independent accounting firms and four client workspaces so reviewers can test
all multi-tenant and RBAC flows immediately without pre-baked extraction outputs."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_settings
from .models import ClientMembership, ClientWorkspace, Firm, User
from .security import hash_password

DEMO_SPEC = [
    {
        "firm_name": "Apex Advisory LLP",
        "clients": ["Juniper Transit", "Meridian Venue Works", "Cedar Fulfilment"],
        "users": [
            {
                "email": "owner@apex-demo.test",
                "full_name": "Meera Nair (Owner)",
                "role": "owner",
                "clients": [],  # owners automatically see all firm clients
            },
            {
                "email": "analyst@apex-demo.test",
                "full_name": "Rohan Kulkarni (Accountant)",
                "role": "accountant",
                "clients": ["Juniper Transit", "Meridian Venue Works", "Cedar Fulfilment"],
            },
            {
                "email": "juniper.only@apex-demo.test",
                "full_name": "Ananya Iyer (Juniper Only)",
                "role": "accountant",
                "clients": ["Juniper Transit"],
            },
            {
                "email": "client.juniper@apex-demo.test",
                "full_name": "Vikram Rao (Juniper Client User)",
                "role": "client_user",
                "clients": ["Juniper Transit"],
            },
        ],
    },
    {
        "firm_name": "Summit Tax Partners",
        "clients": ["Pine Studio"],
        "users": [
            {
                "email": "owner@summit-demo.test",
                "full_name": "Devika Sharma (Owner)",
                "role": "owner",
                "clients": [],
            },
        ],
    },
]


def ensure_demo_tenants(db: Session) -> dict[str, dict]:
    """Create demo firms, users, workspaces, and memberships if missing. Returns lookup map."""
    pwd = get_settings().demo_password
    summary: dict[str, dict] = {}

    for fspec in DEMO_SPEC:
        firm = db.scalar(select(Firm).where(Firm.name == fspec["firm_name"]))
        if not firm:
            firm = Firm(name=fspec["firm_name"])
            db.add(firm)
            db.flush()

        client_map: dict[str, ClientWorkspace] = {}
        for cname in fspec["clients"]:
            c = db.scalar(
                select(ClientWorkspace).where(
                    ClientWorkspace.firm_id == firm.id,
                    ClientWorkspace.name == cname,
                )
            )
            if not c:
                c = ClientWorkspace(firm_id=firm.id, name=cname)
                db.add(c)
                db.flush()
            client_map[cname] = c

        user_map: dict[str, User] = {}
        for uspec in fspec["users"]:
            u = db.scalar(select(User).where(User.email == uspec["email"]))
            if not u:
                u = User(
                    firm_id=firm.id,
                    email=uspec["email"],
                    full_name=uspec["full_name"],
                    password_hash=hash_password(pwd),
                    role=uspec["role"],
                )
                db.add(u)
                db.flush()
            user_map[uspec["email"]] = u

            for cname in uspec["clients"]:
                c = client_map[cname]
                exists = db.scalar(
                    select(ClientMembership).where(
                        ClientMembership.client_id == c.id,
                        ClientMembership.user_id == u.id,
                    )
                )
                if not exists:
                    db.add(ClientMembership(firm_id=firm.id, client_id=c.id, user_id=u.id))

        summary[firm.name] = {
            "firm_id": firm.id,
            "clients": {k: v.id for k, v in client_map.items()},
            "users": {k: v.id for k, v in user_map.items()},
        }

    db.commit()
    return summary
