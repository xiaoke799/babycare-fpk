/**
 * 时间线 detail 枚举键中文翻译门禁。
 *
 * 背景（2026-12-14）：时间线前端 getTimelineDetail 里几处枚举列直接把英文键
 * 拼进文案：solidfood reaction=mild、teething position=upper/side=left、
 * diaper color=other 都会外露英文。后端写入的是英文键（VALID_FOOD_REACTIONS /
 * VALID_TEETH_* / VALID_DIAPER_COLORS），必须在前端翻中文。
 *
 * 为什么不用 verify_timeline_render.py（Edge 无头）那一层：那是真实渲染，重且慢；
 * 这里 detail 是纯字符串函数，用 Node vm 直接执行 + 喂真实英文键即可精确验证，
 * 还能做「抹掉映射→输出英文→判据转红」的真负向对照。
 *
 * 手法：
 *  1. 从 app.js 括号匹配抽出 getTimelineDetail 函数源码（不靠行号）。
 *  2. vm 里eval 成函数，喂假 event，断言输出含中文、不含英文键。
 *  3. 真负向：把源码里的映射替换成恒等（模拟翻译被删），重跑应输出英文键。
 *
 * 跑法：node app/backend/verify_timeline_detail_labels.js
 */
const fs = require('fs');
const vm = require('vm');

const ROOT = require('path').resolve(__dirname, '..', '..');
const JS = fs.readFileSync(ROOT + '/app/frontend/js/app.js', 'utf8');

let pass = 0, fail = 0;
const failures = [];
function ok(cond, name, extra) {
    if (cond) { pass++; console.log('  [OK]   ' + name); }
    else { fail++; failures.push(name); console.log('  [FAIL] ' + name + (extra ? '  -> ' + extra : '')); }
}
function section(t) { console.log('\n=== ' + t + ' ==='); }

// 括号匹配抽函数：定位声明处，从第一个 { 数到配对的 }
function grabFunction(src, name) {
    const decl = new RegExp('function\\s+' + name + '\\s*\\(');
    const m = decl.exec(src);
    if (!m) return null;
    const start = src.indexOf('{', m.index);
    if (start < 0) return null;
    let depth = 0, end = -1;
    for (let k = start; k < src.length; k++) {
        if (src[k] === '{') depth++;
        else if (src[k] === '}') { depth--; if (depth === 0) { end = k + 1; break; } }
    }
    return end < 0 ? null : src.slice(m.index, end);
}

const detailSrc = grabFunction(JS, 'getTimelineDetail');
ok(!!detailSrc, '抽到 getTimelineDetail 函数源码', detailSrc ? detailSrc.length : 'null');

// 在 vm 沙箱里把函数变成可调用的 JS 函数
function compile(src) {
    const ctx = {};
    vm.createContext(ctx);
    vm.runInContext(src + '\n;this.__fn = getTimelineDetail;', ctx);
    return ctx.__fn;
}

const fn = compile(detailSrc);

section('1. 正向：真实英文键 → 输出中文，不露英文');
// [事件, 英文键字段值, 期望出现的中文, 不许裸露的英文键]
const cases = [
    [{ type: 'solidfood', reaction: 'mild', note: '' }, '轻微反应', 'mild'],
    [{ type: 'solidfood', reaction: 'severe', note: '' }, '严重反应', 'severe'],
    [{ type: 'teething', position: 'upper', side: 'left', note: '' }, '上颌', 'upper'],
    [{ type: 'teething', position: 'lower', side: 'center', note: '' }, '正中', 'center'],
    [{ type: 'diaper', color: 'other', note: '' }, '其他', 'other'],
];
for (const [ev, wantCn, noEn] of cases) {
    let out = '';
    try { out = fn(ev); } catch (e) { out = 'THREW:' + e.message; }
    ok(out.includes(wantCn) && !out.includes(noEn),
        `${ev.type} ${noEn} → "${wantCn}" 且不露英文`, out);
}

section('2. 静态：映射键覆盖后端真实枚举');
// diaper color 后端 VALID_DIAPER_COLORS = black/brown/green/yellow/other
for (const k of ['black', 'brown', 'green', 'yellow', 'other']) {
    const re = new RegExp("colorMap\\s*=\\s*\\{[^}]*\\b" + k + "\\s*:");
    ok(re.test(detailSrc), `diaper colorMap 含 ${k}`);
}
// teething position=upper/lower, side=left/right/center
for (const k of ['upper', 'lower']) {
    ok(new RegExp("posMap\\s*=\\s*\\{[^}]*\\b" + k + "\\s*:").test(detailSrc), `teething posMap 含 ${k}`);
}
for (const k of ['left', 'right', 'center']) {
    ok(new RegExp("sideMap\\s*=\\s*\\{[^}]*\\b" + k + "\\s*:").test(detailSrc), `teething sideMap 含 ${k}`);
}
// solidfood reaction=none/mild/severe
for (const k of ['none', 'mild', 'severe']) {
    ok(new RegExp("reactionMap\\s*=\\s*\\{[^}]*\\b" + k + "\\s*:").test(detailSrc), `solidfood reactionMap 含 ${k}`);
}

section('3. 真负向对照：抹掉映射后必须露出英文键（判据非恒真）');
// 把三个映射都改成恒等对象，模拟「翻译代码被删」
let mutated = detailSrc
    .replace(/const reactionMap = \{[^}]*\};/, "const reactionMap = {};  // MUTATED")
    .replace(/const posMap = \{[^}]*\};/, "const posMap = {};  // MUTATED")
    .replace(/const sideMap = \{[^}]*\};/, "const sideMap = {};  // MUTATED")
    .replace(/const colorMap = \{[^}]*\};/, "const colorMap = {};  // MUTATED");
ok(mutated !== detailSrc, '对照：映射确实被抹掉');
const fnMut = compile(mutated);
const mutCases = [
    [{ type: 'solidfood', reaction: 'mild', note: '' }, 'mild'],
    [{ type: 'teething', position: 'upper', side: 'left', note: '' }, 'upper'],
    [{ type: 'diaper', color: 'other', note: '' }, 'other'],
];
for (const [ev, en] of mutCases) {
    let out = '';
    try { out = fnMut(ev); } catch (e) { out = 'THREW:' + e.message; }
    ok(out.includes(en), `映射删后 ${ev.type} 暴露英文键 "${en}"`, out);
}

console.log('\n' + '='.repeat(60));
console.log(`通过 ${pass} 项，失败 ${fail} 项`);
if (fail) {
    failures.forEach(f => console.log('  - ' + f));
    process.exit(1);
}
console.log('全部通过');
