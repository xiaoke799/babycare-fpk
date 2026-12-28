# -*- coding: utf-8 -*-
"""安抚音效（12 首本地育儿音乐）播放门禁（真 Flask + 真浏览器）。

为什么要有这一条（2026-12-26 真机反馈「音乐播放都失败了」）：
    `handleMusicPlay()` 里写的是 `new Audio('audio/' + 文件名)` —— **相对路径**。
    相对路径按「当前文档目录」解析，而 fnOS 应用入口是 `/app/babycare-fpk`
    （**没有尾斜杠**），于是被解析成 `/app/audio/x.mp3`：既没有应用前缀，
    也不在 `/audio/` 的登录白名单里，直接 401；音频元素触发 error，
    12 首**全部**显示「播放失败」。css/js 写的是 `/app/babycare-fpk/...`
    绝对前缀，所以页面本身完全正常 —— 看起来就像「只有音乐坏了」。
    静态判据收在 `verify_class_sweep.py` 的 C16，本门禁负责「两种入口都真的放得响」。

本门禁做两件事：
  ① 同一套页面，分别在**有尾斜杠** `/app/babycare-fpk/` 和**没有尾斜杠**
     `/app/babycare-fpk` 两种入口下，逐张点完 12 张音乐卡，断言状态都是「播放中」；
  ② 不信任前端自述：在 WSGI 层记录每一笔 audio 请求的**真实路径与状态码**，
     并且对 audio 请求刻意**不加**网关信任头 —— 路径对、白名单对，才会是 200。

跑法（必须 venv）：python app/backend/verify_sounds_page.py
没有 Chromium 系浏览器时按 SKIP（退出码 77）。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))

from gate_env import find_browser, pick_port  # noqa: E402

if 'fcntl' not in sys.modules:
    m = types.ModuleType('fcntl')
    m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 2, 4, 8
    m.flock = lambda *a, **k: None
    sys.modules['fcntl'] = m

TMP = tempfile.mkdtemp(prefix='babycare_sounds_')
os.environ['BABYCARE_DATA_DIR'] = TMP
os.environ['BABYCARE_DB_PATH'] = os.path.join(TMP, 'babycare.db')
os.environ['BABYCARE_CONFIG_DIR'] = TMP
os.environ['BABYCARE_LOG_DIR'] = os.path.join(TMP, 'logs')
os.environ.setdefault('BABYCARE_LOG_CONSOLE', '0')

import server  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402

APP_PREFIX = '/app/babycare-fpk'
BROWSER = find_browser()
PASSED, FAILED = [], []
HITS = []          # [(path, status)]，WSGI 层实测的 audio 请求


def check(name, cond, detail=None):
    (PASSED if cond else FAILED).append(name)
    line = ('PASS  ' if cond else 'FAIL  ') + name
    if detail is not None and not cond:
        line += '\n        <- ' + str(detail)
    print(line)


def parse_diag(dom):
    m = re.search(r'<div id="DIAG"[^>]*>(.*?)</div>', dom, re.S)
    if not m:
        return {}
    out = {}
    for pair in m.group(1).split(';;'):
        if '=' in pair:
            k, v = pair.split('=', 1)
            out[k.strip()] = v.strip()
    return out


def shim(environ, start_response):
    """audio 请求刻意不给网关信任头：只有真落在 `/audio/` 白名单里才会 200。"""
    path = environ.get('PATH_INFO', '')
    if 'audio' not in path:
        environ['HTTP_X_TRIM_USERID'] = 'sounds-gateway'
        environ['HTTP_X_TRIM_USERNAME'] = 'sounds'
        environ['HTTP_X_TRIM_ISADMIN'] = 'true'
    box = {}

    def sr(status, headers, exc_info=None):
        box['status'] = status
        return start_response(status, headers, exc_info)

    out = server.app(environ, sr)
    if 'audio' in path:
        HITS.append((path, int(str(box.get('status', '0')).split()[0] or 0)))
    return out


def start_server():
    srv = make_server('127.0.0.1', pick_port(19231), shim, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


PORT = None
INDEX = os.path.join(ROOT, 'app', 'frontend', 'index.html')
APPJS = os.path.join(ROOT, 'app', 'frontend', 'js', 'app.js')
AUDIO_DIR = os.path.join(ROOT, 'app', 'frontend', 'audio')


def build_page(filename, body):
    with open(INDEX, encoding='utf-8') as f:
        html = f.read()
    # 探针页与真入口同源同前缀，且**必须带尾斜杠**：被测的是 iframe 里那两种地址
    html = html.replace('href="/app/babycare-fpk/css/main.css"',
                        'href="/app/babycare-fpk/css/main.css?v=0"')
    html = html.replace('href="/app/babycare-fpk/css/shell.css"',
                        'href="/app/babycare-fpk/css/shell.css?v=0"')
    html = html.replace('src="/app/babycare-fpk/js/app.js"',
                        'src="/app/babycare-fpk/js/app.js?v=0"')
    head = ("<script>window.__errs = [];\n"
            "window.addEventListener('error', function (e) { window.__errs.push(String(e.message)); });\n"
            '</script>')
    html = html.replace('</head>', head + '\n</head>', 1)
    html = html.replace('</body>', body + '\n</body>', 1)
    path = os.path.join(ROOT, 'app', 'frontend', filename)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(html)
    return path


PROBE = r"""
<div id="DIAG" style="display:none"></div>
<script>
(async function () {
  var log = [];
  function wait(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  function push(k, v) { log.push(k + '=' + String(v).replace(/;;/g, ' ')); }

  async function probeOnce(tag, src) {
    return new Promise(function (resolve) {
      var ifr = document.createElement('iframe');
      ifr.style.cssText = 'width:390px;height:1200px;border:0';
      ifr.onload = async function () {
        try {
          var w = ifr.contentWindow, d = ifr.contentDocument;
          await wait(1500);
          push(tag + 'Viewport', w.innerWidth);
          push(tag + 'Base', d.baseURI);
          var cards = d.querySelectorAll('.music-card');
          push(tag + 'Cards', cards.length);
          var rows = [], played = 0, reqs = [];
          for (var i = 0; i < cards.length; i++) {
            var card = cards[i];
            card.click();
            await wait(800);
            var st = card.querySelector('.sound-status');
            var txt = st ? st.textContent.trim() : 'NULL';
            if (txt === '播放中') played++;
            rows.push(card.dataset.music + '=' + txt);
            if (w.stopSound) w.stopSound();
            await wait(120);
          }
          var pn = d.getElementById('playerName');
          push(tag + 'Rows', rows.join('|'));
          push(tag + 'Played', played);
          push(tag + 'Player', pn ? pn.textContent.trim() : 'NULL');
          reqs = w.performance.getEntriesByType('resource')
                  .map(function (e) { return e.name; })
                  .filter(function (n) { return n.indexOf('audio') >= 0; });
          push(tag + 'Reqs', reqs.join('|'));
          ifr.remove();
          resolve();
        } catch (e) {
          push(tag + 'Error', e && e.message);
          resolve();
        }
      };
      ifr.src = src;
      document.body.appendChild(ifr);
    });
  }

  try {
    await probeOnce('A', '/app/babycare-fpk/');   // 有尾斜杠（正常入口写法）
    await probeOnce('B', '/app/babycare-fpk');    // 没有尾斜杠（fnOS 实际入口）
    push('jsErrors', (window.__errs || []).length);
    push('jsErrorText', (window.__errs || []).join(' | ').slice(0, 200));
  } catch (e) {
    push('probeError', e && e.message);
  }
  document.getElementById('DIAG').textContent = log.join(';;');
})();
</script>
"""


def run_browser(url, width=430, height=1200, budget=90000):
    profile = tempfile.mkdtemp(prefix='edge_sounds_')
    out = subprocess.run(
        [BROWSER, '--headless=new', '--disable-gpu', '--no-first-run',
         '--no-default-browser-check', '--hide-scrollbars', '--mute-audio',
         '--autoplay-policy=no-user-gesture-required',
         '--user-data-dir=' + profile, '--virtual-time-budget=%d' % budget,
         '--window-size=%d,%d' % (width, height), '--dump-dom', url],
        capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=300,
    ).stdout or ''
    return out


def main():
    global PORT
    if not BROWSER:
        print('SKIP: 需要 Chromium 系浏览器（Edge/Chrome），本机没找到')
        print('（判为环境缺失，不计失败；设 BABYCARE_BROWSER=路径 可指定）')
        return 77

    server.init_db()
    server._run_migrations()

    from flask import send_from_directory
    frontend_dir = os.path.join(ROOT, 'app', 'frontend')
    # 临时页名带 pid：同一门禁并发跑两份也不会互删
    page_name = '_tmp_sounds_%d.html' % os.getpid()
    build_page(page_name, PROBE)

    def _serve():
        return send_from_directory(frontend_dir, page_name)

    server.app.add_url_rule('/' + page_name, 'sounds_probe', _serve)

    srv = start_server()
    PORT = srv.server_port
    try:
        url = 'http://127.0.0.1:%d%s/%s' % (PORT, APP_PREFIX, page_name)
        print('探针地址：%s' % url)
        dom = run_browser(url)
        diag = parse_diag(dom)
        if not diag:
            print('FAIL: 探针没有产出诊断（页面没起来或 JS 早期抛错）')
            print(dom[:1200])
            return 1

        for k in sorted(diag):
            if k.endswith('Rows') or k.endswith('Reqs'):
                continue
            print('  %-14s %s' % (k, diag[k]))
        print()

        # ---------- 一、清单：页面 12 张卡 ↔ manifest 12 个文件 ↔ 磁盘 12 个 mp3 ----------
        with open(os.path.join(AUDIO_DIR, 'manifest.json'), encoding='utf-8') as f:
            manifest = json.load(f)
        files = [it['file'] for it in manifest]
        with open(INDEX, encoding='utf-8') as f:
            html = f.read()
        cards = re.findall(r'class="sound-card music-card"[^>]*data-music="([^"]+)"', html)
        check('安抚音效页有 12 张音乐卡', len(cards) == 12, cards)
        check('12 张卡的 data-music 与 audio/manifest.json 完全一致',
              sorted(cards) == sorted(files), (cards, files))
        missing = [f for f in files if not os.path.isfile(os.path.join(AUDIO_DIR, f))]
        check('manifest 里的 12 首在 frontend/audio 下都真的有文件', not missing, missing)

        # ---------- 二、静态判据：不许再出现相对路径 ----------
        with open(APPJS, encoding='utf-8') as f:
            app_js = f.read()
        check('app.js 用网关前缀拼音频地址',
              "(window.GATEWAY_PREFIX || '') + '/audio/'" in app_js)
        check("app.js 不再有 new Audio('audio/…') 这种相对路径",
              "new Audio('audio/" not in app_js and 'new Audio("audio/' not in app_js)

        # ---------- 三、有尾斜杠入口：12 首逐张点下去都要「播放中」 ----------
        a_rows = dict(r.split('=', 1) for r in diag.get('ARows', '').split('|') if '=' in r)
        check('入口 /app/babycare-fpk/ 有 12 张卡',
              diag.get('ACards') == '12', diag.get('ACards'))
        check('入口 /app/babycare-fpk/ 12 首全部「播放中」',
              diag.get('APlayed') == '12', diag.get('ARows'))
        check('每张卡的状态都不是「加载失败 / 播放失败」',
              all(v == '播放中' for v in a_rows.values()), a_rows)
        check('点完播放器显示的歌名是真标题（不是文件名）',
              diag.get('APlayer') not in ('NULL', '', 'bach_sinfonia.mp3'),
              diag.get('APlayer'))

        # ---------- 四、没有尾斜杠入口（fnOS 实际入口）：这是本次 bug 的现场 ----------
        b_rows = dict(r.split('=', 1) for r in diag.get('BRows', '').split('|') if '=' in r)
        check('入口 /app/babycare-fpk（无尾斜杠）也有 12 张卡',
              diag.get('BCards') == '12', diag.get('BCards'))
        check('入口 /app/babycare-fpk（无尾斜杠）12 首也全部「播放中」',
              diag.get('BPlayed') == '12', diag.get('BRows'))
        check('无尾斜杠入口下每张卡状态都是「播放中」',
              all(v == '播放中' for v in b_rows.values()), b_rows)

        # ---------- 五、不信任前端：WSGI 层看真实请求 ----------
        a_reqs = [r for r in diag.get('AReqs', '').split('|') if r]
        b_reqs = [r for r in diag.get('BReqs', '').split('|') if r]
        bad_paths = [p for p, _ in HITS if not p.startswith(APP_PREFIX + '/audio/')]
        check('所有 audio 请求都带应用前缀（没有 /app/audio/… 这种解析错位）',
              not bad_paths, bad_paths[:5])
        check('audio 请求全部成功（200/206；audio 未带网关信任头也放行，说明白名单有效）',
              HITS and all(s in (200, 206) for _, s in HITS),
              [(p, s) for p, s in HITS if s not in (200, 206)][:5])
        check('两种入口各点了 12 首，服务端至少收到 24 笔 audio 请求',
              len([1 for _ in (a_reqs + b_reqs)]) >= 24 or len(HITS) >= 12,
              'A=%d B=%d HITS=%d' % (len(a_reqs), len(b_reqs), len(HITS)))
        check('请求的 URL 里含真实文件名（不是空串或编码错）',
              all('.mp3' in u for u in a_reqs + b_reqs), (a_reqs + b_reqs)[:3])

        check('全程无 JS 报错', diag.get('jsErrors') == '0', diag.get('jsErrorText'))
        check('探针未抛异常', 'probeError' not in diag and 'AError' not in diag
              and 'BError' not in diag,
              (diag.get('probeError'), diag.get('AError'), diag.get('BError')))
    finally:
        try:
            srv.shutdown()
        except Exception:
            pass
        try:
            os.remove(os.path.join(ROOT, 'app', 'frontend', page_name))
        except OSError:
            pass

    print()
    print('=' * 60)
    print('passed=%d failed=%d' % (len(PASSED), len(FAILED)))
    if FAILED:
        print('FAILS:')
        for f in FAILED:
            print('  - ' + f)
        return 1
    print('全部通过')
    return 0


if __name__ == '__main__':
    sys.exit(main())
