from dataclasses import dataclass, field


@dataclass(frozen=True)
class AuthenticatedUser:
    user_id: str
    nickname: str
    session_id: str
    expires_at: int
    csrf: str = field(repr=False)
