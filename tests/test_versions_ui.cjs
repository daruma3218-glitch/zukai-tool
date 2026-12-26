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
  const page = {title: '', hidden: false, handlers: {}, body: {style: {}}, getElementById: element,
    addEventListener: (name, run) => { page.handlers[name] = run; },
    removeEventListener: (name, run) => { if (page.handlers[name] === run) delete page.handlers[name]; }};
  const context = vm.createContext({
    window: root, Notification, console, setTimeout: () => 0, clearTimeout() {}, alert: text => alerts.push(text),
    localStorage: {getItem: key => stored[key] ?? null, setItem: (key, value) => { stored[key] = value; }},
    document: page,
    fetch: async (url, options = {}) => {
      if (options.method === 'POST') {
        const body = JSON.parse(options.body || '{}');
        posts.push({url, body});
        const answer = reply ? await reply(url, body) : {status: 200, data: {}};
        return {ok: answer.status > 0 && answer.status < 400, status: answer.status, type: answer.type || 'basic', json: async () => answer.data};
      }
      if (url.includes('/api/items/')) {
        const now = typeof payload === 'function' ? await payload() : payload;
        return {ok: true, json: async () => ({items: [], ...now})};
      }
      if (url.includes('/api/retry-missing/')) return {ok: true, json: async () => ({enabled: false, code: 'nothing_missing'})};
      return {ok: true, json: async () => states[Math.min(state++, states.length - 1)]};
    },
  });
  vm.runInContext(source, context);
  return {element, posts, notices, alerts, stored, page, run: command => vm.runInContext(command, context)};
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


// 拡大画面の操作。画像読み込みの完了と採用APIの返答をそれぞれ制御する。
async function decisions(reply, changes = {}) {
  const items = [
    {...item, group:1, section:'前半'},
    {...item, group:1, section:'前半', index:2, filename:'diagram_001_b.png'},
    {...item, group:2, section:'後半', index:3, filename:'diagram_002.png'},
  ];
  const p = page({items, adopted:[], edits:[], ...changes}, {reply});
  await p.run('pollItems()');
  Object.assign(p.element('modalImg'), {complete:true, naturalWidth:640});
  p.run("jobStatus='completed'; openModal(1)");
  return p;
}

test('採用して次へは表示中の版を1回だけ保存し、同じ箇所の別案は飛ばす', async () => {
  const p = await decisions((url, body) => ({status:200, data:{adopted:[body.filename]}}), {edits:[version(1)]});
  p.element('instructText').value = '途中の指示';
  const save = p.run('adoptAndAdvance()');
  assert.equal(p.element('modalAdoptNext').disabled, true);
  await p.run('adoptAndAdvance()');
  await save;
  assert.equal(p.posts.length, 1);
  assert.deepEqual(p.posts[0].body, {filename:'diagram_001__e1.png', adopted:true, group:1});
  assert.equal(p.run('modalState.idx'), 3);
  assert.equal(p.run('modalDrafts.get("diagram_001.png")'), '途中の指示');
  assert.equal(p.element('modalAdoptNext').disabled, true); // 連打を次の画像に伝えない
});

test('保存失敗・採用確認なしでは同じ画像に残り、再試行できる', async () => {
  const answers = [{status:503, data:{error:'保存できません'}}, {status:200, data:{adopted:[]}},
    {status:200, data:{adopted:[item.filename]}}];
  const p = await decisions(() => answers.shift());
  for (const message of [/保存できません/, /保存を確認できません/]) {
    await p.run('adoptAndAdvance()');
    assert.match(p.element('modalRevisionError').textContent, message);
    assert.equal(p.run('modalState.idx'), 1);
    assert.equal(p.element('modalAdoptNext').disabled, false);
  }
  await p.run('adoptAndAdvance()');
  assert.equal(p.run('modalState.idx'), 3);
});

