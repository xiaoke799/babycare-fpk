/**
 * 扫描 app.js 里「JS 拼出来的界面文案」，量英文词典能翻多少。
 *
 * 为什么需要它：已有门禁只查 index.html 的静态文案（覆盖率 99%），
 * 但界面上有一大半中文是 app.js 里拼的 —— toast、confirm 弹窗、动态列表、
 * 图表标签、日期与时长格式。这些字符串不在 HTML 里，静态覆盖率门禁看不见，
 * 用户看到的就是「切了 English 还一堆中文」。
 *
 * 判据：把 app.js 拆成「界面文案单元」（标签之间的文本、placeholder/title 等属性、
 * 以及 showToast/confirm/textContent 里的话），逐个过 i18n.lookup()，算覆盖率。
 *
 * 不算的单位（否则覆盖率永远上不去，全是噪声）：
 *   - 代码片段（含 => function console. 之类）、URL、%s 模板
 *   - console 日志前缀（[Auth] [switchPage] ...）
 *   - 含文案位（{}）的句子走 EN_PATTERNS，另在 verify_i18n.py 里单独判
 *
 * 用法：node verify_i18n_units.js [--json]
 * 退出码 0 达标 / 1 未达标（阈值由 verify_i18n.py 定，本脚本只报数）。
 */
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const ROOT = path.resolve(__dirname, '..', '..');
const APP_JS = path.join(ROOT, 'app/frontend/js/app.js');
// 负向对照要换成假词典，所以允许环境变量覆盖词典路径（正常跑不设）
const I18N_JS = process.env.BABYCARE_I18N_JS || path.join(ROOT, 'app/frontend/js/i18n.js');
const SRC = fs.readFileSync(APP_JS, 'utf8');

// ---- 载入 i18n.js 到假环境，拿到 lookup（不依赖浏览器）----
const store = { babycare_lang: 'en' };
const ctx = {
    window: {},
    localStorage: { getItem: k => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = v; } },
    document: {
        readyState: 'complete', addEventListener() {},
        documentElement: { setAttribute() {} }, title: ''
    },
    NodeFilter: { SHOW_TEXT: 4 },
    console
};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(I18N_JS, 'utf8'), ctx);
const I = ctx.window.i18n;

// ==================== 极简 JS 扫描器 ====================
// 只需要认三样东西：注释、普通字符串、模板字符串（${} 里是表达式，本身也是代码）。
// 用正则硬切会在 url 里的 // 和正则字面量上翻车，所以写个带状态的小扫描器。
function esc(ch) {
    return ch === 'n' ? '\n' : ch === 't' ? '\t' : ch === 'r' ? '\r' : ch;
}
const strings = [];
const tpls = [];
let n = SRC.length;
let prev = null;
function isWord(c) { return /[A-Za-z0-9_$]/.test(c || ''); }

function scan(pos, stopBrace) {
    let depth = 0;
    while (pos < n) {
        const c = SRC[pos];
        if (c === ' ' || c === '\t' || c === '\r' || c === '\n') { pos++; continue; }
        if (c === '/' && SRC[pos + 1] === '/') {
            const j = SRC.indexOf('\n', pos);
            pos = j < 0 ? n : j;
            continue;
        }
        if (c === '/' && SRC[pos + 1] === '*') {
            const j = SRC.indexOf('*/', pos);
            pos = j < 0 ? n : j + 2;
            continue;
        }
        if (c === '"' || c === "'") {
            const q = c; let j = pos + 1, s = '';
            while (j < n) {
                if (SRC[j] === '\\') { s += esc(SRC[j + 1]); j += 2; continue; }
                if (SRC[j] === q) break;
                s += SRC[j]; j++;
            }
            strings.push(s);
            pos = j + 1; prev = q; continue;
        }
        if (c === '`') {
            const parts = []; let cur = '', j = pos + 1;
            while (j < n) {
                if (SRC[j] === '\\') { cur += esc(SRC[j + 1]); j += 2; continue; }
                if (SRC[j] === '`') break;
                if (SRC[j] === '$' && SRC[j + 1] === '{') {
                    parts.push(cur); cur = '';
                    const st = j + 2;
                    j = scan(j + 2, true);
                    parts.push({ expr: SRC.slice(st, j - 1) });
                    continue;
                }
                cur += SRC[j]; j++;
            }
            parts.push(cur);
            tpls.push(parts);
            pos = j + 1; prev = '`'; continue;
        }
        if (c === '/') {
            // 正则字面量还是除号：看前一个有效字符是不是「能结束表达式」的东西
            let allow;
            if (prev === ')' || prev === ']' || prev === '}') allow = false;
            else if (prev && isWord(prev)) {
                const m = /([A-Za-z_$]+)\s*$/.exec(SRC.slice(Math.max(0, pos - 80), pos));
                allow = !!m && ['return', 'typeof', 'case', 'in', 'of', 'new',
                    'delete', 'void', 'else', 'yield', 'await', 'instanceof'].indexOf(m[1]) >= 0;
            } else allow = true;
            if (allow) {
                let k = pos + 1, inCls = false;
                while (k < n) {
                    if (SRC[k] === '\\') { k += 2; continue; }
                    if (SRC[k] === '[') inCls = true;
                    else if (SRC[k] === ']') inCls = false;
                    else if (SRC[k] === '/' && !inCls) break;
                    else if (SRC[k] === '\n') break;
                    k++;
                }
                pos = k + 1;
                while (pos < n && /[a-z]/i.test(SRC[pos])) pos++;
                prev = '/'; continue;
            }
            pos++; prev = '/'; continue;
        }
        if (stopBrace) {
            if (c === '{') depth++;
            else if (c === '}') {
                if (depth === 0) return pos + 1;
                depth--;
            }
        }
        if (isWord(c)) {
            let j = pos;
            while (j < n && isWord(SRC[j])) j++;
            prev = SRC[j - 1]; pos = j; continue;
        }
        prev = c; pos++;
    }
    return pos;
}
scan(0);

