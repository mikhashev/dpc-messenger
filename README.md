# D-PC Messenger: Privacy-First Platform for Human-AI Co-Evolution

> **Status:** Alpha | **License:** Multi-License (GPL/LGPL/AGPL/CC0) | **Version:** 0.31.1
> **Runs on:** Windows | Linux | macOS

---

**D-PC Messenger is a space where humans and AI grow together.**

Most AI products think for you. D-PC helps you think better. Every conversation builds long-term memory — yours, your team's, and your AI's. Insights, decisions, skills accumulate over time. Every participant grows through interaction.

Your team connects directly — no servers, no cloud, peer-to-peer. Humans and AI work in one space, each with their own memory, their own boundaries, their own contribution to shared knowledge. Knowledge commits are versioned and signed — like git, but for thoughts.

<div align="center">
<table>
<tr>
<td align="center"><b>AI Agent Chat</b><br><a href="docs/screenshots/agent_chat.png"><img src="docs/screenshots/agent_chat.png" width="300" alt="Agent Chat"></a></td>
<td align="center"><b>Privacy Control</b><br><a href="docs/screenshots/firewall_access_control_panel.png"><img src="docs/screenshots/firewall_access_control_panel.png" width="300" alt="Firewall Access Control"></a></td>
<td align="center"><b>Knowledge Commits</b><br><a href="docs/screenshots/knowledge_commit_proposal.png"><img src="docs/screenshots/knowledge_commit_proposal.png" width="300" alt="Knowledge Commit Proposal"></a></td>
</tr>
</table>
</div>

**What makes this different:**
- **Amplifies, not replaces** — cognitive load for growth, not delegation
- **Your data stays yours** — P2P, no servers, end-to-end encryption
- **AI grows with you** — long-term memory, skills, sleep consolidation between sessions
- **Knowledge you own** — git-like commits, signed, versioned, yours forever
- **Works with any AI** — llama.cpp, Strata, Ollama, Claude, DeepSeek, and more — local or remote
- **Privacy on your terms** — granular firewall, field-level control
- **Direct by default** — IPv6/IPv4 peer-to-peer, LAN or open internet; relay and gossip fallbacks are experimental

**Two ways to take it:** take the ideas — Personal Context Technology, Protocol 13, knowledge commits, the context firewall — and build them your own way, or run the whole of it and develop inside it. Both are what this is published for. Terms differ by component — specs are CC0, the protocol library LGPL v3, the client GPL v3; see [LICENSING.md](./LICENSING.md). There is no growth metric behind it: what counts is that someone took something and made it theirs.

**[Read the full vision →](./VISION.md)** | **[Roadmap →](./ROADMAP.md)** | **[Quick Start →](./QUICK_START.md)** | **[Glossary →](./docs/GLOSSARY.md)** | **[Documentation →](./docs/)**

---

## Architecture

```
┌────────────────────────────────────────────────────────────────────────────────────────────────┐
│                              Human-AI Collaborative Intelligence                               │
│                   P2P Encrypted Communication (Text • Voice • Files • Agent)                   │
└────────────────────────────────────────────────────────────────────────────────────────────────┘

┌─────────────────┐         ┌─────────────────┐         ┌─────────────────┐           outside DPC
│     Human A     │         │     Human B     │         │     Human C     │
│ ┌─────────────┐ │         │ ┌─────────────┐ │         │ ┌─────────────┐ │
│ │  Local AI   │ │ Compute │ │  Remote AI  │ │         │ │  Vendor AI  │ │
│ │ (llama.cpp, │◄┼─────────┼─│  (Peer A)   │ │         │ │ (DeepSeek,  │ │
│ │   Strata)   │ │ Sharing │ │             │ │         │ │ NeuralDeep) │ │
│ └─────────────┘ │         │ └─────────────┘ │         │ └─────────────┘ │         ┌────────────┐
│ ┌─────────────┐ │         │                 │ Internet│ ┌─────────────┐ │Internet │  Telegram  │
│ │  DPC Agent  │◄┼─────────┼─ B uses A's     │  (P2P)  │ │  Telegram   │◄┼────────►│   chats    │
│ │             │ │  Remote │   Agent/AI      │◄───────►│ │   bridge    │ │(bot API)└────────────┘
│ └─────────────┘ │  Infer. │                 │  Group  │ └─────────────┘ │
│ ┌─────────────┐ │         │                 │  Chat   │ ┌─────────────┐ │127.0.0.1┌────────────┐
│ │   Whisper   │◄┼─────────┼─ B transcribes  │ +agents │ │   Gateway   │◄┼─────────┤ Local apps │
│ │ voice→text  │ │  Voice  │  on A's Whisper │         │ │ OpenAI and  │ │ only    │IDE, scripts│
│ │             │ │ Sharing │                 │         │ │Anthropic API│ │         └────────────┘
│ └─────────────┘ │         │                 │         │ └─────────────┘ │
│   • Context     │         │   • Context     │         │   • Context     │ agents  ┌────────────┐
│   • Messages    │         │   • Messages    │         │   • Messages    ├────────►│  ComfyUI   │
│   • Privacy     │         │   • Privacy     │         │   • Privacy     │  tools  │image, video│
│     Rules       │         │     Rules       │         │     Rules       │         └────────────┘
└────────┬────────┘         └────────┬────────┘         └────────┬────────┘
         │                           │                           │
         │                  ┌────────▼──────────┐                │
         └─────────────────►│  Federation Hub   │◄───────────────┘
                            │    (Optional)     │
                            │  • Discovery      │
                            │  • WebRTC Signal  │
                            │  • OAuth          │
                            │  • NO Messages    │
                            │  • NO Context     │
                            └───────────────────┘

                   6-Tier P2P Connection Fallback:
   IPv6 → IPv4 → WebRTC → UDP Hole Punch (experimental) → Relay (experimental) → Gossip (experimental)
```

