// 一覧に出す版・手直しの失敗の理由と「もう一度」・終わりの知らせ・開始の番号（2026-12-24）
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');
const StartKey = require('../static/start_key.js');

const template = name => fs.readFileSync(path.join(__dirname, '../templates', name), 'utf8');
const source = [...template('progress.html').matchAll(/<script>([\s\S]*?)<\/script>/g)][0][1].replace('    tick();', '');

function page(payload = {}, {states = [{status: 'completed', succeeded: 1, phase: 3, percent: 100}], reply = null, stored = {}} = {}) {
  const nodes = new Map(), posts = [], notices = [], alerts = [];
  const element = id => {
    if (!nodes.has(id)) {
      const classes = new Set(), handlers = {};
      nodes.set(id, {
        textContent: '', innerHTML: '', style: {}, href: '', className: '', value: '', src: '', open: false, handlers,
        classList: {
          toggle: (name, on) => on ? classes.add(name) : classes.delete(name),
          contains: name => classes.has(name), add: name => classes.add(name), remove: name => classes.delete(name),
        },
        querySelectorAll: () => [], setAttribute() {}, focus() {},
        addEventListener: (name, run) => { handlers[name] = run; },
      });
    }
    return nodes.get(id);
  };
  class Notification {
    constructor(title, options) { notices.push([title, options.body]); }
    static permission = 'granted';
    close() {}
  }
  const root = {addEventListener() {}, Notification};
  root.top = root;
  let state = 0;
  const context = vm.createContext({
    window: root, Notification, console, setTimeout: () => 0, clearTimeout() {}, alert: text => alerts.push(text),
    localStorage: {getItem: key => stored[key] ?? null, setItem: (key, value) => { stored[key] = value; }},
    document: {title: '', body: {style: {}}, getElementById: element, addEventListener() {}},
    fetch: async (url, options = {}) => {
      if (options.method === 'POST') {
        const body = JSON.parse(options.body || '{}');
        posts.push({url, body});
        const answer = reply ? reply(url, body) : {status: 200, data: {}};
        return {ok: answer.status < 400, status: answer.status, json: async () => answer.data};
      }
      if (url.includes('/api/items/')) return {ok: true, json: async () => ({items: [], ...payload})};
      if (url.includes('/api/retry-missing/')) return {ok: true, json: async () => ({enabled: false, code: 'nothing_missing'})};
      return {ok: true, json: async () => states[Math.min(state++, states.length - 1)]};
    },
  });
  vm.runInContext(source, context);
  return {element, posts, notices, alerts, stored, run: command => vm.runInContext(command, context)};
}
function card(p, idx) {
  const grid = p.element('imgGrid').innerHTML, start = grid.indexOf(`id="card-${idx}"`);
  const next = grid.indexOf('id="card-', start + 1);
  return grid.slice(start, next === -1 ? undefined : next);
}
const shownIn = html => html.match(/images\/([^"?]+)\?preview=card/)?.[1];

const item = {index: 1, status: 'ok', filename: 'diagram_001.png', type: 'diagram', variant_label: '図解', excerpt: '抜粋'};
const version = (n, more = {}) => ({id: 'e' + n, source: n > 1 ? `diagram_001__e${n - 1}.png` : 'diagram_001.png',
  output: `diagram_001__e${n}.png`, action: 'instruct', instruction: '指示' + n, label: '指示して直す', status: 'ok', ...more});

test('直した画像は、一覧に最新の版を出し、☆はその版を採用する', async () => {
  const p = page({items: [item], edits: [version(1), version(2)], adopted: []},
    {reply: () => ({status: 200, data: {adopted: ['diagram_001__e2.png']}})});
  await p.run('pollItems()');
  assert.equal(shownIn(card(p, 1)), 'diagram_001__e2.png');
  await p.run('toggleCardAdopted(1)');
  assert.deepEqual(p.posts[0].body, {filename: 'diagram_001__e2.png', adopted: true, group: 1});
  assert.equal(shownIn(card(p, 1)), 'diagram_001__e2.png');
  assert.doesNotMatch(card(p, 1), /新しい版あり|版を採用/);
});

test('採用した版があればその版を出し、後から直した版があると知らせる', async () => {
  const p = page({items: [item], edits: [version(1), version(2)], adopted: ['diagram_001__e1.png']});
  await p.run('pollItems()');
  assert.equal(shownIn(card(p, 1)), 'diagram_001__e1.png');
  assert.match(card(p, 1), /新しい版あり/);
  p.run('openModal(1)');
  assert.equal(p.run('modalState.shown'), 'diagram_001__e1.png');
});

test('直しが失敗した版や作っている途中の版は、一覧に出さない', async () => {
  const p = page({items: [item], edits: [version(1), version(2, {status: 'failed', error: '混み合っています'}), version(3, {source: 'diagram_001__e1.png', status: 'running'})], adopted: []});
  await p.run('pollItems()');
  assert.equal(shownIn(card(p, 1)), 'diagram_001__e1.png');
  assert.match(card(p, 1), /直し中/);
});

test('最後に頼んだ直しが失敗したら、一覧の札で分かる', async () => {
  const failed = version(2, {status: 'failed', error: '混み合っています'});
  const badges = async (edits, adopted = []) => {
    const p = page({items: [item], edits, adopted});
    await p.run('pollItems()');
    const found = card(p, 1);
    assert.doesNotMatch(found, /直し0/);
    return ['直し1', '直しに失敗', '直し中'].filter(text => found.includes(text));
  };
  assert.deepEqual(await badges([version(1, {status: 'interrupted', error: '再起動しました'})]), ['直しに失敗']);
  assert.deepEqual(await badges([version(1), failed]), ['直し1', '直しに失敗']);
  assert.deepEqual(await badges([failed, version(3)]), ['直し1']);                              // 頼み直して直った
  assert.deepEqual(await badges([version(1), failed], ['diagram_001__e1.png']), ['直し1']);     // もう選び終えた
  assert.deepEqual(await badges([failed, version(3, {status: 'running'})]), ['直し中']);
});

test('同じ画像から2つの版を採用していると、枚数が分かる', async () => {
  const p = page({items: [item], edits: [version(1), version(2)], adopted: ['diagram_001.png', 'diagram_001__e2.png']});
  await p.run('pollItems()');
  assert.equal(shownIn(card(p, 1)), 'diagram_001__e2.png');
  assert.match(card(p, 1), /2版を採用/);
  assert.doesNotMatch(card(p, 1), /新しい版あり/);
});

test('種類の札は、出している版に合わせる', async () => {
  const map = {...item, type: 'map', render: 'map', variant_label: '地図'};
  const retyped = version(1, {action: 'retype', target_type: 'realphoto', label: '実写風で作り直し'});
  const p = page({items: [map], edits: [retyped, version(2)], adopted: []});
  await p.run('pollItems()');
  assert.equal(shownIn(card(p, 1)), 'diagram_001__e2.png');
  assert.match(card(p, 1), /実写風（作り直し）/);  // 作り直した版をさらに直しても、種類は実写風のまま
  p.run("adoptedSet = new Set(['diagram_001.png']); rebuildGrid(Object.values(knownItems))");
  assert.equal(shownIn(card(p, 1)), 'diagram_001.png');
  assert.doesNotMatch(card(p, 1), /作り直し）/);
});

test('簡単な指示で描いた絵には印を付け、作り直した版を出している間は外す', async () => {
  const p = page({items: [{...item, fallback: true}], edits: [], adopted: []});
  await p.run('pollItems()');
  assert.match(card(p, 1), /簡易版/);
  p.run(`editsList = [${JSON.stringify(version(1))}]; rebuildGrid(Object.values(knownItems))`);
  assert.match(card(p, 1), /簡易版/);
  p.run(`editsList = [${JSON.stringify(version(1, {action: 'retype', target_type: 'illustration'}))}]; rebuildGrid(Object.values(knownItems))`);
  assert.doesNotMatch(card(p, 1), /簡易版/);
});

test('描けなかった画像と中断した画像に、理由を出す', async () => {
  const p = page({items: [{index: 1, status: 'failed', error: '画像AIが混み合っています'},
    {index: 2, status: 'interrupted', error: '保存先の空きが足りません'}, {index: 3, status: 'pending', error: '出さない'}]});
  await p.run('pollItems()');
  assert.match(card(p, 1), /画像AIが混み合っています/);
  assert.match(card(p, 2), /保存先の空きが足りません/);
  assert.doesNotMatch(card(p, 3), /figure-reason/);
});

test('地図以外の断り書きに「地図のメモ」と付けない', async () => {
  const p = page({items: [{...item, notes: ['簡単な指示で描きました']}, {...item, index: 2, filename: 'diagram_002.png', render: 'map', notes: ['国境は概略です']}]});
  await p.run('pollItems()');
  p.run('openModal(1)');
  assert.equal(p.element('modalNotes').textContent, '注意: 簡単な指示で描きました');
  p.run('openModal(2)');
  assert.equal(p.element('modalNotes').textContent, '地図のメモ: 国境は概略です');
});

test('失敗した直しは理由と指示を出し、同じ内容でもう一度頼める', async () => {
  const failed = version(2, {status: 'failed', error: '画像AIの<混雑>で直せませんでした'});
  const again = version(3, {source: failed.source, instruction: failed.instruction, status: 'queued'});
  const p = page({items: [item], edits: [version(1), failed], adopted: []},
    {reply: () => ({status: 200, data: {edit: again, edits: [version(1), failed, again]}})});
  await p.run('pollItems()');
  p.run('openModal(1)');
  const strip = () => p.element('versionStrip').innerHTML;
  assert.match(strip(), /画像AIの&lt;混雑&gt;で直せませんでした/);
  assert.match(strip(), /「指示2」/);
  assert.match(strip(), /同じ内容でもう一度/);
  await p.run("repeatEdit('e2')");
  assert.deepEqual(p.posts[0].body, {source: 'diagram_001__e1.png', action: 'instruct', instruction: '指示2', target_type: ''});
  assert.equal(p.run('modalState.pending'), 'diagram_001__e3.png');
  assert.doesNotMatch(strip(), /同じ内容でもう一度/);  // もう頼んであるので、二重に押せない
});

test('もう一度が受け付けられなければ理由を出し、ボタンは残す', async () => {
  const failed = version(1, {action: 'retype', target_type: 'map', instruction: '', status: 'interrupted', error: '更新で止まりました'});
  const p = page({items: [item], edits: [failed], adopted: []}, {reply: () => ({status: 400, data: {error: 'いまは受け付けられません'}})});
  await p.run('pollItems()');
  p.run('openModal(1)');
  await p.run("repeatEdit('e1')");
  assert.deepEqual(p.posts[0].body, {source: 'diagram_001.png', action: 'retype', instruction: '', target_type: 'map'});
  assert.deepEqual(p.alerts, ['いまは受け付けられません']);
  assert.match(p.element('versionStrip').innerHTML, /同じ内容でもう一度/);
});

test('「画像を直す」は、開いたままにした人には次も開いた状態で出す', () => {
  const p = page();
  const tools = p.element('modalEditTools');
  assert.equal(tools.open, false);
  tools.open = true;
  tools.handlers.toggle();
  assert.equal(page({}, {stored: p.stored}).element('modalEditTools').open, true);
  tools.open = false;
  tools.handlers.toggle();
  assert.equal(page({}, {stored: p.stored}).element('modalEditTools').open, false);
});

test('終わっている回を開いただけでは知らせず、作っている所を見ていた時だけ知らせる', async () => {
  const old = page();
  await old.run('pollStatus()');
  assert.deepEqual(old.notices, []);
  const seen = page({}, {states: [{status: 'running', phase: 3, percent: 50}, {status: 'completed', succeeded: 24, failed: 1, phase: 3, percent: 100}]});
  await seen.run('pollStatus()');
  await seen.run('pollStatus()');
  await seen.run('pollStatus()');
  assert.equal(seen.notices.length, 1);
  assert.match(seen.notices[0].join(' '), /生成完了.*成功 24 枚・失敗 1 枚/);
});

test('途中で止まった時も知らせる。自分で中止した時は知らせない', async () => {
  const stopped = page({}, {states: [{status: 'running', phase: 1}, {status: 'error', phase: 2, message: '止まりました'}]});
  await stopped.run('pollStatus()');
  await stopped.run('pollStatus()');
  assert.match(stopped.notices[0][0], /途中で止まりました/);
  const cancelled = page({}, {states: [{status: 'running', phase: 1}, {status: 'cancelled', phase: 2}]});
  await cancelled.run('pollStatus()');
  await cancelled.run('pollStatus()');
  assert.deepEqual(cancelled.notices, []);
});

test('再生成の確認に、指示が無くて作れない枚数と番号を出す', async () => {
  const p = page({}, {states: [{status: 'error', phase: 3}]});
  await p.run('pollStatus()');
  await p.run(`(async () => {
    loadRetryPlan = async () => (retryPlan = {count: 3, ai_images: 3, maps: 0, kept: 10, unplanned: ['4', '9b'], model: 'm', quality: 'medium', concurrency: 4, plan_token: 't'});
    await showRetryConfirmation();
  })()`);
  assert.match(p.element('retrySummary').textContent, /再生成 3枚.*完成済み 10枚を保持.*画像の指示が無く作れない 2枚（No\.4・9b）/);
});

test('同じ内容の押し直しは同じ番号、違う内容なら別の番号で始める', () => {
  let made = 0;
  const keys = StartKey.create(() => 'k' + ++made);
  const form = entries => { const data = new FormData(); entries.forEach(([name, value]) => data.set(name, value)); return data; };
  const first = keys.of(form([['manuscript', '原稿A'], ['target', '20']]));
  assert.equal(keys.of(form([['manuscript', '原稿A'], ['target', '20'], ['start_key', first]])), first);
  assert.notEqual(keys.of(form([['manuscript', '原稿A'], ['target', '30']])), first);
  assert.equal(keys.of(form([['manuscript', '原稿A'], ['target', '20']])), first);
  keys.clear();
  assert.notEqual(keys.of(form([['manuscript', '原稿A'], ['target', '20']])), first);
});

test('開始の画面は番号を付けて送り、戻ってきた時は付け直して押せるように戻す', () => {
  const html = template('upload.html');
  assert.match(html, /filename='start_key\.js'/);
  const submit = html.slice(html.indexOf('const formData = new FormData(form);'));
  assert.ok(submit.indexOf("formData.set('start_key', startKeys.of(formData))") < submit.indexOf("fetch('/start'"));
  const back = html.slice(html.indexOf("window.addEventListener('pageshow'"), html.indexOf("form.addEventListener('submit'"));
  assert.match(back, /if \(!e\.persisted\) return;/);
  assert.match(back, /startKeys\.clear\(\);/);
  assert.match(back, /submitting = false; updateInputReadiness\(\);/);
});
