#!/usr/bin/env bash
# 蔓桥重启 + 自检。改了代码或配置之后跑这个。
cd "$(dirname "$0")" || exit 1
bash stop.sh
sleep 0.5
bash start.sh
RET=$?
if [ $RET -ne 0 ]; then exit $RET; fi

echo "--- 自检 ---"
PY=$(command -v python3 2>/dev/null || echo /usr/bin/python3)
"$PY" - <<'PY'
import json, urllib.request, time
base = 'http://127.0.0.1:8787'
for _ in range(20):
    try:
        st = json.loads(urllib.request.urlopen(base + '/_harness/state', timeout=5).read().decode())
        print('state   ok')
        print('  mode  ', st.get('mode'))
        print('  upstream', st.get('upstream'), '| key', st.get('upstream_key_mask') or '(未设)')
        print('  models', st.get('server_models'))
        print('  plugins', st.get('plugins'))
        print('  skills ', [(s.get('name'), s.get('enabled')) for s in st.get('skills') or []])
        break
    except Exception as e:
        time.sleep(0.5)
else:
    print('state   FAIL')
for p in ('/console', '/ui'):
    try:
        r = urllib.request.urlopen(base + p, timeout=5)
        print('%-8s %s %d bytes' % (p, r.status, len(r.read())))
        break
    except Exception as e:
        print(p, 'FAIL', e)
PY