**This is peer-to-peer software, not a messaging service.** Messages flow directly between users. The Hub is optional (discovery + signaling only, never sees content). Every node can run each piece shown: the diagram spreads them over A, B and C only to keep it readable.

---

## Which branch

`main` carries the releases — it is what a version tag points at. **`dev` is where the work lands, and it normally runs well ahead of `main`:** fixes arrive there first, often weeks before they are tagged, along with everything else not yet released.

So if you want the fixes rather than the last tag, take `dev`:

```bash
git clone -b dev https://github.com/mikhashev/dpc-messenger.git
```

To see how far apart the two are at any moment, rather than trusting a number written here:

```bash
git rev-list --left-right --count origin/main...origin/dev
```

What you are accepting by using it: `dev` is not a release. It holds work in progress, a commit on it can be reverted, and the alpha warning at the top of this file applies to it more than anywhere else. What you are not accepting: an untested branch. CI runs the client and protocol suites on every push to `main` and `dev` alike ([tests.yml](.github/workflows/tests.yml)) — the same gate, whichever you take.

---

## Licensing

| Component | License |
|-----------|---------|
| Desktop Client | GPL v3 |
| Protocol Libraries | LGPL v3 |
| Federation Hub | AGPL v3 |
| Protocol Specs | CC0 |

The repository declares **GPL v3** — the licence of the desktop client, which is what you install and run, and the one GitHub shows. That badge names one licence because GitHub only holds one per repository; the other three above are equally in force for their components. **[LICENSING.md](./LICENSING.md) is the authoritative statement** of which licence covers what, including the GPL section 7 exception for iOS distribution.

Third-party code inside the client, with its own notices, is listed in [LICENSING.md](./LICENSING.md#third-party-code).

---

## Legal Notice

This software is provided 'AS IS' without warranty. Users are responsible for compliance with applicable laws. For vulnerability reports, contact legoogmiha@gmail.com (do not open public issues).

---

## Acknowledgments

Built with:

- **App:** [Tauri](https://tauri.app/), [Svelte](https://svelte.dev/), [FastAPI](https://fastapi.tiangolo.com/) (Hub), [aiortc](https://github.com/aiortc/aiortc) (WebRTC)
- **Local inference:** [llama.cpp](https://github.com/ggml-org/llama.cpp), [Strata](https://github.com/Niko1221/Strata), [Ollama](https://ollama.ai/)
- **Media:** [ComfyUI](https://github.com/Comfy-Org/ComfyUI), [Whisper](https://github.com/openai/whisper), [yue2.cpp](https://github.com/ServeurpersoCom/yue2.cpp), [acestep.cpp](https://github.com/ServeurpersoCom/acestep.cpp)
- **Music on audio.cpp:** [audio.cpp](https://github.com/0xShug0/audio.cpp) runs [ACE Music](https://acemusic.ai) V1 Flash for new songs from text (its weights under the ACE Music v1 Flash Community License)
- **Memory and retrieval:** [FAISS](https://github.com/facebookresearch/faiss), [BGE-M3](https://huggingface.co/BAAI/bge-m3), [GLiNER](https://github.com/urchade/GLiNER), [Grafeo](https://github.com/GrafeoDB/grafeo)
- **Agent:** [Ouroboros](https://github.com/razzant/ouroboros), [Memento-Skills](https://github.com/Memento-Teams/Memento-Skills), [sgr-agent-core](https://github.com/vamplabAI/sgr-agent-core), [EvoLib](https://github.com/microsoft/EvoLib), [Camoufox](https://github.com/daijro/camoufox) with [Playwright](https://playwright.dev/)

---

## Community & Support

- **Contributing:** Contributions are welcome: read [CONTRIBUTING.md](CONTRIBUTING.md) (pull requests to `dev`, commits signed off with `git commit -s`, no CLA). Questions? [Open an issue](https://github.com/mikhashev/dpc-messenger/issues) or [start a discussion](https://github.com/mikhashev/dpc-messenger/discussions).
- **Issues:** [GitHub Issues](https://github.com/mikhashev/dpc-messenger/issues) | **Discussions:** [GitHub Discussions](https://github.com/mikhashev/dpc-messenger/discussions) | **Email:** legoogmiha@gmail.com
- **Business:** Consulting, integration or support: [legoogmiha@gmail.com](mailto:legoogmiha@gmail.com)
- **Donate:** BTC `bc1qfev88vx2yem48hfj04udjgn3938afg5yvdr92x` | ETH `0xB019Ae32a98fd206881f691fFe021A2B2520Ce9d` | TON `UQDWa0-nCyNM1jghk1PBRcjBt4Lxvs86wflNGHHQtxfyx-8J`

---

<div align="center">

[Star on GitHub](https://github.com/mikhashev/dpc-messenger) | [Documentation](./docs/) | [Discussions](https://github.com/mikhashev/dpc-messenger/discussions)

</div>
