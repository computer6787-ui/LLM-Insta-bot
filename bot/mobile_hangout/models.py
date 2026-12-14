from dataclasses import dataclass


@dataclass(frozen=True)
class Member:
    user_id: str
    username: str
    full_name: str


@dataclass(frozen=True)
class GroupMessage:
    message_id: str
    user_id: str
    text: str
    sent_at: str
    is_bot: bool
    replies_to_bot: bool
    thread_id: int = 0
    is_group: bool = True


@dataclass(frozen=True)
class InboxThread:
    thread_id: int
    is_group: bool
    members: list[Member]
    messages: list[GroupMessage]
