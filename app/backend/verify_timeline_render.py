# -*- coding: utf-8 -*-
"""时间线 + 首页「看某一天」—— 前端真实渲染验证（Edge 无头 + 剥前缀的离线预览服务）

为什么需要这一层：verify_timeline_expand.py 验的是**静态一致性**（DOM id 在不在、
类型表有没有这个分支、CSS 有没有这个 class）。它证明不了「跑起来真的渲染出东西」——
比如新类型进了类型表但渲染时抛错、或筛选参数没真的发出去，静态检查都是绿的。

本脚本用真实浏览器跑一遍，用探针读 DOM 与网络请求，验四件事：
  1. 时间线能渲染出条目（不是空壳 —— 空壳往往是 app.js 404，见下面的坑）
  2. 18 类的图标/标题/明细真的出现在 DOM 里，日期档与「选日期段」真的生效
  3. 类型筛选真把 type 参数发到了接口（行为验证，不是读代码猜）
  4. 首页日期条：点「昨天」整页切到回看态（文案/区块显隐/概览数字），点回「今天」复原

⚠️ 三个已知的「假通过」陷阱，本脚本都做了防：
  - 不剥网关前缀 `/app/babycare-fpk/` → app.js 404 → 页面空壳但看着像「代码没生效」
  - `/api/auth/status` 不给 authenticated:true → 一直卡在验证遮罩上
  - Edge 无头窗口宽度下限约 504px，传更窄会被裁图（这里不量宽度，只读 DOM，规避）

⚠️ 假数据里的日期一律按「相对今天」生成。写绝对日期（2026-09-20 之类）当时能跑通，
   过几天就自己变红 —— 而「近7天」这类档位是跟着真实日期走的，测试会随时间腐坏。
"""
import os
import re
import sys
import json
import time
import shutil
import socket
import datetime
import tempfile
import subprocess
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from gate_env import SKIP_CODE, find_browser, pick_port

BACKEND = os.path.dirname(os.path.abspath(__file__))
FRONTEND = os.path.abspath(os.path.join(BACKEND, "..", "frontend"))
APP_PREFIX = "/app/babycare-fpk/"
# 🔴 别用 8900~8999：Windows 的 excludedportrange 常整段保留给 Hyper-V/WSL，
#    netstat 看不到监听但 bind 就是 EACCES（2026-12-12 实测 8917 中招）。
PORT = pick_port(19092)
EDGE = find_browser()

PASSED, FAILED = [], []


def check(name, cond, detail=None):
    (PASSED if cond else FAILED).append(name)
    line = ("PASS  " if cond else "FAIL  ") + name
    if detail is not None and not cond:
        line += "\n        <- " + str(detail)
    print(line)


# ==================== 假数据：覆盖全部 18 类 ====================
TODAY = datetime.date.today()


def day(offset):
    return (TODAY - datetime.timedelta(days=offset)).strftime("%Y-%m-%d")


D_TODAY, D_YEST, D_D2 = day(0), day(1), day(2)
D_OLD, D_OLD2 = day(30), day(31)


def ts(d, hhmm):
    return "%s %s:00" % (d, hhmm)


_ev_id = [0]


def _ev(typ, t, **kw):
    _ev_id[0] += 1
    row = {"id": _ev_id[0], "type": typ, "time": t}
    row.update(kw)
    return row


# 今天 12 类 / 昨天 5 类 / 前天 1 类 / 一个月前 3 类 —— 合起来正好 18 类、5 个日期组
TIMELINE_FIXTURE = [
    _ev("feeding", ts(D_TODAY, "10:00"), subtype="bottle", amount=120, side="both", note="早上那顿"),
    _ev("sleep", ts(D_TODAY, "13:00"), end_time=ts(D_TODAY, "14:30"),
        duration_minutes=90, is_nap=1, sleep_quality="good", note=""),
    _ev("diaper", ts(D_TODAY, "09:00"), diaper_type="wet", color="yellow", note=""),
    _ev("pumping", ts(D_TODAY, "06:30"), total_amount=110, left_amount=60,
        right_amount=50, duration_minutes=20, pump_type="electric", note=""),
    _ev("teething", ts(D_TODAY, "08:00"), tooth_name="下中切牙", position="下颌", side="left", note=""),
    _ev("growth", ts(D_TODAY, "07:00"), height=75.5, weight=9.8, head_circumference=45.0,
        bmi=17.2, note=""),
    _ev("milestone", ts(D_TODAY, "16:00"), title="会翻身", description="第一次自己翻身", category="motor"),
    _ev("solidfood", ts(D_TODAY, "11:30"), food_name="西兰花", food_category="vegetable",
        amount="2勺", reaction="none", note=""),
    _ev("tummy", ts(D_TODAY, "15:00"), duration_minutes=10, milestone="抬头稳", note=""),
    _ev("fontanelle", ts(D_TODAY, "17:00"), anterior_size=1.5, anterior_status="closing",
        posterior_status="closed", note=""),
    _ev("leap", ts(D_TODAY, "18:00"), leap_number=5, end_date=D_TODAY, is_completed=1, note=""),
    _ev("allergy", ts(D_TODAY, "19:00"), food_name="鸡蛋", day_number=2, has_reaction=1,
        reaction_detail="轻微皮疹", status="failed", note=""),
    _ev("care", ts(D_TODAY, "19:30"), event_type="bath", duration_minutes=15, note="水温38"),
    _ev("feeding", ts(D_YEST, "10:00"), subtype="bottle", amount=150, side="", note=""),
    _ev("sleep", ts(D_YEST, "13:00"), end_time=ts(D_YEST, "15:00"),
        duration_minutes=120, is_nap=1, sleep_quality="good", note=""),
    _ev("diaper", ts(D_YEST, "09:00"), diaper_type="dirty", color="brown", note=""),
    _ev("temperature", ts(D_YEST, "20:00"), temperature=37.2, measure_method="ear",
        is_fever=0, note=""),
    _ev("medication", ts(D_YEST, "20:30"), medication_name="布洛芬混悬液", dosage="2.5",
        dosage_unit="ml", note=""),
    _ev("vaccine", ts(D_D2, "09:00"), vaccine_name="乙肝疫苗", vaccine_type="free",
        dose_number=2, hospital="社区医院", has_reaction=0, reaction_detail="", note=""),
    _ev("checkup", ts(D_OLD, "10:00"), hospital="市妇幼", doctor="张医生", result="normal",
        height=75.0, weight=9.7, head_circumference=44.8, note=""),
    _ev("diary", ts(D_OLD, "21:00"), title="今天很开心", content="宝宝笑了一下午", mood="happy"),
    _ev("photo", ts(D_OLD2, "16:00"), description="第一次去公园", file_path="/photos/a.jpg", is_cover=0),
]

