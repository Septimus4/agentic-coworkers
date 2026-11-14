"""End-to-end smoke test through the real Mattermost: ``uv run python scripts/smoke.py``.

Posts as a seeded user, waits for the agent, clicks approval buttons through Mattermost's
own API, and checks the result in Redmine. It follows answers into direct messages where the
audience rule sends them, shares one back, and starts a skill with an emoji. Then it signs in
to the console through Keycloak as two people, checks that their roles apply and that
suspending an agent silences it.
Works with a real model or with the rule-based stand-in (``MODEL_DEFAULT=scripted``). Exits
non-zero on the first failed expectation.
"""

from __future__ import annotations

import html
import re
import sys
import time
from typing import Any

import httpx

MM = "http://localhost:8065/api/v4"
REDMINE = "http://localhost:3080"
CONSOLE = "http://localhost:8000"
OWNER = "ada.lopez"  # on the team that owns the agent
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


def console_login(user: str, password: str) -> httpx.Client:
    """Sign in to the console the way a browser does: redirect to the IdP, post the form."""
    client = httpx.Client(base_url=CONSOLE, follow_redirects=True, timeout=30)
    form = client.get("/auth/login")
    action = re.search(r'<form[^>]+action="([^"]+)"', form.text)
    assert action, "no sign-in form: is Keycloak running?"
    # Keycloak marks its cookies Secure. Browsers accept that on localhost; httpx does not.
    cookies = "; ".join(f"{c.name}={c.value}" for c in client.cookies.jar if "/realms" in c.path)
    landed = client.post(
        html.unescape(action.group(1)),
        data={"username": user, "password": password},
        headers={"Cookie": cookies},
    )
    token = re.search(r'name="csrf" value="([^"]+)"', landed.text)
    assert landed.url.port == 8000 and token, f"sign-in as {user} did not reach the console"
    client.headers["X-CSRF-Token"] = token.group(1)
    client.headers["Accept"] = "text/html"
    return client


def check(condition: bool, what: str) -> None:
    print(("  ok    " if condition else "  FAIL  ") + what)
    if not condition:
        sys.exit(1)


class Thread:
    """A message posted as the user, and what the agent says back: in the thread for everyone,
    or in a direct message to the user when the audience rule keeps it private."""

    def __init__(
        self, client: httpx.Client, channel_id: str, message: str, direct: str = ""
    ) -> None:
        self.client, self.direct = client, direct
        self.since = int(time.time() * 1000) - 1000
        self.root = client.post("/posts", json={"channel_id": channel_id, "message": message})
        self.root.raise_for_status()
        self.root_id = self.root.json()["id"]
        self.started = time.monotonic()

    def replies(self) -> list[dict[str, Any]]:
        data = self.client.get(f"/posts/{self.root_id}/thread").json()
        posts = [data["posts"][i] for i in data["order"] if i != self.root_id]
        return sorted(posts, key=lambda p: p["create_at"])

    def private(self) -> list[dict[str, Any]]:
        if not self.direct:
            return []
        data = self.client.get(f"/channels/{self.direct}/posts", params={"since": self.since})
        posts = [p for p in data.json()["posts"].values() if p["create_at"] >= self.since]
        return sorted(posts, key=lambda p: p["create_at"])

    def wait(self, predicate: Any, what: str, *, private: bool = False) -> dict[str, Any]:
        while time.monotonic() - self.started < TIMEOUT:
            for post in self.private() if private else self.replies():
                if predicate(post):
                    print(f"  ...   {what} after {time.monotonic() - self.started:.0f}s")
                    return post
            time.sleep(1)
        check(False, f"{what} within {TIMEOUT}s")
        raise AssertionError  # unreachable

    def wait_anywhere(self, predicate: Any, what: str) -> tuple[dict[str, Any], bool]:
        """In the thread or in the direct message, whichever the audience rule chose."""
        while time.monotonic() - self.started < TIMEOUT:
            for is_private, posts in ((False, self.replies()), (True, self.private())):
                for post in posts:
                    if predicate(post):
                        where = "a direct message" if is_private else "the thread"
                        took = time.monotonic() - self.started
                        print(f"  ...   {what} in {where} after {took:.0f}s")
                        return post, is_private
            time.sleep(1)
        check(False, f"{what} within {TIMEOUT}s")
        raise AssertionError  # unreachable


def attachment(post: dict[str, Any]) -> dict[str, Any]:
    return (post.get("props", {}).get("attachments") or [{}])[0]


def has_card(post: dict[str, Any]) -> bool:
    """An approval card: it names the action in its title. Skill buttons have no title."""
    return bool(attachment(post).get("title"))


def buttons(post: dict[str, Any]) -> list[str]:
    return [a["name"] for a in attachment(post).get("actions") or []]