test('読み込み失敗からの再読み込み・要修正・別案採用済みでは自動採用しない', async () => {
  const p = await decisions();
  p.element('modalImg').naturalWidth = 0;
  p.element('modalImg').onerror();
  assert.equal(p.element('modalRetryImage').hidden, false);
  assert.equal(p.element('modalAdoptNext').disabled, true);
  await p.run('adoptAndAdvance()');
  p.run('loadModalImage()');
  p.element('modalImg').naturalWidth = 640;
  p.element('modalImg').onload();
  assert.equal(p.element('modalRetryImage').hidden, true);
  assert.equal(p.element('modalAdoptNext').disabled, false);
  for (const set of ["revisionSet.add('diagram_001.png')", "revisionSet.clear(); adoptedSet.add('diagram_001_b.png')",
                     "adoptedSet.clear(); modalState.pending='image_in_progress'"]) {
    p.run(set + '; renderModal()');
    assert.equal(p.element('modalAdoptNext').hidden, true);
    await p.run('adoptAndAdvance()');
  }
  assert.equal(p.posts.length, 0);
});

test('章内の最後では一覧に戻り、全章完了の時だけ保存へ移動。ZIPを勝手に取得しない', async () => {
  for (const complete of [false, true]) {
    const adopted = complete ? ['diagram_002.png'] : [];
    const p = await decisions(() => ({status:200, data:{adopted:[...adopted, item.filename]}}), {adopted});
    const focus = [];
    for (const id of ['adoptedBtn', 'resetSelectionBtn']) p.element(id).focus = () => focus.push(id);
    p.run("closeModal(); selectionView.chapter='前半'; rebuildGrid(Object.values(knownItems)); openModal(1)");
    assert.equal(p.element('modalAdoptNext').textContent, '採用して一覧へ');
    await p.run('adoptAndAdvance()');
    assert.equal(p.run('modalState'), null);
    assert.equal(p.run('selectionView.chapter'), '前半');
    assert.deepEqual(focus, [complete ? 'adoptedBtn' : 'resetSelectionBtn']);
    assert.equal(p.posts.length, 1);
  }
});

test('一覧へ戻った直後の同じ位置への連打だけを止める', async () => {
  const p = await decisions(() => ({status:200, data:{adopted:[item.filename,'diagram_002.png']}}));
  await p.run('adoptAndAdvance({clientX:110, clientY:155, detail:1, timeStamp:100})');
  assert.equal(p.run('modalState'), null);
  function blocked(type, overrides = {}) {
    let prevented = false, stopped = false;
    p.page.handlers[type]({type, clientX:111, clientY:160, button:0, detail:2, timeStamp:250,
      preventDefault() { prevented = true; }, stopImmediatePropagation() { stopped = true; }, ...overrides});
    assert.equal(prevented, stopped);
    return prevented;
  }
  assert.equal(blocked('pointerdown', {detail:0}), true);
  assert.equal(blocked('mousedown'), true);
  assert.equal(blocked('click'), true);
  assert.equal(blocked('dblclick'), true);
  for (const [type, options] of [['click',{detail:0}], ['click',{clientX:210}],
      ['click',{timeStamp:550}], ['mousedown',{button:2}]]) {
    p.run('guardReturnClick({clientX:110, clientY:155, detail:1, timeStamp:100})');
    assert.equal(blocked(type, options), false);
    // 別の操作が挟まれば、次の章の同じ位置に出たボタンはすぐ使える。
    assert.equal(p.page.handlers.click, undefined);
    assert.equal(p.page.handlers.pointerdown, undefined);
  }
});

test('採用の返答が遅れても、自分で移動した先や閉じた画面を変えない', async () => {
  for (const move of ['openModal(2)', 'closeModal()', 'openModal(1)']) {
    let release;
    const p = await decisions(() => new Promise(resolve => { release = resolve; }));
    const saved = p.run('adoptAndAdvance()');
    const view = p.run(move + '; modalState');
    release({status:200, data:{adopted:[item.filename]}});
    await saved;
    assert.equal(p.run('modalState'), view);
  }
});