ALL_TYPES = sorted({e["type"] for e in TIMELINE_FIXTURE})
# 时间线类目的图标（与 app.js TL_ICON 对齐）：优先取 <use href="#icon-x">，回退到单字
ICON_BY_TYPE = {
    "feeding": "bottle", "sleep": "moon", "diaper": "diaper", "pumping": "pumping",
    "teething": "tooth", "care": "care",
    "temperature": "thermometer", "medication": "pill", "vaccine": "syringe",
    "checkup": "stethoscope", "diary": "text",
    "photo": "image", "growth": "chart", "milestone": "trophy", "solidfood": "bowl",
    "tummy": "activity", "fontanelle": "circle", "leap": "rocket", "allergy": "shield",
}

MILK_TODAY = {
    "date": D_TODAY, "target_ml": 650, "min_ml": 600, "max_ml": 700,
    "range_type": "range", "method": "auto", "detail": "12–17 月龄：奶量参考 600–700ml/天（月龄 15.2）",
    "today_amount": 620, "today_count": 3, "unmeasured_count": 0,
    "percent": 95, "status": "in_range",
    "note": "按有 ml 记录的喂养统计；母乳亲喂未记量不计入",
    "basis": "国家卫生健康委《儿童喂养与营养指导技术规范》", "method_note": "口径说明占位",
    "disclaimer": "不构成医疗建议，不能替代医生", "source_url": "https://www.nhc.gov.cn/",
}
# 昨天：只喂了一次、量明显低于参考区间 —— 用来验证「换日期 = 换数字 + 换状态」
MILK_YEST = {
    "date": D_YEST, "target_ml": 650, "min_ml": 600, "max_ml": 700,
    "range_type": "range", "method": "auto", "detail": "12–17 月龄：奶量参考 600–700ml/天（月龄 15.2）",
    "today_amount": 480, "today_count": 1, "unmeasured_count": 0,
    "percent": 74, "status": "below",
    "note": "按有 ml 记录的喂养统计；母乳亲喂未记量不计入",
    "basis": "国家卫生健康委《儿童喂养与营养指导技术规范》", "method_note": "口径说明占位",
    "disclaimer": "不构成医疗建议，不能替代医生", "source_url": "https://www.nhc.gov.cn/",
}

FAKE = {
    "/api/auth/status": {"success": True, "passwordless": True, "authenticated": True},
    "/api/babies": {"success": True, "data": [{"id": 1, "name": "验证宝宝", "age": "1岁3个月"}]},
    "/api/babies/1/dashboard": {"success": True, "data": {
        "baby_profile": {"name": "验证宝宝", "age": "1岁3个月", "gender": "男", "weight": 9.8},
        "today_feeding": {"count": 2, "total_amount": 270},
        "today_sleep": {"total_minutes": 210},
        "today_diaper": {"count": 2},
        "milk_target": MILK_TODAY,
        "latest_growth": {"record_date": D_TODAY, "height": 75.5, "weight": 9.8,
                          "bmi": 17.2, "head_circumference": 45.0},
        "latest_milestones": [],
        "recent_records": [
            {"type": "feeding", "type_label": "喂奶", "time": "10:00", "title": "喂奶",
             "summary": "配方奶 · 120ml", "id": 1},
        ],
    }},
}


def milk_target_payload(params):
    """按 date 参数返回不同那天的奶量，用来验「换了日期真的换了数」。"""
    day_arg = (params.get("date") or [""])[0][:10]
    if day_arg == D_YEST:
        return {"success": True, "date": D_YEST, "data": MILK_YEST}
    return {"success": True, "date": day_arg or D_TODAY, "data": dict(MILK_TODAY, date=day_arg or D_TODAY)}


