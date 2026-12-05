# vinebridge — near-infinite context for LLM chat

[中文](README.md)

**Split a conversation into stages, then move most of them outside the model.**

Not to make it smarter. To make it impossible to obey halfway — without hitting the context ceiling.

---

## It does two things at once

**1. Near-infinite context.**

Each turn, the model does not see "the whole history". It sees: **a stable prefix + a small stack of freshly retrieved memory + the last few turns.**

Everything older lives in a separate store. Each turn draws from it on demand, bounded by a budget.

By turn 200 the context is still the same size, and the bill is still the same. **Not by filling the room — by taking a small stack from the shelf onto the workbench.**

**2. Constraints in the pipeline, not in the prompt.**

Prompts and workflows are *suggestions*. A model can skip them, half-follow them, or follow them until you rephrase the question.

vinebridge changes the position instead:

> **Retrieval happens before the model. Review happens after it. The model only owns the middle.**

It never receives context that wasn't retrieved, and it cannot hand back an answer that wasn't reviewed. Not because it obeys — because the pipeline leaves it no detour.

> A skill is a suggestion. This is a door.

---

## The default four stages

| Stage | What happens | Visible to the model? |
|---|---|---|
| **Probe** | Gets only a memory summary and the latest line; returns a one-line JSON plan | yes, but it only writes JSON |
| **Draw** | Code searches memory with multi-hop, trims to budget, assembles a small stack | **no** |
| **Compose** | Assembles and calls the upstream model | this is its whole world |
| **Comb** | A second model reads your criteria and rewrites the answer | **no** |

**These four are only the default. The real structure is the stage hook.**

---

## You can build your own pipeline

This is the part worth seeing: **the pipeline is not hardcoded — it's a chain of pluggable hooks.**

Write a `plugins/xxx.py`, declare `kind = "stage"` and where it attaches, implement `run(ctx, turn_id)`:

```python
class Plugin:
    name  = "my_stage"
    kind  = "stage"
    at    = "after_generate"     # where it attaches
    order = 50                   # ordering within the same slot

    def run(self, ctx, turn_id):
        # ctx carries everything about this turn
        #   body        raw request body (mutable)
        #   prefix      stable prefix
        #   user_text   what the user just said
        #   plan        the retrieval plan Probe produced
        #   recalled    the stack Draw assembled
        #   draft       what Compose wrote
        #   final       what is about to be delivered
        ctx["final"] = transform(ctx["draft"])
        return ctx                   # returned dict flows to the next hook
```

Six slots:

```
before_probe    after_probe
after_recall    before_generate
after_generate  before_deliver
```

`before_generate` can rewrite the whole `messages` array; `after_generate` can edit `draft`; `before_deliver` can edit `final`.

**Multiple hooks may share a slot — they run in `order`.**

---

## Design notes: how this thing came about

If you want to build your own, this section is worth more than the code.

### 1. Find the single funnel

Every LLM turn eventually passes through **one function**: the one that packs system, history and tools into a request.

**Every enforceable thing must attach around that function.** Anything elsewhere is a suggestion.

Find it and you have all the leverage. Miss it and every workflow you write is decoration.

### 2. Decide who owns which segment

```
Probe   ← sees only a summary and one line, no history (cheaper, and less drift)
Draw    ← code does it; the model never knows
Compose ← the model's only ownership
Comb    ← another model, another context
```

**Each stage gets the minimum information it needs to do its one job.** Probe doesn't need to see the answer. Comb doesn't need to see the retrieval. Less information means a cheaper and more accurate stage.

### 3. Context is not how much you store — it's how much you fetch per turn

Your store can be unbounded. The context window cannot.

So the thing worth designing is the **retrieval policy**, not the store:

- Who decides what to fetch? (Default: the model writes the plan. Swap in keyword extraction for speed, at some cost in quality.)
- How much? (Hard budget. Cut when exceeded.)
- When *not* to fetch? (Small talk, pure code, single-step ops — skip entirely and save a whole model call.)
- What if the retrieval is bad? (Score below threshold → return nothing and let it answer bare. **Better nothing than noise you paid for.**)

### 4. Caching hinges on ordering, not length

Prefix caching only looks at **whether the bytes match**. One character changes and everything after it is invalidated.

So the assembly order must be: **least-changing first, most-changing last.**

```
character card → prefix.md → root segment → history → this turn's recall + new message
```

When the root segment changes, only its own small tail is invalidated — not the tens of thousands of tokens in front.

Measured: `prompt 2146 / hit 1664` — 77.5% at cache price.

### 5. Remove tools that steal the job; add one that should be pressed

