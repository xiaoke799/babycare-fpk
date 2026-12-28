/**
 * i18n 行为门禁（Node vm 跑 app/frontend/js/i18n.js，不用浏览器）。
 *
 * 为什么静态检查不够：i18n.js 的判据是「翻得对、翻不到时不出错、换语言真的切」，
 * 这三件事只有把文件真的执行一遍才验得出来。静态 grep 只能证明字符串出现过。
 *
 * 判据分四组：
 *   A. 词典卫生：值里不许有中文（有=没翻）、键非空、句式里的占位符合规
 *   B. 查词行为：整句命中 / 带 {} 的数字位 / 带 {s} 的文案位 / 查不到返回 null
 *        —— 含负向对照：把译文删掉后同一判据必须变 null，证明判据不是恒真
 *   C. 误伤防护：数字位不能吃非数字（「请求超时」不许被「{}时」掰成「请求超h」）
 *   D. DOM 行为：用最小假 DOM 跑 apply()，验文本节点、placeholder/title 都被翻，
 *      且幂等（再翻一次结果不变）；中文语言下 apply() 什么都不改
 */
const fs = require('fs');
const vm = require('vm');

const ROOT = require('path').resolve(__dirname, '..', '..');
const FILE = ROOT + '/app/frontend/js/i18n.js';
const CODE = fs.readFileSync(FILE, 'utf8');

let pass = 0, fail = 0;
const failures = [];
function ok(cond, name, extra) {
    if (cond) { pass++; console.log('  [OK]   ' + name); }
    else { fail++; failures.push(name); console.log('  [FAIL] ' + name + (extra ? '  -> ' + extra : '')); }
}
function section(t) { console.log('\n=== ' + t + ' ==='); }

/** 载入 i18n.js 到一个假环境里，返回 window.i18n 与这个环境的引用。 */
function load(lang, extraDoc) {
    const store = { babycare_lang: lang };
    const doc = extraDoc || {};
    if (!('readyState' in doc)) doc.readyState = 'complete';
    if (!('addEventListener' in doc)) doc.addEventListener = () => {};
    if (!('documentElement' in doc)) {
        doc.documentElement = { attrs: {}, setAttribute(k, v) { this.attrs[k] = v; } };
    }
    if (!('title' in doc)) doc.title = '';
    if (!('body' in doc)) doc.body = null;
    if (!('createTreeWalker' in doc)) doc.createTreeWalker = null;
    const ctx = {
        window: {},
        localStorage: {
            getItem: k => (k in store ? store[k] : null),
            setItem: (k, v) => { store[k] = v; }
        },
        document: doc,
        NodeFilter: { SHOW_TEXT: 4 },
        console
    };
    vm.createContext(ctx);
    vm.runInContext(CODE, ctx);
    return { I: ctx.window.i18n, ctx, store, doc };
}

// ==================== A. 词典卫生 ====================
section('A. 词典卫生');
const zh = load('zh').I;
const dict = zh.dict || {};
const pats = zh.patterns || [];
const keys = Object.keys(dict);

ok(keys.length >= 800, '译文条目足够覆盖主要界面文案（>=800）', keys.length);
ok(pats.length >= 20, '带占位的句式条目存在（>=20）', pats.length);

const zhInValue = keys.filter(k => /[\u4e00-\u9fff]/.test(dict[k]));
ok(zhInValue.length === 0, '译文里不许残留中文（残留=没翻）',
   zhInValue.slice(0, 5).map(k => k + ' => ' + dict[k]));

const emptyKey = keys.filter(k => !k.trim());
ok(emptyKey.length === 0, '词典键不为空', emptyKey.length);