def timeline_payload(params):
    """按 from/to/type/limit 真筛一遍，让「筛选真的生效」这件事可被断言"""
    rows = list(TIMELINE_FIXTURE)
    d_from = (params.get("from") or [""])[0]
    d_to = (params.get("to") or [""])[0]
    types = (params.get("type") or ["all"])[0]
    try:
        limit = int((params.get("limit") or ["50"])[0])
    except ValueError:
        limit = 50
    if types and types != "all":
        wanted = {t for t in types.split(",") if t}
        rows = [r for r in rows if r["type"] in wanted]
    if d_from:
        rows = [r for r in rows if r["time"][:10] >= d_from]
    if d_to:
        rows = [r for r in rows if r["time"][:10] <= d_to]
    rows.sort(key=lambda r: r["time"], reverse=True)
    return {"success": True, "data": rows[:limit]}


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=FRONTEND, **kw)

    def _send_json(self, obj):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        u = urlparse(self.path)
        path, params = u.path, parse_qs(u.query)
        # 网关前缀必须剥掉，否则 app.js/css 404 → 页面空壳（假通过）
        if path.startswith(APP_PREFIX):
            path = "/" + path[len(APP_PREFIX):]
        if path.startswith("/api/"):
            if re.match(r"^/api/babies/\d+/timeline$", path):
                return self._send_json(timeline_payload(params))
            # 首页回看态的奶量卡：按 date 返回那天的数（验「真的换数」而不是换了个标题）
            if re.match(r"^/api/babies/\d+/milk-target$", path):
                return self._send_json(milk_target_payload(params))
            return self._send_json(
                FAKE.get(path, {"success": True, "data": [], "total": 0}))
        self.path = path
        super().do_GET()

    def log_message(self, *a):
        pass


def free_port(p):
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", p))
        return True
    except OSError:
        return False
    finally:
        s.close()


