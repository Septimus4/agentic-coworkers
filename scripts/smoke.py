"""End-to-end smoke test through the real Mattermost: ``uv run python scripts/smoke.py``.

Posts as a seeded user, waits for the agent, clicks approval buttons through Mattermost's
own API, and checks the result in Redmine. Works with a real model or with the rule-based
stand-in (``MODEL_DEFAULT=scripted``). Exits non-zero on the first failed expectation.
"""

from __future__ import annotations

import sys
import time
from typing import Any

import httpx

MM = "http://localhost:8065/api/v4"
REDMINE = "http://localhost:3080"
USER, USER_PASSWORD = "lee.kowalski", "Foo-User-2026!"  # noqa: S105 - seeded demo account
ADMIN, ADMIN_PASSWORD = "admin", "Foo-Admin-2026!"  # noqa: S105 - seeded demo account
AGENT = "eng-oncall"
TIMEOUT = 120


def login(user: str, password: str) -> httpx.Client:
    client = httpx.Client(base_url=MM, timeout=30)
    response = client.post("/users/login", json={"login_id": user, "password": password})
    response.raise_for_status()
    client.headers["Authorization"] = f"Bearer {response.headers['Token']}"
    return client


def check(condition: bool, what: str) -> None:
    print(("  ok    " if condition else "  FAIL  ") + what)
    if not condition:
        sys.exit(1)


class Thread:
    def __init__(self, client: httpx.Client, channel_id: str, message: str) -> None:
        self.client = client
        self.root = client.post("/posts", json={"channel_id": channel_id, "message": message})
        self.root.raise_for_status()
        self.root_id = self.root.json()["id"]
        self.started = time.monotonic()

    def replies(self) -> list[dict[str, Any]]:
        data = self.client.get(f"/posts/{self.root_id}/thread").json()
        posts = [data["posts"][i] for i in data["order"] if i != self.root_id]
        return sorted(posts, key=lambda p: p["create_at"])

    def wait(self, predicate: Any, what: str) -> dict[str, Any]:
        while time.monotonic() - self.started < TIMEOUT:
            for post in self.replies():
                if predicate(post):
                    print(f"  ...   {what} after {time.monotonic() - self.started:.0f}s")
                    return post
            time.sleep(1)
        check(False, f"{what} within {TIMEOUT}s")
        raise AssertionError  # unreachable


def has_card(post: dict[str, Any]) -> bool:
    return bool(post.get("props", {}).get("attachments"))


def main() -> None:
    user, admin = login(USER, USER_PASSWORD), login(ADMIN, ADMIN_PASSWORD)
    team = admin.get("/teams/name/foo").json()["id"]

    def channel(name: str) -> str:
        return admin.get(f"/teams/{team}/channels/name/{name}").json()["id"]

    me = user.get("/users/me").json()["id"]
    admin.post(f"/channels/{channel('incidents')}/members", json={"user_id": me})

    print("1. A question answered from the source of truth")
    thread = Thread(user, channel("eng-all"), f"@{AGENT} who owns billing?")
    answer = thread.wait(lambda p: not has_card(p), "answer")
    print("        " + answer["message"].replace("\n", "\n        ")[:500])
    check("team-eng-billing" in answer["message"], "names team-eng-billing, from CODEOWNERS")

    print("2. A write needs the asker's approval, and only theirs")
    subject = f"smoke test {int(time.time())}"
    thread = Thread(
        user, channel("incidents"), f"@{AGENT} open a postmortem ticket for the {subject}."
    )
    card = thread.wait(has_card, "approval card")
    attachment = card["props"]["attachments"][0]
    fields = {f["title"]: f["value"] for f in attachment["fields"]}
    check(attachment["title"] == "tickets.create", "card names the action tickets.create")
    check(subject in str(fields), "card shows the exact arguments")

    admin.post(f"/posts/{card['id']}/actions/approve")
    time.sleep(2)
    still = next(p for p in thread.replies() if p["id"] == card["id"])
    check(has_card(still), "a click by someone else changes nothing")

    user.post(f"/posts/{card['id']}/actions/approve").raise_for_status()
    final = thread.wait(
        lambda p: p["id"] != card["id"] and not has_card(p) and p["create_at"] > card["create_at"],
        "answer after approval",
    )
    print("        " + final["message"].replace("\n", "\n        ")[:400])
    decided = next(p for p in thread.replies() if p["id"] == card["id"])
    check(f"@{USER} approved" in decided["message"], "card is replaced by who approved")

    print("3. The ticket exists once, created as the asker")
    issues = httpx.get(
        f"{REDMINE}/issues.json",
        params={"subject": f"~{subject}", "status_id": "*"},
        auth=(ADMIN, ADMIN_PASSWORD),
        timeout=30,
    ).json()["issues"]
    check(len(issues) == 1, "exactly one ticket")
    author = httpx.get(
        f"{REDMINE}/users/{issues[0]['author']['id']}.json",
        auth=(ADMIN, ADMIN_PASSWORD),
        timeout=30,
    ).json()["user"]["login"]
    check(author == USER, f"author is {USER}, not a service account")

    print("\nsmoke test passed")


if __name__ == "__main__":
    main()