const at = minute => `2026-12-24T10:${String(minute).padStart(2, '0')}:00`;

test('採用した版があればその版を出し、採用の後に出来た版があると知らせる', async () => {
  const edits = [version(1, {finished_at: at(1)}), version(2, {finished_at: at(5)})];
  const p = page({items: [item], edits, adopted: ['diagram_001__e1.png'], adopted_at: {'diagram_001__e1.png': at(3)}});
  await p.run('pollItems()');
  assert.equal(shownIn(card(p, 1)), 'diagram_001__e1.png');
  assert.match(card(p, 1), /新しい版あり/);
  p.run('openModal(1)');
  assert.equal(p.run('modalState.shown'), 'diagram_001__e1.png');
  // 両方が出来てから見比べて選んだ時は、知らせない
  const chosen = page({items: [item], edits, adopted: ['diagram_001__e1.png'], adopted_at: {'diagram_001__e1.png': at(6)}});
  await chosen.run('pollItems()');
  assert.equal(shownIn(card(chosen, 1)), 'diagram_001__e1.png');
  assert.doesNotMatch(card(chosen, 1), /新しい版あり/);
});

test('ほかの人が直して採用した版は、自分が別の画像を採用した時にも一緒に届く', async () => {
  // 終わった回を二人で開いている。相手が1番を直してその版を採用した後に、自分が2番を採用する
  const both = {adopted: ['diagram_001__e1.png', 'diagram_002.png'], adopted_at: {'diagram_001__e1.png': at(5), 'diagram_002.png': at(6)},
    edits: [version(1, {finished_at: at(4)})]};
  const p = page({items: [item, {...item, index: 2, filename: 'diagram_002.png'}], edits: [], adopted: []},
    {reply: () => ({status: 200, data: both})});
  await p.run('pollItems()');
  await p.run('toggleCardAdopted(2)');
  assert.equal(shownIn(card(p, 1)), 'diagram_001__e1.png');
  assert.match(card(p, 1), /aria-pressed="true"/);
  assert.doesNotMatch(card(p, 1), /新しい版あり/);
  assert.equal(p.element('adoptedLabel').textContent, '採用画像を保存（2枚・ZIP）');
  p.run('openModal(1)');
  assert.equal(p.run('modalState.shown'), 'diagram_001__e1.png');
});

test('手直しを頼んだ返事でも、ほかの人の採用を取り込む', async () => {
  const p = page({items: [item, {...item, index: 2, filename: 'diagram_002.png'}], edits: [], adopted: []},
    {reply: () => ({status: 200, data: {edit: version(1, {status: 'queued'}), edits: [version(1, {status: 'queued'})], adopted: ['diagram_002.png'], adopted_at: {'diagram_002.png': at(1)}}})});
  await p.run('pollItems()');
  await p.run("retypeImage(1, 'illustration')");
  assert.match(card(p, 1), /直し中/);
  assert.match(card(p, 2), /aria-pressed="true"/);
  assert.equal(p.element('adoptedLabel').textContent, '採用画像を保存（1枚・ZIP）');
});

test('押す前に頼んだ古い一覧が後から届いても、いま押した☆は戻らない', async () => {
  let release;
  const lists = [{items: [item], edits: [], adopted: []}, new Promise(done => { release = done; })];
  const p = page(() => lists.shift(), {reply: () => ({status: 200, data: {adopted: ['diagram_001.png'], adopted_at: {'diagram_001.png': at(1)}, edits: []}})});
  await p.run('pollItems()');
  const slow = p.run('pollItems()');
  await p.run('toggleCardAdopted(1)');
  release({items: [item], edits: [], adopted: []});
  await slow;
  assert.match(card(p, 1), /aria-pressed="true"/);
});