# ==================== 探针：一次加载，先跑时间线，再切回首页跑日期条 ====================
PROBE_BODY = """<script>
setTimeout(async function(){
  var log = [];
  function wait(ms){ return new Promise(function(r){ setTimeout(r, ms); }); }
  function txt(id){ var e = document.getElementById(id); return e ? e.textContent : 'NULL'; }
  function disp(id){ var e = document.getElementById(id); return e ? getComputedStyle(e).display : 'NULL'; }
  function icons(sel){ return Array.prototype.map.call(document.querySelectorAll(sel),
      function(e){
        var u = e.querySelector('use');
        var h = u ? String(u.getAttribute('href') || '') : '';
        return h ? h.replace(/^#icon-/, '') : e.textContent.trim();
      }).join(','); }
  function classes(sel){
    var s = {}; Array.prototype.forEach.call(document.querySelectorAll(sel), function(el){
      Array.prototype.forEach.call(el.classList, function(c){
        if (c !== 'timeline-icon') s[c] = 1; }); });
    return Object.keys(s).sort().join(','); }
  function lastUrl(){ return window.__tlUrls[window.__tlUrls.length-1] || 'n/a'; }

  try {
    // ---------- 一、时间线 ----------
    switchPage('timeline');
    await wait(700);
    log.push('typeOptions=' + document.getElementById('timelineType').options.length);
    log.push('items=' + document.querySelectorAll('#timelineList .timeline-item').length);
    log.push('dateGroups=' + document.querySelectorAll('#timelineList .timeline-date-group').length);

    var days = document.getElementById('timelineDays');
    days.value = '0';
    days.dispatchEvent(new Event('change'));
    await wait(700);
    log.push('allItems=' + document.querySelectorAll('#timelineList .timeline-item').length);
    log.push('allGroups=' + document.querySelectorAll('#timelineList .timeline-date-group').length);
    log.push('allIcons=' + icons('#timelineList .timeline-icon'));
    log.push('allClasses=' + classes('#timelineList .timeline-icon'));
    log.push('allDetails=' + Array.prototype.map.call(
      document.querySelectorAll('#timelineList .timeline-detail'),
      function(e){ return e.textContent; }).join('|'));
    log.push('allUrl=' + lastUrl());
    log.push('titles=' + Array.prototype.map.call(
      document.querySelectorAll('#timelineList .timeline-title'),
      function(e){ return e.textContent; }).slice(0, 8).join('/'));

    days.value = 'custom';
    days.dispatchEvent(new Event('change'));
    await wait(200);
    log.push('customDisplay=' + disp('timelineCustomRange'));
    document.getElementById('timelineFrom').value = window.__oldDay2;
    document.getElementById('timelineTo').value = window.__oldDay;
    document.getElementById('timelineApplyBtn').click();
    await wait(700);
    log.push('rangeItems=' + document.querySelectorAll('#timelineList .timeline-item').length);
    log.push('rangeUrl=' + lastUrl());

    days.value = '7';
    days.dispatchEvent(new Event('change'));
    await wait(200);
    log.push('customDisplayBack=' + disp('timelineCustomRange'));

    var ts = document.getElementById('timelineType');
    ts.value = 'teething';
    ts.dispatchEvent(new Event('change'));
    await wait(700);
    log.push('filteredItems=' + document.querySelectorAll('#timelineList .timeline-item').length);
    log.push('filteredIcons=' + icons('#timelineList .timeline-icon'));
    log.push('filterUrl=' + lastUrl());

    // ---------- 二、首页「看某一天」 ----------
    switchPage('dashboard');
    await wait(800);
    log.push('homeTodayLabel=' + txt('homeGreetingLabel'));
    log.push('homeTodayStatsTitle=' + txt('homeStatsTitle'));
    log.push('homeTodayRecentTitle=' + txt('homeRecentTitle'));
    log.push('homeTodayQA=' + disp('homeQuickActions'));
    log.push('homeTodayBody=' + disp('homeBodySection'));
    log.push('homeTodayGreet=' + document.querySelector('.home-greeting-title').textContent);
    log.push('homeTodayMilkTitle=' + txt('homeMilkTitleText'));
    log.push('homeTodayMilkNow=' + txt('homeMilkNow'));

    document.querySelector('#homeDateBar [data-home-offset="1"]').click();
    await wait(800);
    log.push('homeYestLabel=' + txt('homeGreetingLabel'));
    log.push('homeYestStatsTitle=' + txt('homeStatsTitle'));
    log.push('homeYestRecentTitle=' + txt('homeRecentTitle'));
    log.push('homeYestGreet=' + document.querySelector('.home-greeting-title').textContent);
    log.push('homeYestQA=' + disp('homeQuickActions'));
    log.push('homeYestBody=' + disp('homeBodySection'));
    log.push('homeYestFeed=' + txt('homeFeedingCount'));
    log.push('homeYestSleep=' + txt('homeSleepTime'));
    log.push('homeYestDiaper=' + txt('homeDiaperCount'));
    log.push('homeYestItems=' + document.querySelectorAll('#homeRecentList .timeline-item').length);
    log.push('homeYestIcons=' + icons('#homeRecentList .timeline-icon'));
    log.push('homeYestTitles=' + Array.prototype.map.call(
      document.querySelectorAll('#homeRecentList .timeline-title'),
      function(e){ return e.textContent; }).join('/'));
    log.push('homeYestInput=' + (document.getElementById('homeDateInput')||{}).value);
    log.push('homeYestUrl=' + lastUrl());
    // 奶量卡：回看态必须换成那天的量、那天的标题，并且收起「调整」
    log.push('homeYestMilkTitle=' + txt('homeMilkTitleText'));
    log.push('homeYestMilkNow=' + txt('homeMilkNow'));
    log.push('homeYestMilkStatus=' + txt('homeMilkPercent'));
    log.push('homeYestMilkDetail=' + txt('homeMilkDetail'));
    log.push('homeYestMilkCard=' + disp('homeMilkCard'));
    log.push('homeYestMilkEdit=' + disp('milkTargetEditBtn'));
    log.push('homeYestFeedMl=' + txt('homeFeedingMl'));
    log.push('homeYestMilkUrl=' + (window.__milkUrls[window.__milkUrls.length-1] || 'n/a'));
    // 说明弹窗里那块统计在回看态必须叫「当日统计」，不能还是「今日统计」
    document.getElementById('milkInfoBtn').click();
    await wait(200);
    log.push('homeYestMilkInfoLabel=' + txt('milkInfoTodayLabel'));
    log.push('homeYestMilkInfoShown=' + ((document.getElementById('milkInfoModal')||{}).className || 'NULL'));
    document.getElementById('closeMilkInfoModal').click();
    await wait(150);

    var input = document.getElementById('homeDateInput');
    input.value = window.__oldDay;
    input.dispatchEvent(new Event('change'));
    await wait(800);
    log.push('homeOldItems=' + document.querySelectorAll('#homeRecentList .timeline-item').length);
    log.push('homeOldStatsTitle=' + txt('homeStatsTitle'));
    log.push('homeOldUrl=' + lastUrl());

    document.querySelector('#homeDateBar [data-home-offset="0"]').click();
    await wait(800);
    log.push('homeBackStatsTitle=' + txt('homeStatsTitle'));
    log.push('homeBackRecentTitle=' + txt('homeRecentTitle'));
    log.push('homeBackLabel=' + txt('homeGreetingLabel'));
    log.push('homeBackQA=' + disp('homeQuickActions'));
    log.push('homeBackBody=' + disp('homeBodySection'));
    log.push('homeBackUrl=' + lastUrl());
    // 切回今天：奶量卡必须复原（标题、数字、调整按钮都回来）
    log.push('homeBackMilkTitle=' + txt('homeMilkTitleText'));
    log.push('homeBackMilkNow=' + txt('homeMilkNow'));
    log.push('homeBackMilkEdit=' + disp('milkTargetEditBtn'));

    // ---------- 三、关于页二维码 ----------
    // 重点验「图片真的加载出来了」：src 是按网关前缀拼的，拼错只会在界面上留个
    // 破图，肉眼容易忽略；naturalWidth>0 才说明这个地址真的取到了图。
    switchPage('about');
    await wait(1200);
    var qr = document.getElementById('aboutWechatQr');
    log.push('aboutQrFound=' + (!!qr));
    log.push('aboutQrNatural=' + (qr ? qr.naturalWidth + 'x' + qr.naturalHeight : 'null'));
    log.push('aboutQrTail=' + (qr ? String(qr.getAttribute('src') || '').slice(-28) : 'null'));
    log.push('aboutQrWidth=' + (qr ? Math.round(qr.getBoundingClientRect().width) : 0));
    var alipay = document.getElementById('aboutAlipayQr');
    log.push('alipayFound=' + (!!alipay));
    log.push('alipayNatural=' + (alipay ? alipay.naturalWidth + 'x' + alipay.naturalHeight : 'null'));
    log.push('alipayTail=' + (alipay ? String(alipay.getAttribute('src') || '').slice(-30) : 'null'));
    log.push('alipayWidth=' + (alipay ? Math.round(alipay.getBoundingClientRect().width) : 0));
    // 拆成简单语句：探针是塞在 Python 字符串里的，嵌套括号一旦少一个就是整段
    // 脚本语法错误、整个探针静默不跑（只表现为「没抓到 DIAG」，极难定位）
    log.push('aboutHasBody=' + (!!document.querySelector('#page-about .about-support-body')));
    var cardTitles = Array.prototype.map.call(
      document.querySelectorAll('#page-about .settings-card-title'),
      function(e){ return e.textContent; });
    log.push('aboutCardTitle=' + cardTitles.join('/'));

    // ---------- 四、关于页「点了有没有反应」（这一版要修的问题） ----------
    // 剪贴板打桩：headless 里 navigator.clipboard 受权限约束，
    // 打桩后才能确定性地验「点了会复制并提示」这条链路。
    window.__copied = [];
    try {
      Object.defineProperty(navigator, 'clipboard', {
        configurable: true,
        value: { writeText: function(t){ window.__copied.push(t); return Promise.resolve(); } }
      });
    } catch (e) { log.push('clipStubErr=' + e.message); }

    // 只数「反馈渠道」这张卡里的行。
    // ⚠ 原来用 `#page-about .feedback-row` 全选择器 —— 「成长卡片」那张卡
    // 也复用了 .feedback-row 做入口行（本轮新增），计数变4 而这条断言
    // 判的是==3，于是把新入口当成「反馈渠道多了一行」的缺陷。
    // 口径要跟着内容走：给反馈卡片加了 #feedbackCard，就按它取。
    var rows4 = document.querySelectorAll('#feedbackCard .feedback-row');
    log.push('feedbackRows=' + rows4.length);
    if (rows4.length) {
      rows4[0].dispatchEvent(new MouseEvent('click', {bubbles:true, cancelable:true, view:window}));
    }
    await wait(300);
    log.push('copied0=' + (window.__copied[0] || 'none'));
    var toast4 = document.getElementById('toast');
    log.push('toastShown=' + (toast4 ? toast4.className.indexOf('show') >= 0 : 'NULL'));
    log.push('toastText=' + (toast4 ? toast4.textContent : 'NULL'));

    var qrimg = document.getElementById('aboutWechatQr');
    if (qrimg) qrimg.dispatchEvent(new MouseEvent('click', {bubbles:true, cancelable:true, view:window}));
    await wait(300);
    var z = document.getElementById('qrZoomModal');
    var zimg = document.getElementById('qrZoomImage');
    log.push('zoomShown=' + (z ? z.classList.contains('show') : 'NULL'));
    log.push('zoomSrcTail=' + String((zimg && zimg.getAttribute('src')) || '').slice(-22));
    log.push('zoomImgW=' + (zimg ? Math.round(zimg.getBoundingClientRect().width) : 0));
    if (z) z.dispatchEvent(new MouseEvent('click', {bubbles:true, cancelable:true, view:window}));
    await wait(300);
    log.push('zoomHiddenAfterTap=' + (z ? !z.classList.contains('show') : 'NULL'));
  } catch (e) {
    log.push('EXCEPTION=' + e.message);
  }
  log.push('jsErrors=' + window.__errs.length + (window.__errs.length ? ':' + window.__errs.join('|') : ''));
  var d = document.createElement('div');
  d.id = 'DIAG';
  d.textContent = log.join(' ;; ');
  document.body.appendChild(d);
}, 1000);
</script>
</body>"""


