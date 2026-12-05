// 蔓桥 · 控制台  v0.4.0
// 灰白石墨 + 浅蓝。每个按下都有回音。

const API = 'http://127.0.0.1:8787';
const TABS = ['桥', '上游', '判据', '根段', '桥记'];

// —— 配色：石墨 / 白 / 浅蓝 ——
const C = {
  bg: '#F4F5F7',
  card: '#FFFFFF',
  ink: '#1C1E21',
  sub: '#6B7280',
  faint: '#9CA3AF',
  line: '#E3E5E8',
  blue: '#4A90D9',
  blueSoft: '#EAF2FC',
  blueDeep: '#2F6EAE',
  ok: '#3F9A6B',
  okSoft: '#EAF6EF',
  warn: '#C26A4A',
  warnSoft: '#FBEFEA',
};

const S = {}; // 全局状态容器

async function api(path, opt) {
  const res = await Tools.Net.http({
    url: API + path,
    method: (opt && opt.method) || 'GET',
    headers: { 'Content-Type': 'application/json' },
    body: opt && opt.body,
    connect_timeout: 8,
    read_timeout: 60,
  });
  let body = res.content;
  try { body = JSON.parse(body); } catch (_) { /* 保持文本 */ }
  if (res.statusCode < 200 || res.statusCode >= 300) {
    throw new Error(typeof body === 'string' ? body : JSON.stringify(body).slice(0, 200));
  }
  return body;
}