test('終わった回は、ほかの画面から戻った時に、ほかの人の採用を取り直す', async () => {
  const lists = [{items: [item], edits: [], adopted: []}, {items: [item], edits: [], adopted: ['diagram_001.png']}];
  const p = page(() => lists.shift());
  await p.run('pollItems()');
  await p.page.handlers.visibilitychange();  // 作っている間は、いつもの取り直しに任せる
  assert.equal(lists.length, 1);
  await p.run('pollStatus()');
  p.page.hidden = true;
  await p.page.handlers.visibilitychange();
  assert.equal(lists.length, 1);
  p.page.hidden = false;
  await p.page.handlers.visibilitychange();
  assert.match(card(p, 1), /aria-pressed="true"/);
});

test('ログイン切れと通信切れは、次に何をすればよいかを日本語で出す', async () => {
  const signedOut = page({items: [item], edits: [], adopted: []}, {reply: () => ({status: 0, type: 'opaqueredirect'})});
  await signedOut.run('pollItems()');
  await signedOut.run('toggleCardAdopted(1)');
  assert.match(signedOut.alerts[0], /ログインが切れました。別のタブで/);
  assert.match(card(signedOut, 1), /aria-pressed="false"/);
  const offline = page({items: [item], edits: [], adopted: []}, {reply: () => { throw new TypeError('Failed to fetch'); }});
  await offline.run('pollItems()');
  await offline.run('toggleCardAdopted(1)');
  await offline.run('toggleRevision(1)');
  assert.match(offline.alerts[0], /通信が途切れました/);
  assert.match(offline.element('selectionError').textContent, /通信が途切れました/);
  assert.match(card(offline, 1), /要修正にする/);  // 断られた印は付けない
});

test('直しが失敗した版や作っている途中の版は、一覧に出さない', async () => {
  const p = page({items: [item], edits: [version(1), version(2, {status: 'failed', error: '混み合っています'}), version(3, {source: 'diagram_001__e1.png', status: 'running'})], adopted: []});
  await p.run('pollItems()');
  assert.equal(shownIn(card(p, 1)), 'diagram_001__e1.png');
  assert.match(card(p, 1), /直し中/);
});

