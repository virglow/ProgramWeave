"""Server-selected private ticket protocols. No request can choose a store."""
from dataclasses import dataclass


@dataclass(frozen=True)
class TicketProfile:
    protocol: str
    version: str
    cookie: str
    prefix: str
    key_id: str


BETA = TicketProfile("beta", "beta.1", "pw_beta_session", "pw:beta1:", "beta")
V010 = TicketProfile("v0.1.0", "v0.1.0", "pw_v010_session", "pw:v010:", "v010")


def ticket_profile(protocol):
    for profile in (BETA, V010):
        if protocol == profile.protocol:
            return profile
    raise ValueError("unknown ticket protocol")