When a model doesn't know what to do, it presses every button it can see. If your memory store also exposes a tool named `query_memory`, the model will never use the stack you so carefully assembled.

**Do both:**

- Remove the thief (`block_tools`)
- Add the one that should be pressed (`luyi_search` / `luyi_add`) — **injected tools**: the model believes it called something, but the request never leaves the gateway, and the client never sees them

### 6. Separate writing from reading

"Store this sentence" and "show it every turn" are two different decisions.

vinebridge splits them: **ingest** is always direct; **the root segment** (the small stack carried every turn) is curated. By default only preferences and decisions get in; everything else is recalled on demand.

---

## Four memory paths

| | Read | Write |
|---|---|---|
| **Automatic** | Probe / Draw, every turn | Raw exchange stored every turn |
| **On demand** | `luyi_search` | `luyi_add` |

---

## Requirements

**Any client that lets you set a custom API base URL.**

Plain OpenAI-compatible HTTP, not tied to any app. The author tested it on [Operit](https://github.com/AAswordman/Operit) (an Android agent platform), which is why the edge cases here sound like Android problems — Cherry Studio, OpenWebUI, LobeChat or your own script work the same way.

- Python 3.9+ (standard library only)
- An OpenAI-compatible upstream (base URL + key)
- A memory backend. The default shells out to the `luyi` CLI in `./memanvil`; without it, write a 15-line `memory` plugin — the interface is documented at the top of `plugins/memory_luyi.py`

---

## Install

**Don't do it by hand. Hand the repo to your own AI.**

> Read `README.md` and `config.example.json` in this repo. Install vinebridge on my machine: generate `config.json` from the example, ask me for my upstream base URL and key, make the memory backend path resolve, start the service on port 8787, then check that `/health` returns ok. Tell me what you changed.

That's it. A model that can read files and run commands will figure out the rest.

If you insist:

```bash
cp config.example.json config.json    # upstream.base_url / api_key
python3 harness.py                    # listens on 0.0.0.0:8787
```

Point your client's API base at `http://127.0.0.1:8787/v1`.

**Start with `mode: "record"`** — a transparent proxy that only saves the request body. Run one turn, look inside `logs/raw/`, and see exactly what your client sends. Then switch to `assisted`.

---

## Console

```
http://127.0.0.1:8787/console
```

Single file; can also be opened directly. Status, per-skill switches, root-segment editing, every tunable, a scratchpad to test criteria, and the event log.

**The upstream is editable there too**: base URL, API key (masked to `sk-…abcd` once saved; leaving the field empty does not overwrite), model name, probe model, review model, timeout. Next to it, a *ping* button that hits the upstream for real and prints the status and latency on the page.

**Your AI can change all of this.** Same HTTP surface:

```
POST /_harness/config   {"path":"upstream.base_url","value":"https://…"}
POST /_harness/config   {"path":"upstream.api_key","value":"sk-…"}
POST /_harness/config   {"path":"server.models","value":["model-name"]}
POST /_harness/ping     {"model":"model-name"}
```

So you can just tell your assistant: “switch my upstream to X, key is Y, model is Z” — and it can change it and verify it itself.

---

## Measured

One run, one provider. Not a benchmark. DeepSeek `deepseek-chat`:

```
Probe 1884 ms · Draw 1807 ms · Compose +2.4s · total 6077 ms
prompt 2146  hit 1664  miss 482
```

---

## Known limitations

1. **Only tested against DeepSeek.** Other providers may need `fill_reasoning` tuning
2. **Time-to-first-token = Probe + Draw + Compose.** It buffers before replaying (so it can review), which makes streaming "fake"
3. **Probe costs one extra full model call per turn** (1.5–2.5 s). Can be disabled
4. **Comb only fires on long answers** (800+ chars by default)
5. **Client must support a custom API base URL**
6. **Default memory backend shells out to another project's CLI** — optional

---

## Where help is most welcome

1. Other upstreams (Anthropic `/v1/messages`, Gemini, thinking-mode quirks)
2. Faster retrieval — Probe as a full model call is expensive
3. **More stage-plugin examples** — this slot is nearly empty and is the most complete extension point
4. Mobile console polish
5. Tests

Open an issue. Rough is fine — working beats pretty.

---

## License

MIT. Separate process; links no GPL code.

---

## Thanks

- **[Operit](https://github.com/AAswordman/Operit)** — the Android agent platform this was built and tested on. Most of the edge cases were its fault and its gift
- **luyi / mem_anvil** — the default memory backend
- Everyone who treats "the model didn't follow instructions" as an engineering problem instead of a mystery