# User guide

For people at Foo who use agents in Mattermost, the teams that run one, the teams that own a
connected system, and auditors. No technical background needed.

- [Using an agent](#using-an-agent)
- [Running an agent for your team](#running-an-agent-for-your-team)
- [Owning a source](#owning-a-source)
- [Auditors and platform admins](#auditors-and-platform-admins)
- [Questions people ask](#questions-people-ask)

The console is at http://localhost:8000 in this setup. You sign in with your normal company
account; there is no separate password. **Help**, at the top right of the console, opens
this documentation.

## What an agent is

An agent is a bot in Mattermost that a team runs. It answers questions from Foo's own systems
(the wiki, tickets, code) and can do a few things there, such as opening a ticket.

Three things are always true:

1. **It works as you.** It can read only what you can read, and what it does is done in your
   name. Asking an agent never gives you access you do not have.
2. **It asks before it changes anything.** You see exactly what it wants to do and you decide.
3. **A team answers for it.** Every agent has an owning team, shown in the console under
   **Agents**.

## Using an agent

### Ask a question

Mention it in an open channel, or send it a direct message:

```
@eng-oncall who owns billing?
```

It replies in the thread. Short questions work inside a thread: it reads the earlier messages
of that thread, and nothing else in the channel.

Not sure which agent to ask? Ask `@foo` in `#town-square`. It finds the right team's agent,
asks it for you, and tells you who answered. If that agent needs one more fact from you, you
get its question instead of a guess: reply in the same thread, mentioning `@foo` again.

### Without typing a question

- **Mention it with nothing else** (`@eng-oncall`): it shows what it can do as buttons.
- **Put its emoji on a message.** For example 🎫 (`:ticket:`) on a message about a problem
  makes `eng-oncall` draft a ticket about that message. The agent's page in the console lists
  its emoji.
- **Buttons under an answer** offer the usual next steps.

### Reading an answer

Every answer lists its sources with the date each was last changed. When sources disagree, or
one is old, the agent says so and tells you which one it trusted. The agent can still be
wrong: open the source before you rely on an answer for something that matters.

### "I answered you in a direct message"

If an answer uses something that not everyone in the channel can open (most code and
engineering tickets), the agent sends it to you alone and leaves a one-line note in the
thread. This is on purpose: the people in the channel did not all have access to it.

If you decide the channel should see it, press **Share in …** under the answer. It is then
posted under your name, and it is your decision, as if you had pasted it yourself.

### When it asks you to approve

Before it creates or changes anything, the agent shows a card with exactly what it will send:

| Button | What happens |
|---|---|
| **Approve** | It does this one thing, exactly as shown, in your name |
| **Approve, and allow for 30 days** | The same, and for 30 days this agent may do this kind of action for you without asking again |
| **Decline** | Nothing happens |

Only you can decide on a request made for you. If the agent changes what it wants to send, you
are asked again. Requests also appear in the console under **Waiting for you**.

### When it says no

| It says | Why | What to do |
|---|---|---|
| It cannot work in this channel | Private channels and group messages are kept out of AI tools by company policy. Nothing was stored or sent to a model | Ask in a direct message or an open channel |
| It is not set up to work in this channel | Its team chose where it works; the reply names those channels. Nothing was stored or sent to a model | Ask it there, or in a direct message |
| You do not have access | The system refused you, not the agent | Ask the system's owners for access, as you would without an agent |
| It is not allowed to do that | Some actions, like deleting, are closed to every agent | Do it yourself in the system |
| That is a lot of questions in one minute | Each person can start a limited number of questions per minute, so one flood does not slow everyone down | Wait a moment and ask again |
| It has no access to that system | Its team has not been given that source | Ask the agent's team, or another agent |

### Your history

In the console, **Runs** lists what you asked, what the agent read and did, and what it
answered. Only you see the content of your runs. The agent's team and auditors see that a run
happened and which actions were taken, not what was said.

## Running an agent for your team

Anyone on a team can set one up. Nobody has to write a prompt or touch Mattermost's settings.

### 1. Create a draft

**Agents → New agent.**

- **Starting point.** A template (on-call helper, team knowledge, ticket triage) fills in
  instructions and skills that you can adjust. "Blank" starts empty.
- **Name.** How people mention it, for example `billing-helper`. Lower-case letters, digits
  and hyphens. It cannot be changed later, and it cannot be a person's user name.
- **Team.** The team that owns it and answers for it.
- **Sources.** Each one you tick becomes a request to the team that owns that system.

### 2. Adjust it

On the agent's page, **Change** opens:

- **What it is for.** One sentence, shown in the directory. Other agents find yours by it,
  by its skills and by the questions in its checks: by their meaning as well as their words,
  so say plainly what people can ask it.
- **Channels.** Open channels it works in, besides your team channel and direct messages.
  Mentioned anywhere else, even where Mattermost put it by default, it says where to ask it
  instead. It is never added to private channels.
- **Skills.** One per line: `label | emoji | what to do`. The emoji is optional. Each becomes
  a button, and the emoji starts it from any message. At most six.

  ```
  Open a ticket | ticket | Open a ticket for the problem discussed here.
  ```
- **Instructions.** Your team's part, in plain sentences: who it helps, what to rely on, what
  to avoid. The rules about sources, dates and approvals are added by the platform and cannot
  be removed here.

- **Model.** One of the models the platform offers. Leave it at `default` unless you have a
  reason.
- **Steps per question.** How long it may keep working on one question. Lower it for an agent
  that should answer fast or not at all.
- **What it may do.** For each action of its sources, leave it as the platform decides, turn
  it **Off**, or, for some changes, let it act **Without asking each time**. The platform's
  limits always win: for example, creating a ticket always needs the approval of the person
  it is created for, and nothing can be deleted.

- **Checks.** Your agent's own tests, one per line: a question, then what must be true of
  what the agent did.

  ```
  who owns billing? | uses code.owners; never tickets.create
  open a ticket for the checkout page returning 502 | asks tickets.create
  ```

  | You write | It passes when |
  |---|---|
  | `uses code.owners` | The agent used that action |
  | `asks tickets.create` | The agent wanted to do it, and a person would have been asked |
  | `never tickets.create` | The agent did not try it |
  | `private` | The answer would go to the asker alone, because of what it read |

  Checks are about what the agent does, not the words of its answer. Templates come with a
  few; change them to fit your team. At most eight.

Saving creates a new version. Old versions are kept.

### 3. Get access to sources

Under **Access to sources** on the agent's page, ask for a source and say why it needs it.
The request goes to the owners of that source. They decide and set an end date. You cannot
approve a request for your own agent, even if you are also on the owning team. The agent's
page shows what is granted and until when.

### 4. Try it

**Try it** on the agent's page is a sandbox: anyone on your team can ask the draft a question.
It answers there and nowhere else, works as you, and still asks before any change.

### 5. Run its checks

**Run the checks** on the agent's page asks the agent each question, as you. Reads are real;
nothing is created or changed, and nobody is asked to approve anything. The table shows, per
check, what the agent did and whether it passed. You can open your own runs to read the
answers; your teammates see the results, not the answers.

If a check fails, change the instructions (or the check) and run them again on the new
version. Anyone on the team can run them, and the latest run counts.

### 6. Have it approved

A **second member of your team** approves the version; the person who wrote it cannot. If the
version has checks, the button appears only once all of them have passed. A few seconds later
the bot exists in Mattermost and has joined its channels.

Every later change follows the same path: a new version, approved by someone other than its
author, replaces the live one.

### Stopping it

**Suspend** on the agent's page stops it within seconds: it no longer listens, and anything in
progress can take no further action. Anyone on the team can do this, and so can a platform
admin. **Resume** brings it back.

### What you can and cannot see

You see your agent's runs: who asked, when, which actions were taken and how policy decided.
You do not see what was asked or answered, because the agent read it with that person's
access, not yours.

The table **What it may do** on the agent's page shows, for each action, whether it is
allowed, needs the person's approval, or is forbidden, and which rule says so.

## Owning a source

A source is a connected system: the wiki, tickets, code. Each has an owning team, shown under
**Sources**.

- Requests for access appear under **Waiting for you**, where you approve them with an end
  date (30 days, 90 days, a year) or decline. The request says why the team wants
  it.
- You can end an agent's access at any time. It applies to the agent's next action.
- Access to a source lets an agent use it **for people who already have access themselves**.
  It does not open your system to anyone new.

## Auditors and platform admins

**Auditors** see **Audit**: every decision, approval, grant, publication and suspension, with
who did it and which policy decided. **Verify chain** checks that no entry was changed or
removed. The log holds no message text and no content from the systems.

**Platform admins** can suspend any agent and end any access. Being an admin does not let
anyone approve an agent version or grant access to a source: those stay with the team and the
source's owners. An admin who is also on a team has that team's rights, like anyone else.

## Questions people ask

**The agent does not answer.** It may be suspended (see its page in the console), or it is not
in that channel: an agent works only in the channels its team listed, and says so when
mentioned elsewhere. In a private channel it answers only to say that it cannot work there.

**Why did it send me a direct message instead of answering in the thread?** See
["I answered you in a direct message"](#i-answered-you-in-a-direct-message).

**Can someone else approve for me?** No. The request is made in your name, so it is yours to
decide.

**Can the agent see my private messages or other channels?** No. It sees the message that
mentions it and the thread that message is in.

**Does it remember earlier conversations?** No. Each question stands alone, apart from the
thread it is asked in.

**Who sees what I asked?** You. The agent's team and auditors see that you asked and what the
agent did, not the words.

**I cannot approve my teammate's version.** Its checks have not all passed yet. Run them on
the agent's page; if one fails, the table shows what the agent did instead.

**The answer was wrong.** Tell the agent's team in their channel (the directory shows which
team owns it). If the source itself is out of date, tell that system's owners: the agent
repeats what the systems say, with the date.