def check_probe_syntax():
    """探针 JS 的语法自检。

    探针是塞在 Python 字符串里的 JS。少一个括号 → 整段脚本语法错误 → 探针完全不跑，
    症状只是「没抓到 DIAG」，极难定位（本次就踩了：一个多余的右括号）。
    所以先主动验一次语法，让失败原因直接可读。找不到 node 就跳过（只提示，不算失败）。
    """
    m = re.search(r"<script>(.*)</script>", PROBE_BODY, re.S)
    if not m:
        check("能抽出探针脚本", False, "PROBE_BODY 里没有 <script> 块")
        return
    node = shutil.which("node")
    if not node:
        for cand in (r"C:\Program Files\nodejs\node.exe",
                     r"C:\Program Files\nodejs\node.exe"):
            if os.path.exists(cand):
                node = cand
                break
    if not node:
        print("提示：没找到 node，跳过探针语法自检")
        return
    tmp = os.path.join(tempfile.gettempdir(), "probe_syntax_check.js")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(m.group(1))
    try:
        r = subprocess.run([node, "--check", tmp], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=60)
        check("探针脚本语法检查通过（括号没配平会让整段探针静默不跑）",
              r.returncode == 0, (r.stderr or "").strip()[:300])
    except Exception as e:                      # noqa: BLE001
        print("提示：探针语法自检没跑成（%s）" % e)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def main():
    if not EDGE:
        print("没找到 Chromium 系浏览器（Edge/Chrome）—— 渲染验证跳过")
        return SKIP_CODE
    if not free_port(PORT):
        print("端口 %d 被占用，先释放再跑" % PORT)
        return 2

    check_probe_syntax()

    with open(os.path.join(FRONTEND, "index.html"), "r", encoding="utf-8") as f:
        html = f.read()

    stamp = str(int(time.time()))
    variant = html.replace('href="/app/babycare-fpk/css/main.css"',
                           'href="/app/babycare-fpk/css/main.css?v=%s"' % stamp)
    variant = variant.replace('src="/app/babycare-fpk/js/app.js"',
                              'src="/app/babycare-fpk/js/app.js?v=%s"' % stamp)

    # 探针 1：在 app.js 之前抓 JS 报错 + 记录请求过的 timeline URL + 注入日期基线
    probe_head = """<script>
window.__errs = [];
window.addEventListener('error', function(e){ window.__errs.push(String(e.message)); });
window.__tlUrls = [];
window.__milkUrls = [];
window.__oldDay = %s;
window.__oldDay2 = %s;
(function(){ var f = window.fetch;
  window.fetch = function(u){ try { if (String(u).indexOf('/timeline') >= 0) window.__tlUrls.push(String(u));
    if (String(u).indexOf('/milk-target') >= 0) window.__milkUrls.push(String(u)); } catch(e){}
    return f.apply(this, arguments); }; })();
</script>
</head>""" % (json.dumps(D_OLD), json.dumps(D_OLD2))
    variant = variant.replace("</head>", probe_head, 1)
    variant = variant.replace("</body>", PROBE_BODY, 1)

    # 页名带 pid，避免同一门禁并发跑两份时互相删页（会假红成「页面不存在」）
    variant_path = os.path.join(FRONTEND, "_tmp_timeline_probe_%d.html" % os.getpid())
    with open(variant_path, "w", encoding="utf-8") as f:
        f.write(variant)

    httpd = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    profile = tempfile.mkdtemp(prefix="edge_tl_")
    url = "http://127.0.0.1:%d%s/%s" % (PORT, APP_PREFIX, os.path.basename(variant_path))
    try:
        out = subprocess.run(
            [EDGE, "--headless=new", "--disable-gpu", "--no-first-run",
             "--no-default-browser-check", "--hide-scrollbars", "--mute-audio",
             "--user-data-dir=" + profile, "--virtual-time-budget=30000",
             "--window-size=1280,1600", "--dump-dom", url],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180,
        ).stdout or ""

        m = re.search(r'<div id="DIAG">(.*?)</div>', out, re.S)
        diag = {}
        if not m:
            check("页面跑出 DIAG 探针结果", False,
                  "没抓到 DIAG。前 400 字：%s" % out[:400].replace("\n", " "))
        else:
            check("页面跑出 DIAG 探针结果", True)
            for part in m.group(1).split(";;"):
                if "=" in part:
                    k, v = part.split("=", 1)
                    diag[k.strip()] = v.strip()

        def d(key):
            return diag.get(key, "")

        n_all = len(TIMELINE_FIXTURE)
        n_week = len([e for e in TIMELINE_FIXTURE if e["time"][:10] >= day(6)])
        n_groups_all = len({e["time"][:10] for e in TIMELINE_FIXTURE})
        n_groups_week = len({e["time"][:10] for e in TIMELINE_FIXTURE if e["time"][:10] >= day(6)})
        n_old = len([e for e in TIMELINE_FIXTURE if day(31) <= e["time"][:10] <= day(30)])

        # ---------- 一、时间线 ----------
        check("时间线渲染出了条目（不是空壳）",
              d("items").isdigit() and int(d("items")) > 0, {"items": d("items")})
        check("JS 无运行时报错", d("jsErrors") == "0", d("jsErrors"))
        check("类型下拉选项数 = 全部 + %d 类" % len(ALL_TYPES),
              d("typeOptions") == str(len(ALL_TYPES) + 1), d("typeOptions"))
        check("默认近7天档条数正确（%d 条）" % n_week, d("items") == str(n_week), {"items": d("items")})
        check("近7天档按日期分成 %d 组" % n_groups_week,
              d("dateGroups") == str(n_groups_week), {"dateGroups": d("dateGroups")})

        check("切「全部」后条数正确（%d 条）" % n_all, d("allItems") == str(n_all),
              {"allItems": d("allItems")})
        check("切「全部」后分成 %d 个日期组" % n_groups_all,
              d("allGroups") == str(n_groups_all), {"allGroups": d("allGroups")})
        check("「全部」档不带 from 参数（不限日期）", "from=" not in d("allUrl"), d("allUrl"))

        missing_icon = [t for t in ALL_TYPES if ICON_BY_TYPE[t] not in d("allIcons")]
        missing_cls = [t for t in ALL_TYPES if t not in d("allClasses")]
        check("全部 %d 类图标都渲染出来" % len(ALL_TYPES), not missing_icon,
              {"缺": missing_icon, "实得": d("allIcons")})
        check("全部 %d 类配色 class 都落到 DOM" % len(ALL_TYPES), not missing_cls,
              {"缺": missing_cls, "实得": d("allClasses")})

        # titles 取的是「全部」档里最新的 8 条（按时间倒序），所以断言要挑这段时间靠前的类型。
        # 用「囟门检查 / 过敏测试」这种只有新类型才会生成的文案，能证明不是清一色兜底「记录」。
        check("标题文案按类型生成（不是清一色「记录」）",
              "囟门检查" in d("titles") and "过敏测试" in d("titles"), d("titles"))
        check("明细含数值（体温 37.2）", "37.2" in d("allDetails"), d("allDetails")[:160])
        check("明细含数值（吸奶 110ml）", "110" in d("allDetails"), d("allDetails")[:160])
        check("明细含文本（体检医院名）", "市妇幼" in d("allDetails"), d("allDetails")[:160])

        check("选「选日期段」时自定义输入框显示出来", d("customDisplay") == "flex",
              d("customDisplay"))
        check("按日期段取到一个月前的旧记录（%d 条）" % n_old,
              d("rangeItems") == str(n_old), {"rangeItems": d("rangeItems"), "url": d("rangeUrl")})
        check("from/to 真的发到了接口上",
              ("from=" + day(31)) in d("rangeUrl") and ("to=" + day(30)) in d("rangeUrl"),
              d("rangeUrl"))
        check("切回「近7天」时自定义输入框收起", d("customDisplayBack") == "none",
              d("customDisplayBack"))

        check("类型筛选把 type 参数发到接口（服务端筛选生效）",
              "type=teething" in d("filterUrl"), d("filterUrl"))
        check("筛「出牙」后列表只剩出牙那一条",
              d("filteredItems") == "1" and d("filteredIcons") == "tooth",
              {"items": d("filteredItems"), "icons": d("filteredIcons")})
        check("筛选请求带上了 limit=2000", "limit=2000" in d("filterUrl"), d("filterUrl"))

        # ---------- 二、首页「看某一天」 ----------
        check("首页初始态：概览标题是「今日概览」", d("homeTodayStatsTitle") == "今日概览",
              d("homeTodayStatsTitle"))
        check("首页初始态：列表标题是「最近记录」", d("homeTodayRecentTitle") == "最近记录",
              d("homeTodayRecentTitle"))
        check("首页初始态：快捷记录可见（没被回看态误伤）", d("homeTodayQA") != "none",
              d("homeTodayQA"))
        check("首页初始态：身体数据块可见", d("homeTodayBody") != "none", d("homeTodayBody"))
        check("首页初始态：标题是「…的今日」",
              d("homeTodayGreet").endswith("的今日"), d("homeTodayGreet"))

        check("点「昨天」后问候语变为「回看记录」", d("homeYestLabel") == "回看记录",
              d("homeYestLabel"))
        check("点「昨天」后概览标题带日期且不再是「今日」",
              "概览" in d("homeYestStatsTitle") and "今日" not in d("homeYestStatsTitle"),
              d("homeYestStatsTitle"))
        # 昨天这种「就近的一天」用口语词更顺眼，所以标题是「…的昨天」而不是具体日期
        check("点「昨天」后大标题变成「…的昨天」（不再是「的今日」）",
              d("homeYestGreet").endswith("的昨天"), d("homeYestGreet"))
        check("点「昨天」后列表标题变「那天的记录」", d("homeYestRecentTitle") == "那天的记录",
              d("homeYestRecentTitle"))
        check("回看态收起快捷记录（避免在历史数据下误点录入）", d("homeYestQA") == "none",
              d("homeYestQA"))
        check("回看态收起「最新测量」块", d("homeYestBody") == "none", d("homeYestBody"))

        # 昨天的概览数字：喂奶 1 次 / 睡眠 120 分 -> 2h / 尿布 1 次
        check("回看态概览：喂奶次数按那天算", d("homeYestFeed") == "1", d("homeYestFeed"))
        check("回看态概览：睡眠时长按那天算（120 分 -> 2h）", d("homeYestSleep") == "2h",
              d("homeYestSleep"))
        check("回看态概览：尿布次数按那天算", d("homeYestDiaper") == "1", d("homeYestDiaper"))
        check("回看态按那天取数（from=to=昨天）",
              ("from=" + D_YEST) in d("homeYestUrl") and ("to=" + D_YEST) in d("homeYestUrl"),
              d("homeYestUrl"))
        check("回看态列出那天的 5 条记录", d("homeYestItems") == "5", d("homeYestItems"))
        check("回看态列表用的是时间线同一套图标",
              "thermometer" in d("homeYestIcons") and "pill" in d("homeYestIcons"), d("homeYestIcons"))
        check("回看态条目文案正确（用药名）", "布洛芬" in d("homeYestTitles"), d("homeYestTitles"))
        check("回看态日期输入框同步为所选日期", d("homeYestInput") == D_YEST, d("homeYestInput"))

        # 奶量卡必须跟着日期走：标题换日期、数字换那天的、只读态收起「调整」。
        # 这一块曾经「三卡换了、奶量卡不动」，历史日期下面顶着今天的数字和「今日奶量」。
        yest_md = "%d月%d日" % (int(D_YEST[5:7]), int(D_YEST[8:10]))
        check("首页初始态：奶量卡标题是「今日奶量」", d("homeTodayMilkTitle") == "今日奶量",
              d("homeTodayMilkTitle"))
        check("首页初始态：奶量卡显示今天的量（620）", d("homeTodayMilkNow") == "620",
              d("homeTodayMilkNow"))
        check("点「昨天」后奶量卡标题换成那天的日期", d("homeYestMilkTitle") == yest_md + "奶量",
              {"实际": d("homeYestMilkTitle"), "期望": yest_md + "奶量"})
        check("回看态奶量标题里没有「今日」", "今日" not in d("homeYestMilkTitle"),
              d("homeYestMilkTitle"))
        check("回看态奶量数字按那天算（480，不是今天的 620）", d("homeYestMilkNow") == "480",
              d("homeYestMilkNow"))
        check("回看态奶量状态跟着那天走（低于参考）", d("homeYestMilkStatus") == "低于参考",
              d("homeYestMilkStatus"))
        check("回看态奶量卡补了「当日 N 次」", d("homeYestMilkDetail").startswith("当日 1 次"),
              d("homeYestMilkDetail"))
        check("回看态奶量卡可见（不是被隐藏了事）", d("homeYestMilkCard") != "none",
              d("homeYestMilkCard"))
        check("回看态收起「调整」（只读视图不许改当前目标）", d("homeYestMilkEdit") == "none",
              d("homeYestMilkEdit"))
        check("回看态「喂奶」卡脚注写那天的奶量", d("homeYestFeedMl") == "共 480 ml",
              d("homeYestFeedMl"))
        check("奶量请求真的带上了 date 参数", ("date=" + D_YEST) in d("homeYestMilkUrl"),
              d("homeYestMilkUrl"))
        check("回看态说明弹窗的统计块改称「当日统计」", d("homeYestMilkInfoLabel") == "当日统计",
              d("homeYestMilkInfoLabel"))
        check("回看态说明弹窗能正常打开", "show" in d("homeYestMilkInfoShown"),
              d("homeYestMilkInfoShown"))
        check("点回「今天」后奶量卡标题复原", d("homeBackMilkTitle") == "今日奶量",
              d("homeBackMilkTitle"))
        check("点回「今天」后奶量数字复原", d("homeBackMilkNow") == "620", d("homeBackMilkNow"))
        check("点回「今天」后「调整」按钮恢复", d("homeBackMilkEdit") != "none",
              d("homeBackMilkEdit"))

        # 手选的是「30 天前」那一天（from=to=同日），那天有体检 + 日记 2 条；
        # 照片在 31 天前，属于另一天，不该被算进来 —— 顺带验了单日取数没有多捞。
        check("手选一个月前那天取到那天的 2 条（不多捞邻日）", d("homeOldItems") == "2",
              {"items": d("homeOldItems"), "url": d("homeOldUrl")})
        check("手选日期时概览标题同步带日期",
              "概览" in d("homeOldStatsTitle") and "今日" not in d("homeOldStatsTitle"),
              d("homeOldStatsTitle"))
        check("手选日期按 from=to=那天取数",
              ("from=" + D_OLD) in d("homeOldUrl") and ("to=" + D_OLD) in d("homeOldUrl"),
              d("homeOldUrl"))

        check("点回「今天」后概览标题复原", d("homeBackStatsTitle") == "今日概览",
              d("homeBackStatsTitle"))
        check("点回「今天」后列表标题复原", d("homeBackRecentTitle") == "最近记录",
              d("homeBackRecentTitle"))
        check("点回「今天」后问候语复原（非「回看记录」）", d("homeBackLabel") != "回看记录",
              d("homeBackLabel"))
        check("点回「今天」后快捷记录恢复可见", d("homeBackQA") != "none", d("homeBackQA"))
        check("点回「今天」后身体数据块恢复可见", d("homeBackBody") != "none", d("homeBackBody"))
        check("点回「今天」不按日期取数（回到 dashboard 路径）",
              ("from=" + D_TODAY) not in d("homeBackUrl"), d("homeBackUrl"))

        # ---------- 三、关于页二维码 ----------
        check("关于页有二维码节点", d("aboutQrFound") == "true", d("aboutQrFound"))
        # naturalWidth>0 才算真加载：src 拼错只会留个破图，肉眼很容易漏过去
        check("二维码图片真的加载出来了（网关前缀路径可用）",
              d("aboutQrNatural") not in ("0x0", "null", ""), d("aboutQrNatural"))
        check("二维码地址走的是 images/qr-wechat.png",
              d("aboutQrTail").endswith("/images/qr-wechat.png"), d("aboutQrTail"))
        check("二维码显示宽度在合理区间（没被样式撑破/缩没）",
              d("aboutQrWidth").isdigit() and 150 <= int(d("aboutQrWidth")) <= 200,
              d("aboutQrWidth"))

        check("关于页有支付宝二维码节点", d("alipayFound") == "true", d("alipayFound"))
        check("支付宝二维码图片真的加载出来了",
              d("alipayNatural") not in ("0x0", "null", ""), d("alipayNatural"))
        check("支付宝二维码地址走的是 images/qr-alipay.png",
              d("alipayTail").endswith("/images/qr-alipay.png"), d("alipayTail"))
        check("支付宝二维码显示宽度在合理区间",
              d("alipayWidth").isdigit() and 150 <= int(d("alipayWidth")) <= 200,
              d("alipayWidth"))

        check("关于页支持卡片标题正确", "赞赏支持" in d("aboutCardTitle"), d("aboutCardTitle"))

        # ---------- 四、关于页「点了有没有反应」 ----------
        # 这三条是本次修的缺陷的回归保护：内置浏览器里 mailto:/外链没去处、
        # 二维码没绑定动作，表现都是「点了没反应」。现在点行会复制+提示、点图会放大。
        check("关于页三个反馈渠道行都在", d("feedbackRows") == "3", d("feedbackRows"))
        check("点反馈行会把邮箱复制走（不是点了没反应）",
              d("copied0") == "celiang-xiang@foxmail.com", d("copied0"))
        check("点反馈行会弹出「已复制」提示",
              d("toastShown") == "true" and "已复制" in d("toastText"),
              {"shown": d("toastShown"), "text": d("toastText")})
        check("点二维码会弹出放大层", d("zoomShown") == "true", d("zoomShown"))
        check("放大层里就是那张二维码",
              d("zoomSrcTail").endswith("/images/qr-wechat.png"), d("zoomSrcTail"))
        check("放大后尺寸明显大于卡片里的小图（>200px）",
              d("zoomImgW").isdigit() and int(d("zoomImgW")) > 200, d("zoomImgW"))
        check("点一下放大层就能关掉", d("zoomHiddenAfterTap") == "true", d("zoomHiddenAfterTap"))
    finally:
        httpd.shutdown()
        try:
            os.remove(variant_path)
        except OSError:
            pass
        shutil.rmtree(profile, ignore_errors=True)

    print("\n" + "=" * 60)
    print("通过 %d 项，失败 %d 项" % (len(PASSED), len(FAILED)))
    if FAILED:
        print("失败明细：")
        for name in FAILED:
            print("  - " + name)
    print("=" * 60)
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
