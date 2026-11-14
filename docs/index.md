---
slug: /
title: Documentation
---

# Agentic coworkers: documentation

A platform that lets any team at Foo run an AI coworker in Mattermost. It answers from Foo's
own systems with the asker's permissions, shows its sources, and changes nothing without the
person's approval.

| You want to | Read |
|---|---|
| Ask an agent, run one for your team, own a source, or audit | [User guide](USER_GUIDE.md) |
| See it working in fifteen minutes | [Demo](DEMO.md) |
| Call an agent from a script, a CLI or an IDE | [Integration API](API.md) |
| Change the platform: add a source, a policy, a model | [Developer guide](DEVELOPMENT.md) |
| Understand how it is built | [Architecture](ARCHITECTURE.md), [decisions](decisions/README.md) |
| Run it: settings, secrets, scaling, incidents | [Operations](OPERATIONS.md), [benchmark](BENCHMARK.md) |
| Know what can go wrong and what stops it | [Threat model](THREAT_MODEL.md), [safety report](SAFETY.md) |
| Read why it is designed this way, and what is missing | [Design notes](DESIGN.md), [plan](PLAN.md) |

Three rules hold everywhere:

1. An agent never knows more than the person asking, and never says more than the room may hear.
2. Every action is allowed, needs a human, or is forbidden.
3. An agent is a versioned, owned, tested artifact.
