# 蔓桥 · Vinebridge — 控制流网关

> 名册（所有专有名词）见 [NAMING.md](NAMING.md)。
> **探 · 汲 · 写 · 校** —— 四段过完，话才下桥。

把「检索 → 生成 → 审查」从**模型的内部过程**，挪到**模型的门外**。

模型不再需要「记得去回忆」或者「自觉遵守 skill」，因为它根本看不见这两个动作——
代码在它前面检索完，在它后面审查完，它只负责中间那一段。

```
前端（Operit / 任何 OpenAI 兼容客户端）
   │  POST /v1/chat/completions
   ▼
┌──────────────── harness ────────────────┐
│ PLAN     模型只拿到「长期记忆 + 新消息」，吐出检索计划  │
│ RECALL   代码跑 mem.py wander，n 连跳，按预算裁剪      │
│ GENERATE 拼装后交给模型回答                            │
│ REVIEW   命中判据时，另一个模型读 skill 改写           │
│ DELIVER  切块回放成 SSE / 落 trace                     │
└────────────────────────────────────────────────────────┘
   ▼
真上游（任何 OpenAI 兼容 API）
```

## 0.4.0 新增了什么

**一、四个记忆工具 → 八个，全部注入型**

`luyi_search` / `luyi_add` / `luyi_brief` / `luyi_ingest` / `luyi_dream` / `luyi_stats` / `luyi_link` / `luyi_forget`

模型想什么时候调就什么时候调，请求不离开网关，前端看不见。`luyi_dream` 把 sleep / dream / nap / night 也做成了工具——**整理记忆不需要等夜间任务**。

**二、同一逻辑轮，探和汲只跑一次（`reuse_turn`）**

前端每执行一次工具就重发一次请求，一轮长任务可能变成几十次物理请求。现在用「最后一条 user 消息的指纹」认同一逻辑轮，探的模型调用和汲的库检索直接复用。**这一条省的是每一轮都在付的钱。**

**三、召回去噪**

- `recall_drop_questions`：短句里出现疑问词（是否/能不能/怎么/如何…）或以「理论上/假设」开头的，判为**旧问句、旧假设**，不进上下文。它们最容易让模型把陈年问题当成新任务。
- `recall_rel_score`：按相对分卡门槛，默认 0（关着），想收紧时设 0.6~0.7。
- 召回块的抬头会明说「里面若是问句或假设，那是旧事，不是本轮待办」。

**四、控制台能探上游模型了**

`GET /_harness/models` 直接问上游 `/models`，把结果列出来让你勾选；模型名不用手敲，也不用改配置文件。

**五、历史截断修了个反的**

`history_turns = 0` 以前会被当成「全部保留」，现在就是「一条都不带」——只看根段 + 新消息。想彻底断开历史，填 0。

---

## 为什么不是 skill / 工作流

skill 和工作流是「劝告」：模型可以读了不照做，做一半，或者干脆跳过。
harness 是「门」：它拿不到没有召回的上下文，也交不出没审查的答案。
**强制不来自提示词，来自进程顺序。**

## 两种模式

| mode | 行为 | 用途 |
|---|---|---|
| `record`（**看水**） | 透明代理。请求原样转发、响应逐字节回传，只把请求体落盘 | **第一次用就该是这个**。跑一轮就拿到前端真实请求体（`/_harness/latest`） |
| `assisted`（**过桥**） | 四段全跑。探 → 汲 → 写 → 校 | 正式使用 |

改 `config.json` 里 `pipeline.mode`，然后 `curl -X POST http://127.0.0.1:8787/_harness/reload`。

## 上手三步

**1. 填 config.json**

```json
"upstream": { "base_url": "https://你的中转/v1", "api_key": "sk-..." },
"pipeline": { "mode": "record" },
"server":   { "port": 8787 }
```

**2. 起服务**

```bash
cd vinebridge
bash start.sh        # 后台常驻，会话断了也不死
bash status.sh       # 看 pid / health / 最近 trace
bash stop.sh
```

**3. 前端把 API Base 改成 `http://127.0.0.1:8787/v1`**

（）

先跑 `record` 一轮，拿到真实请求体后：

```bash
python3 -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8787/_harness/latest').read().decode()[:3000])"
```

再改 `assisted`，reload，继续。

## 看日志

```
logs/trace-YYYYMMDD.jsonl   一轮一条事件：request_in / plan / recall / generate / review / deliver
logs/raw/*.json             每一轮的原始请求体，全量，不截断
GET /_harness/logs?n=50     最近事件
GET /_harness/latest        最近一次原始请求
```

一次典型的一轮：

```json
{"ev":"plan",    "ms":900,  "out":{"need":true,"queries":["炉忆 记忆结构"],"hops":2,"k":6}}
{"ev":"recall",  "ms":1431, "n":8, "chars":475, "ids":[1480,1823]}
{"ev":"review",  "ms":2100, "changed":true, "before":267, "after":210}
{"ev":"deliver", "ms":4600, "draft_chars":267, "final_chars":210, "recalled_chars":475}
```

延迟账：`plan ~1s` + `recall ~1.4s`（实测 8 条命中）+ `generate` + `review 2~4s`(仅触发时)。

## 记忆的四条路

| | 读 | 写 |
|---|---|---|
| **自动** | 探 / 汲：每轮先撒一遍网 | `auto_ingest`：每轮把原话落一笔 |
| **按需** | `luyi_search`、`luyi_brief` | `luyi_add`、`luyi_ingest` |

