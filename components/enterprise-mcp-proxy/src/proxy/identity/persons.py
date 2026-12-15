"""Who a caller is, and how a person an identity provider vouches for is written in the
gateway's records.

A provider's subject names somebody only together with the provider: another realm may give the
same subject to another person. So what is written is both, `oauth:<issuer>#<subject>` for an
agent's caller and `oidc:<issuer>#<subject>` for an operator who signed in. An issuer has no
fragment, so the first `#` always ends it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

Kind = Literal["oauth", "oidc"]
# An issuer, and the subject it gave somebody.
Person = tuple[str, str]
_NAME = re.compile(r"(?:oauth|oidc):(https?://[^#]+)#(.+)", re.S)


@dataclass(frozen=True)
class CallerIdentity:
    """Authenticated caller context.

    `protocol_version` is the MCP protocol version the request declared. It is recorded in audit
    events so a run shows which revision each call used; it is never used for authorization.
    """

    user_id: str
    protocol_version: str | None = None


def person_name(kind: Kind, issuer: str, subject: str) -> str:
    """The name what this person does is recorded under."""
    return f"{kind}:{issuer}#{subject}"


def person_of(name: str) -> Person | None:
    """The issuer and subject a recorded name spells out, or None if it is not such a name."""
    match = _NAME.fullmatch(name)
    return (match[1], match[2]) if match else None


def same_person(one: str, other: str) -> bool:
    """Whether both names are of one person: the same subject at the same issuer.

    An agent's caller and an operator are recorded under different kinds of name, so this is how
    the gateway recognizes a person approving their own agent's proposal, where the realm gives
    them one subject in every client. Where it does not, the roles are what stops them
    (`AccessTokenVerifier`).
    """
    person = person_of(one)
    return person is not None and person == person_of(other)
