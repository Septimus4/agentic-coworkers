# Foo Corp internal systems

A local copy of Foo Corp's internal tools, pre-filled with people, teams and history.

The task is in [TAKEHOME_TASK.md](TAKEHOME_TASK.md).

| System | URL | Admin login |
|---|---|---|
| Mattermost (chat) | http://localhost:8065 | `admin` / `Foo-Admin-2026!` |
| Gitea (code) | http://localhost:3000 | `foo-admin` / `Foo-Admin-2026!` |
| BookStack (wiki) | http://localhost:6875 | `admin@foo.example` / `Foo-Admin-2026!` |
| Redmine (tickets) | http://localhost:3080 | `admin` / `Foo-Admin-2026!` |

Every employee has an account, e.g. `lee.kowalski` / `Foo-User-2026!` (BookStack uses the email, `lee.kowalski@foo.example`).

## Start

Needs Docker with Compose and about 2 GB of free memory.

```sh
docker compose -p takehome up -d --wait
```

The first start restores everything from `seed/` (under a minute).

## Reset

```sh
docker compose -p takehome down -v
```
