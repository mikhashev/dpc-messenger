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

For an agent, take **+ Agent**, not **+ AI**: a **+ AI** chat is a plain conversation with a model,
without tools, memory or a **Sleep** button.

Use one group per project. Two projects in one chat mix their decisions, and an agent reads both.

A 1:1 chat with another *person* is for talking. It keeps no history on disk, so do project work
between people in a group, even when there are only two of you.

## 2. Set the project up

**Create the group.** If other people take part, connect to them first (**Connect to Peer** in the
sidebar): the dialog offers only connected peers. Then **+ Group**: a name, a topic, the members.

**Write the topic with care.** Every agent in the group gets it with every turn, so it is the
cheapest place to say what the project is and how you work. It also goes to a cloud model if an
agent uses one: put no secrets there. The dialog takes 200 characters; afterwards the group's creator
can write up to 15,000 in **Group Settings**. For example:

> Project: a small web shop. We talk in German, everything in the repository is in English.
> Read in this order: vision → roadmap → decisions → backlog → code → the running program → logs.
> Words we use: docs/GLOSSARY.md. Rules: docs/RULES.md.
> Anna decides. A question to her comes with an example, the options with pros and cons, and your pick.
> Start work only on "do it", "fix" or "write". Nothing is published without Anna's word.

**Group settings** and **what each agent may do** come next. Both are worth ten minutes before the
first task: an agent that cannot open the project's folder can only guess about it.

### Group Settings

Open them with the small **settings** link next to the number of members in the chat header.