// ==================== 挑出「界面文案」====================
const NUM = /toFixed|Math\.|\.length|\bcount\b|total|percent|pct|minutes|hours|seconds|days|amount|score|index|\bidx\b|avg|weight|height|head|months|\bage\b|price|qty|rate|duration|\bday\b|\.min\b/i;

function clean(s) {
    return s.replace(/&nbsp;/g, ' ').replace(/&amp;/g, '&').replace(/\u00a0/g, ' ')
        .replace(/[ \t]+/g, ' ').trim();
}
function noise(t) {
    if (!/[\u4e00-\u9fff]/.test(t)) return true;                    // 没中文不用翻
    if (t.length > 220) return true;                                 // 长段落单独判
    if (/\[(Auth|goBack|switchPage|mainInit|safeInit|shareCard|diary|i18n|API|note|webhook)\]/i.test(t)) {
        return true;                                                 // 控制台日志前缀
    }
    if (/<\/?[a-z!/][^>$]*>|=>|\bfunction\b|console\.|\bvar\b|\blet\b|\bconst\b|\breturn\b|\btypeof\b/.test(t)) {
        return true;                                                 // 代码片段
    }
    if (/https?:\/\/|\/api\/|%[sd]/.test(t)) return true;           // URL / printf 模板
    if (/[{};]/.test(t) && /[A-Za-z_$]/.test(t)) return true;       // 像表达式
    if (/^\s*(if|for|while|switch|catch)\b/.test(t)) return true;
    return false;
}

const exact = new Map();   // 整句（无占位）
const pattern = new Map(); // 带占位的句式（{} 数字位 / {s} 文案位）

function add(map, t) {
    t = clean(t);
    if (noise(t)) return;
    map.set(t, (map.get(t) || 0) + 1);
}
for (const s of strings) add(exact, s);

for (const parts of tpls) {
    const flat = parts.map(p => (typeof p === 'string' ? p : '')).join('');
    if (!/[\u4e00-\u9fff]/.test(flat)) continue;
    const chunks = [];
    let cur = '', slots = [];
    const flush = () => { chunks.push({ text: cur, slots: slots.slice() }); cur = ''; slots = []; };
    for (const p of parts) {
        if (typeof p === 'string') {
            for (const seg of p.split(/(<[^>]*>)/)) {
                if (seg.startsWith('<') && seg.endsWith('>')) {
                    for (const m of seg.matchAll(/(?:placeholder|title|aria-label|alt)="([^"]*)"/g)) {
                        if (/[\u4e00-\u9fff]/.test(m[1])) add(exact, m[1]);
                    }
                    flush();
                } else cur += seg;
            }
        } else {
            cur += '\u0000';
            slots.push(NUM.test(p.expr) ? '{}' : '{s}');
        }
    }
    flush();
    for (const ch of chunks) {
        if (!/[\u4e00-\u9fff]/.test(ch.text)) continue;
        if (!ch.slots.length) { add(exact, ch.text); continue; }
        let i = 0;
        add(pattern, clean(ch.text.replace(/\u0000/g, () => ch.slots[i++])));
    }
}

const probe = p => p.replace(/\{s\}/g, 'X').replace(/\{\}/g, '5');
const missExact = [], missPat = [];
let hit = 0;
for (const t of exact.keys()) {
    if (I.lookup(t) == null) missExact.push(t); else hit++;
}
for (const t of pattern.keys()) {
    if (I.lookup(probe(t)) == null) missPat.push(t); else hit++;
}
const total = exact.size + pattern.size;
const ratio = hit / Math.max(1, total);

if (process.argv.includes('--json')) {
    process.stdout.write(JSON.stringify({
        total, hit, ratio,
        exact: exact.size, pattern: pattern.size,
        missExact: missExact.slice(0, 40), missPattern: missPat.slice(0, 40),
        missCount: missExact.length + missPat.length
    }, null, 1));
} else {
    console.log('  JS 拼的界面文案：' + total + ' 条（整句 ' + exact.size + ' / 句式 ' + pattern.size + '）');
    console.log('  词典能翻：' + hit + ' 条，覆盖率 ' + (100 * ratio).toFixed(1) + '%');
    if (missExact.length) {
        console.log('  未收录整句示例：' + missExact.slice(0, 8).map(s => JSON.stringify(s)).join(', '));
    }
    if (missPat.length) {
        console.log('  未收录句式示例：' + missPat.slice(0, 8).map(s => JSON.stringify(s)).join(', '));
    }
}
process.exit(0);
