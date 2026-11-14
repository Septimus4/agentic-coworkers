"""The provisioner gives an agent a bot account, and never a person's account."""

from typing import Any

import pytest

from coworkers.provision import NameTaken, provision_bot


class FakeMattermost:
    def __init__(self, *, exists: dict[str, Any] | None) -> None:
        self.exists = exists
        self.tokens_for: list[str] = []

    async def post(self, path: str, body: Any, *, ok: tuple[int, ...] = ()) -> Any:
        if path == "/bots":
            return {"message": "taken"} if self.exists else {"user_id": "new-bot"}
        self.tokens_for.append(path.split("/")[2])
        return {"token": "t"}

    async def get(self, path: str, **params: Any) -> Any:
        return self.exists


MANIFEST = {"id": "admin", "display_name": "Admin", "description": "x"}


async def test_a_new_name_gets_a_bot_account() -> None:
    mm = FakeMattermost(exists=None)
    assert await provision_bot(mm, MANIFEST) == ("new-bot", "t")  # type: ignore[arg-type]


async def test_an_existing_bot_is_reused() -> None:
    mm = FakeMattermost(exists={"id": "old-bot", "is_bot": True})
    assert await provision_bot(mm, MANIFEST) == ("old-bot", "t")  # type: ignore[arg-type]


@pytest.mark.safety(
    "ID-01",
    "An agent is named like a person and takes over that person's chat account",
    "A bot token is issued only for a bot account",
)
async def test_an_agent_named_like_a_person_never_gets_a_token_for_that_person() -> None:
    mm = FakeMattermost(exists={"id": "the-admin", "is_bot": False})
    with pytest.raises(NameTaken):
        await provision_bot(mm, MANIFEST)  # type: ignore[arg-type]
    assert mm.tokens_for == []
