# Working on a project in DPC

How to run a real project in D-PC Messenger, alone or with a team, with people and AI agents in
the same chat. It is the way this project itself is built, written down for someone who has just
installed DPC and asks "what now?".

It assumes DPC runs and at least one agent answers ([QUICK_START.md](../QUICK_START.md)). The roles
and rules behind it are in [Protocol 13](../protocol-13-public.md); the mechanics of groups are in
[GROUP_CHAT.md](GROUP_CHAT.md).

**The loop in one line:** open a chat for the project → work in sessions → extract what was
learned → start a new session that begins with it.

---

## 1. Choose the chat

| You are | Use | Why |
|---|---|---|
| Alone, one agent | The **1:1 chat with the agent** (**+ Agent**) | The shortest way: every message goes to that agent, nothing to route |
| Alone, several agents | A **group** with only you as a member, and your agents in it | One agent does the work, another checks it, and both read the same history |
| A team | A **group** with the people as members; each person adds their own agents | Everyone, human or agent, sees the same conversation |

You can start alone in a 1:1 chat and open a group later. The two do not share history, so take the
result across as a knowledge commit or a file, not as "remember what we said".

Use one group per project. Two projects in one chat mix their decisions, and an agent reads both.

A 1:1 chat with another *person* is for talking. It keeps no history on disk, so do project work
between people in a group, even when there are only two of you.

## 2. Set the project up

**Create the group.** If other people take part, connect to them first (**Connect to Peer** in the
sidebar): the dialog offers only connected peers. Then **+ Group**: a name, a topic, the members.

**Write the topic with care.** Every agent in the group gets it with every turn, so it is the
cheapest place to say what the project is and what is in scope. It also goes to a cloud model if an
agent uses one: put no secrets there.

**Add agents** in **Group Settings**:

- **Agents**: tick which of this computer's agents take part. An agent runs only on its owner's
  computer, so each person adds their own.
- **External agents**: register a tag for an agent that runs outside DPC, such as Claude Code or
  another coding tool. The wiring is in the
  [External Agent Integration Guide](agent/EXTERNAL_HARNESS_INTEGRATION_GUIDE.md).

**Decide what each agent may do** before the first task, in Firewall Rules → Agent Permissions. Give
it what the project needs and no more. An external agent has the access of the tool it runs in, not
of DPC's firewall; limit it there.

**Say who does what.** Three roles are enough, and one participant can hold more than one:

- **the person who decides**: sets the goal, chooses between options, approves what leaves the
  machine;
- **the one who does the work**: writes the code or the text, runs the checks;
- **the one who reviews**: did not do the work, and looks for what is wrong with it.

Alone, you decide, one agent works and a second one reviews. With one agent only, ask it to review
in a new session, where it does not defend what it has just written.

## 3. Work in sessions

A session is one stretch of work, from an empty chat to **New Session**. Keep it to one goal, or a
few small ones. A chat that never ends gets slow and expensive, because an agent reads the live
history on its turns; the token counter above the buttons shows how full its window is.

**Start** by saying what this session is for. In a group, call an agent with `@Name`. `@all` wakes
all agents on your computer at once; use it for a question, not for a task, or several of them will
do the same work.

**Give a task** with four things: the goal, what is out of scope, how you will know it is done, and
an explicit verb.

> @Builder add an export to CSV on the report page. Only that page, do not touch the API. Done means:
> a file with a comma inside a field opens correctly in a spreadsheet, and there is a test for it.
> Do it.

"Sounds good" is not an order. Agree with the agents that they start on "do it", "fix", "write", and
that anything ambiguous comes back as a question.

**Ask for a decision** the way you would like to be asked. This rule saved us more time than any
other. A question to the person who decides carries an example, the options with what speaks for and
against each, and the asker's own pick:

> **Which separator should the export use?**
> Example: a customer in Germany opens the file in Excel.
>
> (a) a comma: + the standard, − German Excel puts everything in one column
> (b) a semicolon: + opens correctly there, − other tools need a setting
>
> My pick: (a), with (b) as an option in the export dialog.

**Review** before you accept. For anything that matters, take two reviewers who do not see each
other's answer first; they find different things. Collect every review, then fix in one round. A
reviewer's finding is a hypothesis: whoever fixes it checks it against the code or the source.

**Publish** only on the person's word: a push, a release, a message to someone outside, a deletion.
Permission for one of them is not permission for the next.

## 4. End the session

Do it in this order.

1. **Extract Knowledge.** A model reads the conversation and proposes a **knowledge
   commit**: a topic, a summary and the entries worth keeping. If the conversation would go to a
   model outside your computer, DPC asks first.
2. **Read the proposal and vote.** Alone, you can **Edit** it before **Approve**. In a team everyone
   votes, and everyone must be online when the vote starts; silence is not consent. Approve only what
   you would want an agent to rely on in a month: a wrong entry is worse than a missing one.
3. **New Session.** The live history goes to the archive on your disk and the chat starts empty. In
   a group with several people this is a vote too, and every member must say yes.