| Setting | What to do with it |
|---|---|
| **Topic** | As above. Only the group's creator can change it |
| **History → Save conversation history** | Leave it on. Off means the chat is cleared on restart and no session is archived, so there is nothing to sleep on |
| **Audience** | Who this chat is for, on your computer only. It decides whether your agents may use their memory and your folders here; see [In a team](#in-a-team-memory-and-folders-are-closed-until-you-open-them) |
| **Voice → Auto Transcribe** | Turns voice messages into text, so agents can read them |
| **Members** | Add connected people; the creator can remove someone |
| **Agents** | Tick which of this computer's agents take part, then **Save**. An agent runs only on its owner's computer, so each person adds their own |
| **External agents** | Register a tag for an agent that runs outside DPC, such as Claude Code, then **Save**. The wiring is in the [External Agent Integration Guide](agent/EXTERNAL_HARNESS_INTEGRATION_GUIDE.md) |
| **Group knowledge** | The knowledge commits this group has approved |
| **Danger zone** | The creator deletes the group for everyone; a member leaves it. Each member keeps a copy of the group knowledge when the group is deleted |

### What each agent may do

Press **Firewall and Privacy Rules** in the sidebar. In the window that opens (**Firewall Access
Control**) take the tab **Agent Permissions**, press **Edit**, choose the agent under **Select
Agent**, and press **Save** at the end. **Global Settings** is the default for agents without settings
of their own; memory, skills and history settings appear only when you choose one agent.

Give an agent what the project needs and no more. None of this limits an external agent: it has the
access of the tool it runs in, so limit it there.

**1. The project's folders.** An agent starts with its own folder only. Open the rest under
**Configure Extended Paths**, at the end of the tool list:

| You want the agent to | Set |
|---|---|
| Read the project | Add the folder to **Read-Only Paths**; **Enable extended path reading** is on by default |
| Change files in it | Add the folder to **Read-Write Paths**, turn on **Enable extended path writing**, and allow the `write_file` tool. The last two are off by default |
| Find things in its documents by itself | Add the folder to **Read-Only Paths** and tick **Index** beside it |

**Index** exists only on read-only paths. To write to a folder *and* have it indexed, put it in both
lists. What indexing does and does not do:

- It takes Markdown files (`*.md`) only, in all subfolders. The agent reads code with its file tools,
  not from the index.
- It does not look at `.gitignore`: private notes in an indexed folder are indexed too. **Excluded
  Directories** skips folders by name; writing your own list replaces the default one
  (`node_modules`, `.git` and similar).
- A new folder, and files changed in it later, are indexed when the agent starts, so restart DPC
  after adding one.

Index the project's documents folder, not the whole disk: the more unrelated text is in the index,
the worse the hints.

**2. Memory.** Under **Memory Settings**:

- **Enable Memory System** lets the agent search what it knows (the `memory_search` tool): its own
  notes, the knowledge you allow it, and the indexed folders. It needs the optional `voice-memory`
  extra and an embedding model of about 2.3 GB; the panel shows the command if the extra is missing
  ([QUICK_START.md](../QUICK_START.md#optional-features)).
- **Active Recall** does that search before each answer and gives the agent short hints about what it
  found. Without it the agent has to think of searching. It works only with the memory system on.
- **Own node group** names your own other computers. A request from them counts as yours; a request
  from anyone else's computer shows you an approval card before a tool with consequences runs.

**3. Your own data.** Under **Context Access**, all off by default: **Personal Context Access** (your
profile), **Device Context Access** (your hardware and software), and **Human Knowledge Access** (the
knowledge commits you approved outside groups). A 1:1 project needs the last one, or the agent does
not see what you extracted together.

**4. Past sessions.** Under **Session History**: keep **Preserve session history on reset** on. **Include
group sessions** lets the agent read, in its 1:1 chat with you, the sessions of the groups it is in;
it is off by default. **Include group knowledge** does the same for the knowledge those groups
approved.

**5. Tools.** Each tool has its own switch under **Tool Permissions**. Be careful with `run_shell`: a
command it runs can go around the folder limits above. Leave **Allow in group chats** off for it
unless you need it there, and keep the **Command Whitelist** short, because commands on it run
without asking you.

**Check it.** Ask the agent: "Which folders can you open? Find our roadmap and tell me its first line."
A wrong path shows up now and not in the middle of a task.

### In a team, memory and folders are closed until you open them

When a group has another person's computer in it, your agent does **not** use its own memory, your
knowledge or your folders there, whatever you set above. It sees the conversation, the topic, the
group knowledge and a separate folder for this chat. This keeps your private notes out of other
people's chats, and it is the usual reason why an agent that knows the project in a 1:1 chat knows
nothing in the group.

You can change that in two ways:

- **Group Settings → Audience → Private.** The simple way: your agents get their memory and folders
  in this group as if you were alone. Everything they remember and every folder they can open may then show up in an answer
  that everybody reads. Do it with an agent made for this project, which has only the project's
  folders and none of your own data. Some things stay closed even then, because they follow who is in
  the group and not this setting: the browser does not use the sites you are signed in to, and in your
  music library and ComfyUI queue an agent sees only what it made in this chat.
- **Open one part for one circle of people**, for example only the project folders for `colleagues`.
  That opens every folder in the agent's extended paths, with or without **Index**. This is not in the window yet; it is written in `privacy_rules.json`, as described in
  [CONFIGURATION.md](CONFIGURATION.md#a-node-groups-rights-over-the-agents-memory-and-skills-adr-049).

**By members**, the default, applies the rule above; **Shared** applies it even when all computers in
the group are yours.

### Roles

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
history on its turns; the token counter next to the buttons shows how much of what the agent can keep
in mind is already used.

**Start** by saying what this session is for. In a group, call an agent with `@Name`. `@all` wakes
all of your agents in the group at once, and the external agents of the other members too, but not
the agents that live in their DPC. Use it for a question, not for a task, or several agents will do
the same work.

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

The clock has nothing to do with it. End a session when one of these is true:

- **The agent's memory for this chat is nearly full**: the token counter is close to its limit.
- **A block of work on one topic is finished**, and you want to go on in a clean chat.

That can be twice in one afternoon, or once in a week. Do it in this order:

1. **Extract Knowledge.** A model reads the conversation and proposes a **knowledge
   commit**: a topic, a summary and the entries worth keeping. If the conversation would go to a
   model outside your computer, DPC asks first.
2. **Read the proposal and vote.** Alone, you can **Edit** it before **Approve**. In a team everyone
   votes, and everyone must be online when the vote starts; silence is not consent. Up to three
   people must all agree; from four on, three quarters are enough. Approve only what
   you would want an agent to rely on in a month: a wrong entry is worse than a missing one.
3. **New Session.** The live history goes to the archive on your disk and the chat starts empty. In
   a group with several people this is a vote too: every member must say yes within 60 seconds,
   whatever the size. Agree on the time first. A member who is gone for good blocks it until the
   group's creator removes them.
4. **Sleep.** Press it right after starting the new session. The agents read the earlier, archived
   sessions and write a summary: what was decided, what is open, where the work stopped. Then nobody
   digs through old chats, and people and agents begin with the same context. DPC calls this summary
   the **morning brief**, but it comes whenever you press the button, at any hour. Whoever asked for
   the new session presses **Sleep**, and so do you when you are the only person in the group; on the
   other members' computers it starts by itself after the vote. In a 1:1 agent chat the button works
   once the chat is empty. External agents do not sleep, so give them their own notes (section 5).

What carries over, and what does not:

| | Next session |
|---|---|
| Approved knowledge commits | Agents can find them. In a group they stay with the group (**Group Settings → Group knowledge**); from a 1:1 agent chat they go to your own knowledge, which an agent reads if **Human Knowledge Access** is on |
| The summary from **Sleep** (the morning brief) | It appears in the new session's chat when the agents have finished it |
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

Give the agents access to that folder and index its documents
([section 2](#what-each-agent-may-do)), and tell them to read it at the start of a session. For an
external agent, put the list and your rules in the file its tool loads by itself (for Claude Code,
`CLAUDE.md`).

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

## 7. One session, from question to release

A made-up example with one person, a friend on another computer and two agents: *Builder* writes,
*Reviewer* checks.

1. **A new session starts.** The summary of the earlier ones is in the chat: the export works, umlauts
   in it are broken, the separator is undecided.
2. The person writes: "This session: finish the export. @Builder find out why umlauts break. Look only, do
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
9. **The export is finished, and the token counter is high.** **Extract Knowledge**: one commit about
   encodings in exports. Both people read it and approve. **New Session**, both vote yes.
10. **Sleep.** The agents sum up the earlier sessions, and the next topic starts in a clean chat where
    everyone already knows what came before.

Alone, it is the same session without step 7's friend and without the votes: you, one or two agents, and
the same order.

---

## Where to go next

- [GROUP_CHAT.md](GROUP_CHAT.md): members, votes, files, history between computers
- [DPC_AGENT_GUIDE.md](agent/DPC_AGENT_GUIDE.md): an agent's tools, memory and permissions
- [DPC_AGENT_SKILLS.md](agent/DPC_AGENT_SKILLS.md): teach an agent a procedure you repeat
- [Protocol 13](../protocol-13-public.md): the roles and rules in full
- [CONTRIBUTING.md](../CONTRIBUTING.md): working on DPC itself