test('最後に頼んだ直しが失敗したら、一覧の札で分かる', async () => {
  const failed = version(2, {status: 'failed', error: '混み合っています', finished_at: at(5)});
  const badges = async (edits, adopted = [], adoptedAt = {}) => {
    const p = page({items: [item], edits, adopted, adopted_at: adoptedAt});
    await p.run('pollItems()');
    const found = card(p, 1);
    assert.doesNotMatch(found, /直し0/);
    return ['直し1', '直しに失敗', '直し中'].filter(text => found.includes(text));
  };
  assert.deepEqual(await badges([version(1, {status: 'interrupted', error: '再起動しました'})]), ['直しに失敗']);
  assert.deepEqual(await badges([version(1), failed]), ['直し1', '直しに失敗']);
  assert.deepEqual(await badges([failed, version(3)]), ['直し1']);                              // 頼み直して直った
  const e1 = 'diagram_001__e1.png';
  assert.deepEqual(await badges([version(1), failed], [e1], {[e1]: at(3)}), ['直し1', '直しに失敗']);  // 採用した後に頼んだ直しが失敗した
  assert.deepEqual(await badges([version(1), failed], [e1], {[e1]: at(6)}), ['直し1']);              // 失敗の後に選び終えた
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

// 作成画面の「図解を一気に生成する」から後ろだけを、本物のまま動かす
function startPage({answer, StartKey: keys = StartKey} = {}) {
  const html = template('upload.html');
  const script = html.slice(html.indexOf('    // フォーム送信'), html.lastIndexOf('  </script>'));
  const posts = [], handlers = {}, refreshed = [];
  const box = () => ({textContent: '', disabled: false, hidden: true, classList: {add() {}, remove() {}}});
  const context = vm.createContext({
    console, TypeError, encodeURIComponent, submitting: false, inMaterials: false,
    window: {StartKey: keys, location: {href: '/'}, addEventListener: (name, run) => { handlers[name] = run; }},
    StartKey: keys, form: {addEventListener: (name, run) => { handlers[name] = run; }},
    FormData: class extends FormData { constructor() { super(); this.set('manuscript_text', context.text); } },
    fetch: async (url, options) => { posts.push([url, options.body.get('start_key'), options.redirect]); return answer(); },
    submitBtn: box(), submitText: box(), errorBox: box(), countLabel: box(), concurrencyLabel: box(),
    targetCount: {value: '80'}, concurrency: {value: '2'}, checkedValue: () => 'gpt-image', saveSettings() {},
    ...Object.fromEntries(['applyProvider', 'updateEstimate', 'updateAdvancedSummary', 'updateSettingsNotice', 'updateInputReadiness']
      .map(name => [name, () => refreshed.push(name)])),
  });
  context.text = '原稿A';
  vm.runInContext(script, context);
  return {posts, refreshed, context, press: () => handlers.submit({preventDefault() {}}), show: persisted => handlers.pageshow({persisted})};
}
const accepted = () => ({ok: true, status: 200, type: 'basic', json: async () => ({job_id: 'j', redirect: '/progress/j'})});

test('開始の画面は番号を付けて送り、受け付けた回の画面へ進む', async () => {
  const p = startPage({answer: accepted});
  await p.press();
  assert.equal(p.posts[0][0], '/start');
  assert.match(p.posts[0][1], /^[\w-]{8,}$/);
  assert.equal(p.context.window.location.href, '/progress/j');
});

test('ログイン切れは押し直しを勧めず、通信切れだけ押し直しを勧める。どちらも同じ番号で押し直せる', async () => {
  const replies = [{ok: false, status: 0, type: 'opaqueredirect', json: async () => { throw new Error('読めない'); }}, null, accepted()];
  const p = startPage({answer: async () => { const next = replies.shift(); if (!next) throw new TypeError('Failed to fetch'); return next; }});
  await p.press();
  assert.match(p.context.errorBox.textContent, /ログインが切れています。別のタブで.*原稿は、この画面に残っています/);
  assert.doesNotMatch(p.context.errorBox.textContent, /通信/);
  assert.equal(p.context.submitting, false);
  await p.press();
  assert.match(p.context.errorBox.textContent, /通信が途切れました。もう一度押してください/);
  assert.equal(p.context.window.location.href, '/');
  await p.press();
  assert.equal(p.context.window.location.href, '/progress/j');
  assert.equal(new Set(p.posts.map(post => post[1])).size, 1);
  assert.deepEqual(p.posts.map(post => post[2]), ['manual', 'manual', 'manual']);
});

test('番号の部品が届かなくても始められ、原稿がアドレスに付いて送られることは無い', async () => {
  const p = startPage({answer: accepted, StartKey: null});
  await p.press();
  assert.deepEqual(p.posts.map(post => post[1]), ['']);
  assert.equal(p.context.window.location.href, '/progress/j');
  assert.match(template('upload.html'), /<form id="uploadForm"[^>]* onsubmit="return false">/);
});

test('生成の画面から戻った時は、欄に残っている原稿と設定に合わせて押せるようにする', async () => {
  const p = startPage({answer: accepted});
  p.show(false);  // 読み直して戻った時（ブラウザーが欄だけを戻す）
  assert.deepEqual(p.refreshed, ['applyProvider', 'updateEstimate', 'updateAdvancedSummary', 'updateSettingsNotice', 'updateInputReadiness']);
  assert.equal(p.context.countLabel.textContent, '80');
  await p.press();
  assert.equal(p.context.submitting, true);
  p.show(true);   // 画面がそのまま戻ってきた時は、次は新しい回なので番号も付け直す
  assert.equal(p.context.submitting, false);
  await p.press();
  assert.notEqual(p.posts[0][1], p.posts[1][1]);
});