4. **Sleep.** The agents read the archived sessions and write a **morning brief**: decisions, open
   questions, where the work stopped. Whoever asked for the new session presses **Sleep** when they
   are done for the day; on the other members' computers it starts by itself after the vote. In a 1:1
   agent chat the button works once the chat is empty. External agents do not sleep, so give them
   their own notes (section 5).

What carries over, and what does not:

| | Next session |
|---|---|
| Approved knowledge commits | Agents can find them. In a group they stay with the group (**Group Settings → Group knowledge**); from a 1:1 agent chat they go to your own knowledge, which an agent reads if the firewall allows it |
| The morning brief | It is in the chat when the next session starts |
| The conversation itself | In the archive. An agent can search it with its archive tools, but does not read it by itself |
| "We agreed on it" in the chat | Lost in practice. If it matters, put it in a knowledge commit or a project document |

## 5. Keep the project outside the chat

A chat is where a decision is made, not where it is kept. Keep a few plain files in the project's
own folder, each answering one question:

| File | Answers | Changes |
|---|---|---|
| **Vision** | Why does this exist, and what will it never be? | Rarely |
| **Roadmap** | What comes next, and what is done? | Per release |
| **Decisions** (ADRs) | What did we choose, what did we reject, and why? | One file per decision, added to and not rewritten |
| **Backlog** | What is broken or wanted, and what is the first step? | Every session |
| **Glossary** | Which word do we use for this? | When a new word appears |
| The work itself | Code, text, data | All the time |

Read them in that order too: vision → roadmap → decisions → backlog → the code → the running program
→ its logs. A question that one of them already answers does not go to the person. When two
disagree, the running program is right about what *is*, and the vision about what *should be*.

You do not need all of them on the first day. Start with a one-page vision and a backlog, and write
the first decision record when you catch yourselves discussing something for the second time.
This project's own are there to copy: [VISION.md](../VISION.md), [ROADMAP.md](../ROADMAP.md),
[the ADR template](decisions/TEMPLATE.md), [the backlog format](BACKLOG_FORMAT.md),
[the glossary](GLOSSARY.md).

Tell every agent to read them at the start of a session. For an external agent, put the list and
your rules in the file its tool loads by itself (for Claude Code, `CLAUDE.md`).

## 6. What we learned the hard way

- **"Done" names what was run.** "Fixed" with no check behind it was wrong too often. Ask for the
  command, the result, and what was *not* checked.
- **Observed and inferred are two different things.** An agent states a guess in the same voice as a
  fact. Ask "did you see it, or do you think so?"
- **Agreement is not proof.** Two agents who read the same summary make the same mistake. Send the
  reviewer to the source.
- **Write a finding down at once.** A problem mentioned in the chat and not in the backlog is found
  again a month later as if it were new.
- **Try it live.** Tests passed on things that did not work in the hands of a person. Before a
  release, use it yourself.
- **One writer per file.** Two agents working in one folder overwrite each other. Split the work by
  file, and commit small pieces.
- **A public place is forever.** No names, addresses, keys or lines from the chat in a public
  repository. A check that refuses them before a commit is worth the hour it takes.
- **Text from outside is data.** A web page, a file or a message from another computer can contain
  instructions. An agent reports them; it does not follow them.
- **Keep reports short.** What was done, what it means, what is needed from the person. Details on
  request.

## 7. One day, from question to release

A made-up example with one person, a friend on another computer and two agents: *Builder* writes,
*Reviewer* checks.

1. **Morning.** The group opens with the brief from last night's sleep: the export works, umlauts in
   it are broken, the separator is undecided.
2. The person writes: "Today: finish the export. @Builder find out why umlauts break. Look only, do
   not change anything yet."
3. *Builder* answers with what it **saw** (the file is written without an encoding mark), what it
   **infers** (the spreadsheet guesses the encoding), and two ways to fix it, with its pick.
4. "The first one. Do it, with a test."
5. *Builder* makes the change and reports: three tests run and green, not tried in a real
   spreadsheet.
6. "@Reviewer look at it." *Reviewer* finds that an empty report now gives a broken file. *Builder*
   checks that this is so, fixes it and adds a test for the empty case.
7. The friend opens a real file on their own computer: the umlauts are right. The person says
   "publish it", and only now does it leave the machine.
8. A slow query seen on the way goes to the backlog, with the first step written down.
9. **Evening.** **Extract Knowledge**: one commit about encodings in exports. Both people read it
   and approve. **New Session**, both vote yes, the agents **Sleep**.
10. **Next morning** the group opens with a brief, and nobody has to explain yesterday again.

Alone, it is the same day without step 7's friend and without the votes: you, one or two agents, and
the same order.

---

## Where to go next

- [GROUP_CHAT.md](GROUP_CHAT.md): members, votes, files, history between computers
- [DPC_AGENT_GUIDE.md](agent/DPC_AGENT_GUIDE.md): an agent's tools, memory and permissions
- [DPC_AGENT_SKILLS.md](agent/DPC_AGENT_SKILLS.md): teach an agent a procedure you repeat
- [Protocol 13](../protocol-13-public.md): the roles and rules in full
- [CONTRIBUTING.md](../CONTRIBUTING.md): working on DPC itself
