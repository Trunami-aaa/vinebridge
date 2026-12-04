# vinebridge

**A gateway that moves retrieval and review outside the model.**

Not a smarter agent. A different place to put the constraints.

---

## The problem it tries to solve

Today we steer AI with two things: prompts and workflows.

Both are *suggestions*. A model can read them and not follow, follow halfway, or skip them entirely. The more detailed you write, the more compliant it looks — until you phrase the question differently.

vinebridge changes the position instead.

**Retrieval happens before the model. Review happens after it. The model only owns the middle.**

It never receives context that wasn't retrieved, and it cannot hand back an answer that wasn't reviewed. Not because it obeys — because the pipeline leaves it no detour.

> A skill is a suggestion. This is a door.

---

## Four stages

| Stage | What happens | Visible to the model? |
|---|---|---|
| **Probe** | Gives it only a memory summary and the latest line; it returns a one-line JSON retrieval plan | yes, but it only writes JSON |
| **Draw** | Code runs the memory search, trims to budget, assembles a small stack | **no** |
| **Compose** | Assembles and calls the upstream model | this is its whole world |
| **Comb** | A second model reads your criteria and rewrites the answer | **no** |

Probe and Draw sit before the model. Comb sits after it.

---

## Four memory paths

| | Read | Write |
|---|---|---|
| **Automatic** | Probe / Draw, every turn | Every turn's raw exchange is stored |
| **On demand** | `luyi_search` — when the model asks | `luyi_add` — when the model decides it matters |

The on-demand ones are **injected tools**: the model believes it called a tool, but the request never leaves the gateway. The client never sees them.

---

## Requirements

**Any client that lets you set a custom API base URL.**

vinebridge speaks plain OpenAI-compatible HTTP. It is **not** tied to any particular app — the author tested it on [Operit](https://github.com/AAswordman/Operit) (an Android agent platform), which is why the screenshots and the edge cases in this README sound like Android problems. Cherry Studio, OpenWebUI, LobeChat, or your own script will work the same way.

You need:

- Python 3.9+ (standard library only — no pip install)
- An OpenAI-compatible upstream (base URL + key)
- A memory backend. The default one expects the `luyi` CLI in `./memanvil`. Don't have it? Either drop it in, or write a 15-line `memory` plugin — the interface is documented at the top of `plugins/memory_luyi.py`.

---

## Install

**Don't install it by hand. Give this repository to your own AI and let it do the work.**

> Read `README.md` and `config.example.json` in this repository. Install vinebridge on my machine: create `config.json` from the example, ask me for my upstream base URL and API key, make sure the memory backend path resolves, start the service on port 8787, and then verify `/health` returns ok. Tell me what you changed.

That's the whole instruction. A model that can read files and run commands will figure out the rest.

If you insist on doing it yourself:

```bash
cp config.example.json config.json    # fill in upstream.base_url / api_key
python3 harness.py                    # listens on 0.0.0.0:8787
```

Then point your client's API base at `http://127.0.0.1:8787/v1`.

**Start with `mode: "record"`.** That mode is a transparent proxy — requests pass through untouched, and the gateway only saves the request body. Run one turn, look at `logs/raw/`, and you'll see exactly what your client sends. Once that looks sane, switch to `assisted` and the four stages begin.

---

## Console

```
http://127.0.0.1:8787/console
```

`ui.html` is a single file and can also be opened directly. It shows status, per-skill switches and mounting, root-segment editing, every tunable parameter, a scratchpad to test criteria against a piece of text, and the event log.

---

## Measured

One run, one provider. Not a benchmark — a data point.

DeepSeek `deepseek-chat`, one turn:

```
Probe   1884 ms   → 3 queries
Draw    1807 ms   → 11 hits / 781 chars
Compose  +2.4 s   → 201 chars
total   6077 ms   prompt 2146   hit 1664   miss 482
```

`hit 1664` is cached input tokens — 77.5% of the prompt.

That number isn't tuned. It's *ordered*:

```
character card (rarely changes) → prefix.md (rarely changes) → root segment (changes every 10 min)
```

Stable first, volatile last. When the root segment changes, it only invalidates its own small tail — not the tens of thousands of tokens in front of it.

---

## Known limitations

These are honest, not boilerplate:

1. **Only tested against DeepSeek.** Other providers may need `fill_reasoning` tuning — some thinking modes require the assistant message to carry back `reasoning_content`, which most clients don't store. This gateway fills it in.
2. **Time-to-first-token = Probe + Draw + Compose.** Internally it buffers the full completion before replaying (so it can review it), which makes the streaming "fake". `stream_delay` only adds rhythm to the replay.
3. **Probe costs one extra full model call per turn** (1.5–2.5 s). You can disable it, or replace it with keyword extraction — quality drops.
4. **Comb only fires on long answers** (800+ chars by default). Short replies are not reviewed.
5. **Requires a client with a configurable API base URL.** No way around that.
6. **The default memory backend shells out to another project's CLI.** You can run without it — write a `memory` plugin, it's about 15 lines.

---

## Where help would be most welcome

Ordered by how much I think it matters:

1. **Other upstreams** — Anthropic `/v1/messages`, Gemini, and the various thinking-mode quirks
2. **A faster retrieval pass** — Probe being a full model call is too expensive
3. **More criteria samples** — `skills/tone.md` is one writing-style rubric; this slot can hold much more
4. **Mobile console polish** — the layout is built for a phone, but tested on very few devices
5. **Tests** — `tests/selftest.py` covers 23 cases, and not well enough

Open an issue and say hi. Rough contributions are fine — working beats pretty.

---

## License

MIT.

---

## Thanks

- **[Operit](https://github.com/AAswordman/Operit)** — the open-source Android agent platform this was built and tested on. Most of the edge cases here were its fault and its gift.
- **luyi / mem_anvil** — the default memory backend.
- Everyone who treats "the model didn't follow instructions" as an engineering problem instead of a mystery.

---

[中文说明](README.md)