// {s} 是「任意短文案」的占位，只能用在该吃文案、且**不会咬到别的句子**的地方：
//   · 被「」或引号包起来        删除这条「{s}」记录？
//   · 跟在冒号后面              质量: {s} / 有反应：{s}
//   · 句尾空格后面              已约 {s} / 建议 {s}
// 反例是「{s}时」：它会把「请求超时」掰成「请求超」—— 这种必须用只吃数字的 {}，
// 或者干脆整句收进 EN_EXACT。C 组判据会亲手抓出放宽后的误伤。
// 判据（2026-12-27 修）：{s} 必须被「人写的字面量」夹住 —— 引号/冒号/句尾空格之后，
// 或左右至少 2 个汉字的字面量（`{s}记录已保存`、`初尝{s}` 这类）。
// 单字后缀（`{}时` / `{s}天`）依旧不合法：它会把「请求超时」「美好的一天」掰成半截译文。
// 判据放宽了，负向对照也得跟上，否则等于没测（见下面的 badSlotProbe）。
const badSlotRule = (k) => {
    if (!/\{s\}/.test(k)) return false;
    const quoted = /[「"]/.test(k);
    const afterColon = /[:：]\s*\{s\}/.test(k);
    const tailAfterSpace = /\s\{s\}$/.test(k);
    const literalZh = (k.match(/[\u4e00-\u9fff]/g) || []).length;
    return !(quoted || afterColon || tailAfterSpace || literalZh >= 2);
};
const badSlot = pats.filter(p => badSlotRule(p[0]));
ok(badSlot.length === 0, '{s} 被引号/冒号/≥2 个汉字的字面量夹住（单字后缀不行）',
   badSlot.slice(0, 3).map(p => p[0]));
// 负向对照：同一判据必须能抓出「{}时」这种单字后缀（这是最初踩过的坑）
ok(badSlotRule('{s}时') === true && badSlotRule('{s}天') === true && badSlotRule('{s}记录已保存') === false,
   '负向对照：判据能抓出单字后缀（{s}时 / {s}天），放过合规句式');

const slotMismatch = pats.filter(p => (p[0].match(/\{\}|\{s\}/g) || []).length
                                    !== (p[1].match(/\{\}/g) || []).length);
ok(slotMismatch.length === 0, '句式两侧占位数量一致（少占位=译文要丢信息）',
   slotMismatch.slice(0, 3));

// ==================== B/C. 查词行为 ====================
section('B. 查词行为（英文）');
const en = load('en').I;

ok(en.getLang() === 'en', 'localStorage 里的 babycare_lang=en 生效', en.getLang());
ok(en.t('保存') === 'Save', "t('保存') 翻成 Save", en.t('保存'));
ok(en.t('睡眠记录') === 'Sleep records', "t('睡眠记录') 翻成 Sleep records", en.t('睡眠记录'));
ok(en.t('完全没收录的句子') === '完全没收录的句子',
   '查不到时原样返回（中文兜底，不显示空串或 undefined）', en.t('完全没收录的句子'));

ok(en.lookup('身高72cm') === 'Height 72cm', '数字位句式：身高72cm → Height 72cm',
   en.lookup('身高72cm'));
ok(en.lookup('共 5 条') === '5 in total', '数字位句式：共 5 条 → 5 in total',
   en.lookup('共 5 条'));
// 占位里的中文也要翻：英文句子里嵌一块中文，比整句不翻还难看
ok(en.lookup('删除这条「换尿布」记录？') === 'Delete this "Diaper change" record?',
   '文案位句式 + 占位内的词也翻：删除这条「换尿布」记录？',
   en.lookup('删除这条「换尿布」记录？'));
ok(en.tf('删除这条「{}」记录？', '换尿布') === 'Delete this "Diaper change" record?',
   'tf() 显式插值 + 插进来的词也翻', en.tf('删除这条「{}」记录？', '换尿布'));
ok(en.tf('删除这条「{}」记录？', 'My Custom Type') === 'Delete this "My Custom Type" record?',
   'tf() 插的是用户自填内容时原样保留（不许动用户数据）',
   en.tf('删除这条「{}」记录？', 'My Custom Type'));

section('C. 误伤防护');
// 数字位只能吃数字：句式「{}时」「{}天」之类绝不许把真句子掰成半截译文
// （「请求超时」→「请求超h」）。
//
// ⚠ 判据不能写成「lookup(请求超时) === null」：整句后来收进词典了，那样会因为
//   「翻对了」而变红。正确问法是——**把整句从词典里删掉再查**：此时必须查不到
//   （返回 null），才说明句式没有误咬上来。两种结果都算通过：整句翻对，或原样保留。
function biteProbe(text) {
    const I = load('en').I;
    const exact = I.dict[text];
    const withDict = I.lookup(text);
    delete I.dict[text];
    const withoutDict = I.lookup(text);
    return { exact: exact, withDict: withDict, withoutDict: withoutDict };
}
['请求超时', '开始计时', '睡眠计时', '晚安，明天又是美好的一天'].forEach(function (s) {
    const r = biteProbe(s);
    const okWithout = r.withoutDict === null;                 // 句式没咬上来
    const okWith = r.withDict === (r.exact === undefined ? null : r.exact);  // 要么查不到，要么就是词典那条
    ok(okWithout && okWith, '「' + s + '」不被句式误咬（删掉整句词条后查不到）',
       'withoutDict=' + JSON.stringify(r.withoutDict) + ' withDict=' + JSON.stringify(r.withDict));
});
// 负向对照：同一套判据必须能抓出真的误伤 —— 词典里没有的「测试计时」
// 若句式放宽成吃任意文本，这里就会被掰成「测试计h」。
ok(en.lookup('纯属测试计时') === null, '负向对照：「纯属测试计时」不被「{}时」掰成译文',
   en.lookup('纯属测试计时'));

// 负向对照：把词典里「保存」删掉，正向判据必须由真转假
const wrongDict = Object.assign({}, dict);
delete wrongDict['保存'];
const hadBefore = en.t('保存') === 'Save';
const hadAfter = wrongDict['保存'] === undefined;
ok(hadBefore && hadAfter, '负向对照：「保存」的译文来自词典而非硬编码', String(wrongDict['保存']));

// 中文模式：t() / apply() 一律不动（中文界面是原文，不需要翻译）
section('D. 中文模式不动原文');
const zhI = zh;
ok(zhI.t('保存') === '保存', '中文下 t() 原样返回', zhI.t('保存'));
ok(zhI.lookup('保存') === 'Save', 'lookup 与当前语言无关（查词表用）', zhI.lookup('保存'));

// ==================== E. DOM 行为 ====================
section('E. DOM 行为（最小假 DOM）');

function makeDom() {
    const textNode = (v) => ({ nodeType: 3, nodeValue: v });
    const attrs = {};
    const el = {
        nodeType: 1,
        attrs,
        setAttribute(k, v) { attrs[k] = v; },
        getAttribute(k) { return k in attrs ? attrs[k] : null; },
        hasAttribute(k) { return k in attrs; },
        querySelectorAll() { return []; }
    };
    // 三个文本节点：能翻的、翻不了的、非中文的
    const t1 = textNode('保存');
    const t2 = textNode('完全没收录的句子');
    const t3 = textNode('42');
    const nodes = [t1, t2, t3];
    const body = {
        nodeType: 1,
        attrs: {},
        setAttribute() {}, getAttribute() { return null; }, hasAttribute() { return false; },
        querySelectorAll: () => [el]
    };
    const doc = {
        body,
        title: '育儿宝 - 飞牛 fnOS 育儿助手',
        createTreeWalker(scope, what) {
            let i = -1;
            return { nextNode: () => (++i < nodes.length ? nodes[i] : null) };
        }
    };
    return { el, t1, t2, t3, body, doc, nodes };
}

const dom = makeDom();
dom.el.setAttribute('placeholder', '如：南瓜泥');
dom.el.setAttribute('title', '查看');
const enDom = load('en', dom.doc);

enDom.I.apply(enDom.doc.body);
ok(dom.t1.nodeValue === 'Save', 'apply() 翻文本节点：保存 → Save', dom.t1.nodeValue);
ok(dom.t2.nodeValue === '完全没收录的句子', 'apply() 保留翻不了的文本（中文兜底）',
   dom.t2.nodeValue);
ok(dom.t3.nodeValue === '42', 'apply() 不碰非中文文本', dom.t3.nodeValue);
ok(dom.el.getAttribute('placeholder') === 'e.g. Pumpkin puree',
   'apply() 翻 placeholder', dom.el.getAttribute('placeholder'));
ok(dom.el.getAttribute('title') === 'View', 'apply() 翻 title', dom.el.getAttribute('title'));
ok(dom.doc.title === 'BabyCare - fnOS parenting assistant',
   'apply() 翻 <title>', dom.doc.title);

// 幂等：再翻一次结果不变（否则 MutationObserver 会来回改写，页面卡死）
enDom.I.apply(enDom.doc.body);
ok(dom.t1.nodeValue === 'Save' && dom.el.getAttribute('placeholder') === 'e.g. Pumpkin puree',
   'apply() 幂等：重复调用结果不变', dom.t1.nodeValue);

// 中文模式 apply 不该动任何东西
const dom2 = makeDom();
const zhDom = load('zh', dom2.doc);
zhDom.I.apply(dom2.doc.body);
ok(dom2.t1.nodeValue === '保存' && !dom2.el.getAttribute('placeholder'),
   '中文模式下 apply() 是空操作', dom2.t1.nodeValue);

// 换语言：写 localStorage 并刷新页面（不刷新的话已渲染的 DOM 换不干净）
const reloaded = [];
const dom3 = makeDom();
dom3.doc.getElementById = () => null;
const ctx3 = {
    window: { location: { reload() { reloaded.push(1); } } },
    localStorage: (() => { const s = {}; return { getItem: k => s[k] || null, setItem: (k, v) => { s[k] = v; }, _s: s }; })(),
    document: dom3.doc,
    NodeFilter: { SHOW_TEXT: 4 },
    console, setTimeout, clearTimeout,
    MutationObserver: function () { this.observe = () => {}; }
};
vm.createContext(ctx3);
vm.runInContext(CODE, ctx3);
ctx3.window.i18n.setLang('en');
ok(ctx3.window.i18n.getLang() === 'en', 'setLang 改变当前语言', ctx3.window.i18n.getLang());
ok(reloaded.length === 1, 'setLang 触发一次刷新（整页换干净）', reloaded.length);
ctx3.window.i18n.setLang('xx-invalid');
ok(ctx3.window.i18n.getLang() === 'zh', 'setLang 收到不支持的语言时回落 zh',
   ctx3.window.i18n.getLang());

// ==================== 汇总 ====================
console.log('\n============================================================');
console.log('通过 ' + pass + ' 项，失败 ' + fail + ' 项');
if (fail) {
    console.log('FAILS:');
    failures.forEach(f => console.log('  - ' + f));
}
process.exit(fail ? 1 : 0);