两条自动的管覆盖，两条按需的管取舍。自动那条不怕多，按需那条才挑。

---

## 兼容性：以后接新东西只加文件，不改 harness

三个扩展点，全部靠 `config.json` 声明，**harness.py 一行都不用动**：

### 1. 换记忆后端

只要实现这个接口，放到 `plugins/xxx.py`，把名字写进 `config.plugins`：

```python
class Plugin:
    name = "xxx"
    kind = "memory"
    def recall(self, queries, hops, k, budget_chars, min_score):
        return text, items    # items 里每项至少要有 id / text / score
```

想接向量库、RAG、别的记忆系统——写一个，装上，炉忆留着当后备。

### 2. 换/加判据

```python
class Plugin:
    name = "xxx"
    kind = "critic"
    def should(self, text) -> bool: ...
    def review(self, text, call_fn) -> (new_text, changed):
        # call_fn(payload) -> (obj, err)，可以直接拿去调模型
```

一个 critic 插件可以挂多份 skill（`config.critic.skills` 是文件列表）。
不同场景要不同判据，就写多个 critic 插件，或在一个插件里按内容分派。

### 3. 加一层拦截（工具门控 / 计费 / 改写参数）

钩子位置固定三处：`assemble()` 之前、`call_upstream_json()` 之前、`_send()` 之前。
需要 MID 层的（工具参数改写、重复调用拦截），在 `_assisted()` 里 generate 前后各有一段空地，插进去即可。

### 4. 别的协议

目前只挂 OpenAI 兼容入口（`/v1/chat/completions`），因为所有前端都支持它。
要接 Anthropic 的 `/v1/messages`，复制 `_assisted()` 的骨架，换掉请求/响应/SSE 三种形状即可——
内部状态机和插件协议完全复用。

## token 账本

**前缀顺序是省钱的全部。** 稳定 → 易变：

```
[system]  prefix.md + 长期记忆快照      ← 字节稳定，缓存断点打在这里
[history] 最近 N 轮                     ← 只追加，前缀仍稳定
[user]    「档案·本轮召回」+ 新消息      ← 每轮变，永远在最尾部
```

召回**不放在 system 里**，而是并进最后一条 user。这样召回怎么变都不会把前面的缓存打碎。

其它几条：

- **长期记忆是快照，不是实时查询**：`longterm.py` 带 content-hash 版本号 + TTL，
  内容不变 ⇒ 前缀字节不变 ⇒ 缓存一直命中。版本变了只废一次。
- **salience 排序不够**：库里最高的那批混着 HTML 实体残渣和表格分隔线。
  `_clean()` 先过筛，再按 kind 权重（偏好 > 决定 > 问题 > 事实）。
- **召回有预算**：`recall_char_budget` 硬上限，`recall_min_score` 低于阈值不拼。
  宁可不拼，也不要拿钱买噪音。
- **PLAN 的输出上锁**：JSON schema + 条数上限 + `need:false` 门。
  不放 `need` 门，模型会一边回忆一边开始回答，那一趟就白烧了。

## 已知边界（不藏）

- `assisted` 模式下若开了 critic，内部是**先收齐再回放**，首字时间 = 全量生成 + 审查。
  要低延迟就 `critic.enabled=false`，或把 `min_chars` 抬高，让短回答不被审查。
- 带 `tool_calls` 的回答**不审查**（审查模型改不了工具调用，硬改会坏）。工具结果回填后那一轮再判。
- 已接 **DeepSeek `deepseek-chat`** 实测通：一轮 `prompt=2146 / 缓存命中 1664`（77.5%），端到端 6.2 秒。
- **带固定署名行的文本不会被校**：`plugins/critic_skill.py` 里的 `SEAL_LINE` 填上你不想被改的那一行，改写时它必须在，否则整段作废。
- 长期记忆里 `note` 类默认排除（`config.longterm.kinds_exclude`），太碎，占预算不值。
- **同轮复用的失效情形**：如果你在同一轮里真改了那句话（而不是让工具跑），指纹就变了，会重新探一次。这是有意的。
- **`luyi_forget` 会归档**：描述里写了「只在他明确说这条错了的时候」，但模型仍可能误判。看到不该归档的，桥记里有 `luyi_admin op=luyi_forget`，可以改回。

## 实测（2026-12-04，DeepSeek）

```
探    1884 ms   → 3 条 query，JSON 合规
汲    1807 ms   → 11 条命中 / 781 字
写    +2.4 s    → 201 字
合计  6077 ms   prompt 2146  hit 1664  miss 482
```

那 1664 就是免费的部分：**根段 + 历史 + 汲段全部字节稳定，DeepSeek 的前缀缓存自己接上了。**
根段版本不变、召回贴在最尾部、历史只追加 —— 这三条一起，才有这个数。

## 自测

```bash
python3 tests/selftest.py
```

起 mock → 起 harness（assisted + record 两套）→ 打请求 → 查 trace → 收尾。23 项，零外部依赖。

## 目录

```
harness.py            主程序（server / pipeline / upstream / trace）
longterm.py           长期记忆快照生成（只读 DB，带版本号）
prefix.md             稳定前缀的正文（想改 AI 的行为基线就在这里改）
config.json           全部开关
plugins/memory_luyi.py    炉忆召回
plugins/critic_skill.py   skill 后置审查
tests/selftest.py         全链路自测（23 项）
tests/mock_upstream.py    假上游
start.sh / stop.sh / status.sh / switch.sh
logs/                 trace + 原始请求
```