def main() -> None:
    user, admin = login(USER, USER_PASSWORD), login(ADMIN, ADMIN_PASSWORD)
    team = admin.get("/teams/name/foo").json()["id"]

    def channel(name: str) -> str:
        return admin.get(f"/teams/{team}/channels/name/{name}").json()["id"]

    me = user.get("/users/me").json()["id"]
    bot = admin.get(f"/users/username/{AGENT}").json()["id"]
    direct = user.post("/channels/direct", json=[me, bot]).json()["id"]
    admin.post(f"/channels/{channel('incidents')}/members", json={"user_id": me})

    print("1. An answer from code not everyone in the room can open goes to the asker alone")
    thread = Thread(user, channel("eng-all"), f"@{AGENT} who owns billing?", direct)
    answer = thread.wait(lambda p: "team-eng-billing" in p["message"], "answer", private=True)
    print("        " + answer["message"].replace("\n", "\n        ")[:500])
    check("Share in eng-all" in buttons(answer), "the direct message offers to share it")
    notice = thread.wait(lambda p: True, "notice in the thread")
    check("team-eng-billing" not in notice["message"], "the channel sees a notice, not the answer")
    user.post(f"/posts/{answer['id']}/actions/share").raise_for_status()
    shared = thread.wait(lambda p: "team-eng-billing" in p["message"], "shared answer")
    check(f"Shared here by @{USER}" in shared["message"], "shared by the asker, under their name")

    print("2. A write needs the asker's approval, and only theirs")
    subject = f"smoke test {int(time.time())}"
    thread = Thread(
        user, channel("incidents"), f"@{AGENT} open a postmortem ticket for the {subject}.", direct
    )
    card, _ = thread.wait_anywhere(has_card, "approval card")
    fields = {f["title"]: f["value"] for f in attachment(card)["fields"]}
    check(attachment(card)["title"] == "tickets.create", "card names the action tickets.create")
    check(subject in str(fields), "card shows the exact arguments")

    admin.post(f"/posts/{card['id']}/actions/approve")
    time.sleep(2)
    check(
        has_card(user.get(f"/posts/{card['id']}").json()), "a click by someone else changes nothing"
    )

    user.post(f"/posts/{card['id']}/actions/approve").raise_for_status()
    final, private = thread.wait_anywhere(
        lambda p: p["id"] != card["id"] and "issues/" in p["message"], "answer after approval"
    )
    print("        " + final["message"].replace("\n", "\n        ")[:400])
    check(private, "the eng project is members-only, so the result came privately")
    decided = user.get(f"/posts/{card['id']}").json()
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

    print("4. Skills: no prompt needed")
    thread = Thread(user, channel("eng-all"), f"@{AGENT}", direct)
    menu = thread.wait(lambda p: bool(buttons(p)), "menu")
    check("Open a ticket" in buttons(menu), "mentioned with no question, it offers its skills")
    incident = f"checkout latency is 4x since 09:10 ({subject})"
    thread = Thread(admin, channel("incidents"), incident, direct)
    thread.client = user  # the user reacts to someone else's message and follows the thread
    user.post(
        "/reactions", json={"user_id": me, "post_id": thread.root_id, "emoji_name": "ticket"}
    ).raise_for_status()
    card, _ = thread.wait_anywhere(has_card, "approval card from the :ticket: reaction")
    check(attachment(card)["title"] == "tickets.create", "the emoji started the ticket skill")
    check(f"@{USER}" in card["message"], "for the person who reacted, not the author")
    user.post(f"/posts/{card['id']}/actions/decline").raise_for_status()
    time.sleep(2)
    declined = user.get(f"/posts/{card['id']}").json()
    check(f"@{USER} declined" in declined["message"], "declined: nothing is created")

    print("5. Console: single sign-on, roles from IdP groups, and the kill switch")
    asker, owner = console_login(USER, USER_PASSWORD), console_login(OWNER, USER_PASSWORD)
    check(
        AGENT in asker.get("/agents").text, f"{USER} signs in through Keycloak and sees the agent"
    )
    check(asker.get(f"/agents/{AGENT}/edit").status_code == 403, f"{USER} cannot change it")
    check(owner.get(f"/agents/{AGENT}/edit").status_code == 200, f"{OWNER}, on its team, can")
    check(asker.get("/audit").status_code == 403, "neither is an auditor")
    run_page = re.search(r'href="(/runs/[0-9a-f-]+)"', asker.get("/runs?mine=true").text)
    check(run_page is not None, f"{USER} finds their own run")
    assert run_page is not None
    check(subject in asker.get(run_page.group(1)).text, "and reads what was said in it")
    check(
        subject not in owner.get(run_page.group(1)).text, f"{OWNER} sees the run, not its content"
    )

    owner.post(f"/agents/{AGENT}/status", data={"to": "suspended"}).raise_for_status()
    try:
        time.sleep(4)  # the surface follows the registry every two seconds
        silent = Thread(user, channel("eng-all"), f"@{AGENT} who owns billing?")
        time.sleep(8)
        check(not silent.replies(), "suspended: a mention gets no answer")
    finally:
        owner.post(f"/agents/{AGENT}/status", data={"to": "published"}).raise_for_status()
    time.sleep(4)
    thread = Thread(user, channel("eng-all"), f"@{AGENT} who owns billing?", direct)
    thread.wait(lambda p: "team-eng-billing" in p["message"], "answer after resuming", private=True)

    print("\nsmoke test passed")


if __name__ == "__main__":
    main()