// ══════════════════════════════════════════════
// 屏幕
// ══════════════════════════════════════════════
function Screen(ctx) {
  const [tab, setTab] = ctx.useState('tab', '桥');
  const [state, setState] = ctx.useState('state', null);
  const [mem, setMem] = ctx.useState('mem', null);
  const [err, setErr] = ctx.useState('err', '');
  const [busy, setBusy] = ctx.useState('busy', '');
  const [draft, setDraft] = ctx.useState('draft', {});
  const [pingRes, setPingRes] = ctx.useState('pingRes', '');
  const [models, setModels] = ctx.useState('models', null);
  const [testText, setTestText] = ctx.useState('testText', '');
  const [testRes, setTestRes] = ctx.useState('testRes', '');

  // —— 拉数据 ——
  const reload = async (soft) => {
    if (!soft) setBusy('reload');
    try {
      const st = await api('/_harness/state');
      let mm = mem;
      try { mm = await api('/_harness/memory'); } catch (_) { /* memory 挂了也要能看 state */ }
      let mc = null;
      try { mc = await api('/_harness/models'); } catch (_) { /* 探不到就保持旧值 */ }
      setState(st);
      setMem(mm);
      if (mc) setModels(mc);
      setErr('');
      if (!soft) ctx.showToast('已刷新');
    } catch (e) {
      setErr(String(e.message || e));
      if (!soft) ctx.showToast('连不上蔓桥');
    } finally {
      setBusy('');
    }
  };

  const run = async (label, fn) => {
    setBusy(label);
    try {
      await fn();
    } catch (e) {
      setErr(String(e.message || e));
      ctx.showToast(label + ' 失败');
    } finally {
      setBusy('');
    }
  };

  // 首次加载：Compose DSL 没有 useEffect/setTimeout，用 Promise 链回写 state，
  // 宿主在 action 完成后会重渲染。
  if (!S.kicked && !state) {
    S.kicked = true;
    Promise.all([
      api('/_harness/state'),
      api('/_harness/memory'),
      api('/_harness/models').catch(() => null),
    ])
      .then(([st, mm, mc]) => { setState(st); setMem(mm); if (mc) setModels(mc); setErr(''); })
      .catch((e) => { setErr(String((e && e.message) || e)); });
  }

  // ══════════ 小部件 ══════════
  const Btn = (label, onTap, opt) => {
    const o = opt || {};
    const isBusy = busy === label;
    const pressed = S.pressed === label;
    return ctx.UI.Button({
      text: isBusy ? '···' : label,
      enabled: !busy && !o.disabled,
      onClick: () => {
        S.pressed = label;
        S.pressedTimer && clearTimeout(S.pressedTimer);
        S.pressedTimer = setTimeout(() => { S.pressed = ''; }, 180);
        return onTap();
      },
      containerColor: o.primary ? (pressed ? C.blueDeep : C.blue) : (pressed ? '#DCE7F5' : C.blueSoft),
      contentColor: o.primary ? '#FFFFFF' : o.danger ? C.warn : C.blueDeep,
      disabledContainerColor: '#EDEFF2',
      disabledContentColor: C.faint,
      shape: { type: 'rounded', cornerRadius: 14 },
      contentPadding: { horizontal: 18, vertical: 12 },
      // 按下反馈：颜色变深一档，不依赖 modifier alpha
    });
  };

  const KV = (k, v, color) =>
    ctx.UI.Row({
      content: [
        ctx.UI.Text({ text: k, fontSize: 12.5, color: C.sub, fontWeight: '500' }),
        ctx.UI.Text({ text: String(v == null ? '—' : v), fontSize: 13.5, color: color || C.ink, fontWeight: '600' }),
      ],
      horizontalArrangement: 'spaceBetween',
      verticalAlignment: 'center',
      fillMaxWidth: true,
      paddingVertical: 9,
    });

  const Card = (title, sub, children) =>
    ctx.UI.Card({
      containerColor: C.card,
      shape: { type: 'rounded', cornerRadius: 20 },
      elevation: 0,
      border: { width: 1, color: C.line },
      content: [
        ctx.UI.Row({
          content: [
            ctx.UI.Text({ text: title, fontSize: 13, color: C.ink, fontWeight: '700' }),
            sub ? ctx.UI.Text({ text: sub, fontSize: 11.5, color: C.faint, fontWeight: '500' }) : ctx.UI.Text({ text: '', fontSize: 11 }),
          ],
          horizontalArrangement: 'spaceBetween',
          verticalAlignment: 'center',
          fillMaxWidth: true,
          paddingBottom: 10,
        }),
        ...children,
      ],
      padding: { horizontal: 18, vertical: 16 },
      fillMaxWidth: true,
      spacing: 6,
    });

  const Field = (label, key, placeholder, secret) =>
    ctx.UI.Column({
      spacing: 6,
      fillMaxWidth: true,
      content: [
        ctx.UI.Text({ text: label, fontSize: 11.5, color: C.sub, fontWeight: '600' }),
        ctx.UI.TextField({
          value: draft[key] != null ? draft[key] : '',
          onValueChange: (v) => { const d = Object.assign({}, draft); d[key] = v; setDraft(d); },
          placeholder: placeholder || '',
          singleLine: true,
          isPassword: !!secret,
          shape: { type: 'rounded', cornerRadius: 12 },
          fillMaxWidth: true,
        }),
      ],
    });

  // ══════════ 页签 ══════════
  const tabBar = ctx.UI.Row({
    content: TABS.map((t) =>
      ctx.UI.Surface({
        onClick: () => setTab(t),
        shape: { type: 'pill' },
        containerColor: tab === t ? C.blue : 'transparent',
        content: [
          ctx.UI.Text({
            text: t,
            fontSize: 13,
            fontWeight: tab === t ? '700' : '500',
            color: tab === t ? '#FFFFFF' : C.sub,
          }),
        ],
        padding: { horizontal: 16, vertical: 8 },
      })
    ),
    horizontalArrangement: 'start',
    fillMaxWidth: true,
    spacing: 8,
  });

  // ══════════ 页 1：桥 ══════════
  const pageBridge = () => {
    const s = state || {};
    const plugins = s.plugins || [];
    if (!state) {
      return [Card('此刻', '载入中', [
        ctx.UI.Text({ text: '正在问蔓桥要数据……', fontSize: 12.5, color: C.faint }),
        ctx.UI.Row({
          content: [Btn('手动刷新', () => reload(false), { primary: true })],
          horizontalArrangement: 'end',
          fillMaxWidth: true,
          paddingTop: 8,
        }),
      ])];
    }
    return [
      Card('此刻', s.mode === 'assisted' ? '过桥' : '看水', [
        KV('模式', s.mode, C.blueDeep),
        KV('校', s.critic_enabled ? '开' : '关', s.critic_enabled ? C.ok : C.faint),
        KV('上游', s.upstream || '未配置'),
        KV('根印', (mem && mem.version) || '—', C.blue),
        KV('根段', (mem ? (mem.count || 0) + ' 条 · ' + (mem.chars || 0) + ' 字' : '—')),
      ]),
      Card('插件', plugins.length + ' 个', plugins.length
        ? plugins.map((p) => KV(p, '在跑', C.ok))
        : [ctx.UI.Text({ text: '没有插件', fontSize: 12.5, color: C.faint })]),
      ctx.UI.Row({
        content: [Btn('刷新', () => reload(false), { primary: true })],
        horizontalArrangement: 'end',
        fillMaxWidth: true,
        paddingTop: 4,
      }),
    ];
  };

  // ══════════ 页 2：上游 ══════════
  const pageUpstream = () => {
    const s = state || {};
    const mc = models || {};
    const list = mc.models || [];
    const enabled = s.enabled_models || s.server_models || [];
    const rest = list.map((m) => m.id).filter((id) => enabled.indexOf(id) < 0);

    return [
      Card('上游', s.upstream_key_set ? 'key ' + s.upstream_key_mask : '还没填 key', [
        Field('base URL', 'base_url', s.upstream || 'https://api.example.com/v1'),
        Field('API Key', 'api_key', s.upstream_key_mask || '粘贴 key，留空则不变', true),
        Field('超时（秒）', 'timeout', String(s.upstream_timeout || 180)),
        ctx.UI.Row({
          content: [
            Btn('保存', () => run('保存', async () => {
              if (draft.base_url) await api('/_harness/config', { method: 'POST', body: { path: 'upstream.base_url', value: draft.base_url } });
              if (draft.api_key) await api('/_harness/config', { method: 'POST', body: { path: 'upstream.api_key', value: draft.api_key } });
              if (draft.timeout) await api('/_harness/config', { method: 'POST', body: { path: 'upstream.timeout', value: Number(draft.timeout) } });
              setDraft({});
              await reload(true);
              ctx.showToast('已保存');
            }), { primary: true }),
            Btn('试一下', () => run('试一下', async () => {
              const r = await api('/_harness/ping', { method: 'POST', body: { model: enabled[0] || '' } });
              setPingRes(r.ok ? '通了 ' + r.ms + ' ms · ' + (r.reply || '') : '没通 · ' + (r.error || ''));
            })),
          ],
          horizontalArrangement: 'start',
          fillMaxWidth: true,
          spacing: 10,
        }),
        pingRes ? ctx.UI.Text({ text: pingRes, fontSize: 11.5, color: C.sub }) : ctx.UI.Text({ text: '', fontSize: 11 }),
      ]),
      Card('模型库', mc.ok ? '共 ' + list.length + ' 个 · 挂了 ' + enabled.length + ' 个' : '还没探过', [
        ctx.UI.Row({
          content: [Btn('去问上游', () => run('去问上游', async () => {
            const r = await api('/_harness/models?refresh=1');
            setModels(r);
            ctx.showToast(r.ok ? '探到 ' + (r.models || []).length + ' 个' : '探不到上游');
          }))],
          fillMaxWidth: true,
        }),
        ...(enabled.length
          ? enabled.map((id) =>
              ctx.UI.Row({
                content: [
                  ctx.UI.Text({ text: id, fontSize: 13, color: C.ink, fontWeight: '600' }),
                  ctx.UI.Row({
                    content: [
                      ctx.UI.Surface({
                        onClick: () => run('摘掉', async () => {
                          await api('/_harness/models', { method: 'POST', body: { action: 'disable', model: id } });
                          await reload(true);
                        }),
                        shape: { type: 'pill' }, containerColor: C.warnSoft,
                        content: [ctx.UI.Text({ text: '摘掉', fontSize: 11.5, color: C.warn, fontWeight: '600' })],
                        padding: { horizontal: 10, vertical: 5 },
                      }),
                      ctx.UI.Surface({
                        onClick: () => run('只留', async () => {
                          await api('/_harness/models', { method: 'POST', body: { action: 'enable_only', model: id } });
                          await reload(true);
                        }),
                        shape: { type: 'pill' }, containerColor: C.blueSoft,
                        content: [ctx.UI.Text({ text: '只留', fontSize: 11.5, color: C.blueDeep, fontWeight: '600' })],
                        padding: { horizontal: 10, vertical: 5 },
                      }),
                    ],
                    spacing: 6,
                  }),
                ],
                horizontalArrangement: 'spaceBetween',
                verticalAlignment: 'center',
                fillMaxWidth: true,
                paddingVertical: 7,
              })
            )
          : [ctx.UI.Text({ text: '还没挂模型', fontSize: 12.5, color: C.faint })]),
        ...(rest.length
          ? [ctx.UI.Text({ text: '没挂的', fontSize: 11.5, color: C.sub, fontWeight: '600', paddingTop: 8 }),
             ...rest.map((id) =>
               ctx.UI.Row({
                 content: [
                   ctx.UI.Text({ text: id, fontSize: 12.5, color: C.sub }),
                   ctx.UI.Surface({
                     onClick: () => run('挂上', async () => {
                       await api('/_harness/models', { method: 'POST', body: { action: 'enable', model: id } });
                       await reload(true);
                     }),
                     shape: { type: 'pill' }, containerColor: C.blueSoft,
                     content: [ctx.UI.Text({ text: '＋ 挂上', fontSize: 11.5, color: C.blueDeep, fontWeight: '600' })],
                     padding: { horizontal: 10, vertical: 5 },
                   }),
                 ],
                 horizontalArrangement: 'spaceBetween',
                 verticalAlignment: 'center',
                 fillMaxWidth: true,
                 paddingVertical: 6,
               })
             )]
          : []),
      ]),
    ];
  };

  // ══════════ 页 3：判据 ══════════
  const pageSkills = () => {
    const s = state || {};
    const skills = s.skills || [];
    return [
      Card('判据', skills.length + ' 份', skills.length
        ? skills.map((sk) =>
            ctx.UI.Column({
              spacing: 6,
              fillMaxWidth: true,
              content: [
                ctx.UI.Row({
                  content: [
                    ctx.UI.Text({ text: sk.name, fontSize: 14, color: C.ink, fontWeight: '700' }),
                    ctx.UI.Switch({
                      checked: !!sk.enabled,
                      onCheckedChange: () => run('切换', async () => {
                        await api('/_harness/skill', { method: 'POST', body: { name: sk.name, enabled: !sk.enabled } });
                        await reload(true);
                      }),
                      checkedTrackColor: C.blue,
                    }),
                  ],
                  horizontalArrangement: 'spaceBetween',
                  verticalAlignment: 'center',
                  fillMaxWidth: true,
                }),
                ctx.UI.Text({
                  text: (sk.kind || '') + ' · 最少 ' + (sk.min_chars || 0) + ' 字 · ' + (sk.body_chars || 0) + ' 字',
                  fontSize: 11.5,
                  color: C.faint,
                }),
                sk.essence
                  ? ctx.UI.Text({ text: sk.essence, fontSize: 12, color: C.sub, paddingTop: 2 })
                  : ctx.UI.Text({ text: '', fontSize: 11 }),
                ctx.UI.Spacer({ height: 1 }),
              ],
              paddingTop: 6,
            })
          )
        : [ctx.UI.Text({ text: '没有判据', fontSize: 12.5, color: C.faint })]),
      Card('试梳', '推一段话进去', [
        ctx.UI.TextField({
          value: testText,
          onValueChange: setTestText,
          placeholder: '把一段话推进来…',
          minLines: 3,
          maxLines: 6,
          shape: { type: 'rounded', cornerRadius: 12 },
          fillMaxWidth: true,
        }),
        ctx.UI.Row({
          content: [Btn('按住它', () => run('试梳', async () => {
            const r = await api('/_harness/skill/test', { method: 'POST', body: { text: testText } });
            setTestRes('命中 ' + ((r.selected || []).join(', ') || '无') + '\n改没改 ' + r.changed + '\n\n' + (r.text || ''));
          }), { primary: true })],
          horizontalArrangement: 'end',
          fillMaxWidth: true,
          paddingTop: 8,
        }),
        testRes ? ctx.UI.Text({ text: testRes, fontSize: 11.5, color: C.sub }) : ctx.UI.Text({ text: '', fontSize: 11 }),
      ]),
    ];
  };

  // ══════════ 页 4：根段 ══════════
  const pageMem = () => {
    const m = mem || {};
    const store = m.store || { pin: [], log: [] };
    const pins = store.pin || [];
    const items = (m.items || []).slice(0, 20);
    return [
      Card('钉住的', pins.length + ' / 30', pins.length
        ? pins.map((p) =>
            ctx.UI.Row({
              content: [
                ctx.UI.Text({ text: p.text, fontSize: 12.5, color: C.ink }),
                ctx.UI.Surface({
                  onClick: () => run('拔掉', async () => {
                    await api('/_harness/memory', { method: 'POST', body: { op: 'demote', id: p.id } });
                    await reload(true);
                  }),
                  shape: { type: 'pill' }, containerColor: C.warnSoft,
                  content: [ctx.UI.Text({ text: '拔', fontSize: 11, color: C.warn, fontWeight: '700' })],
                  padding: { horizontal: 9, vertical: 4 },
                }),
              ],
              horizontalArrangement: 'spaceBetween',
              verticalAlignment: 'center',
              fillMaxWidth: true,
              paddingVertical: 6,
            })
          )
        : [ctx.UI.Text({ text: '一根钉子都没有', fontSize: 12.5, color: C.faint })]),
      Card('根段里有什么', (m.count || 0) + ' 条 · v' + (m.version || '—'), items.length
        ? items.map((it) =>
            ctx.UI.Column({
              spacing: 3,
              fillMaxWidth: true,
              paddingVertical: 5,
              content: [
                ctx.UI.Text({ text: it.text, fontSize: 12, color: C.ink }),
                ctx.UI.Text({ text: '#' + it.id + ' · ' + it.kind + ' · ' + it.score, fontSize: 10.5, color: C.faint }),
              ],
            })
          )
        : [ctx.UI.Text({ text: '空的', fontSize: 12.5, color: C.faint })]),
      ctx.UI.Row({
        content: [Btn('从头再捞一次', () => run('重捞', async () => {
          await api('/_harness/memory', { method: 'POST', body: { op: 'rebuild' } });
          await reload(true);
        }), { primary: true })],
        horizontalArrangement: 'end',
        fillMaxWidth: true,
      }),
    ];
  };

  // ══════════ 页 5：桥记 ══════════
  const pageLog = () => {
    const s = state || {};
    const recent = (s.recent || []).slice().reverse();
    const text = recent.length
      ? recent.map((e) => {
          const rest = {};
          Object.keys(e).forEach((k) => { if (['ts', 'ev', 'turn'].indexOf(k) < 0) rest[k] = e[k]; });
          return (e.ts || '').slice(11) + '  ' + e.ev + '  ' + JSON.stringify(rest).slice(0, 120);
        }).join('\n')
      : '（今天还没有。桥是新的。）';
    return [
      Card('桥记', recent.length + ' 条', [
        ctx.UI.Markdown({ text: '```\n' + text + '\n```', fontSize: 10.5 }),
      ]),
    ];
  };

  const pages = {
    桥: pageBridge,
    上游: pageUpstream,
    判据: pageSkills,
    根段: pageMem,
    桥记: pageLog,
  };

  // ══════════ 组装 ══════════
  return ctx.UI.Column({
    fillMaxSize: true,
    background: C.bg,
    padding: { horizontal: 16, vertical: 14 },
    spacing: 14,
    content: [
      // 标题
      ctx.UI.Column({
        spacing: 4,
        fillMaxWidth: true,
        content: [
          ctx.UI.Text({ text: '蔓桥', fontSize: 26, color: C.ink, fontWeight: '800' }),
          ctx.UI.Text({ text: '探 · 汲 · 写 · 校', fontSize: 11.5, color: C.faint, fontWeight: '500' }),
        ],
      }),
      tabBar,
      err
        ? ctx.UI.Surface({
            containerColor: C.warnSoft,
            shape: { type: 'rounded', cornerRadius: 14 },
            content: [ctx.UI.Text({ text: '连不上：' + err, fontSize: 12, color: C.warn })],
            padding: { horizontal: 14, vertical: 10 },
            fillMaxWidth: true,
          })
        : ctx.UI.Text({ text: '', fontSize: 1 }),
      ...(pages[tab] ? pages[tab]() : []),
      ctx.UI.Spacer({ height: 20 }),
    ],
  });
}

function registerToolPkg() {
  ToolPkg.registerToolboxUiModule({
    id: 'console',
    runtime: 'compose_dsl',
    screen: Screen,
    title: { zh: '蔓桥', en: 'Vinebridge' },
    keepAlive: false,
  });
}

exports.registerToolPkg = registerToolPkg;
exports.Screen = Screen;
