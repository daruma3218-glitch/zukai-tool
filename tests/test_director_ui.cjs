const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

const html = fs.readFileSync(path.join(__dirname, '../templates/progress.html'), 'utf8');
const source = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)][0][1].replace('    tick();', '');

function page(itemsPayload, status = 'completed', statusPayload = null, photoMode = 'original', extra = {}) {
  const elements = new Map();
  const element = id => {
    if (!elements.has(id)) {
      const classes = new Set(['actions', 'adoptedBtn', 'adoptHint', 'retentionNote'].includes(id) ? ['hidden'] : []);
      elements.set(id, {
        textContent: '', innerHTML: '', style: {}, href: '', className: '',
        classList: {
          toggle: (name, on) => on ? classes.add(name) : classes.delete(name),
          contains: name => classes.has(name),
        },
        querySelectorAll: () => [],
        setAttribute() {},
      });
    }
    return elements.get(id);
  };
  const context = vm.createContext({
    window: {}, console, setTimeout: () => 0, clearTimeout() {}, ...extra,
    document: { getElementById: element, addEventListener() {} },
    fetch: async url => ({ ok: true, json: async () => url.includes('/api/items/')
      ? itemsPayload
      : (statusPayload || { status, succeeded: 2, phase: 3, percent: 100 }) }),
  });
  vm.runInContext(source.replace('{{ photo_mode }}', photoMode), context);
  return { element, run: command => vm.runInContext(command, context) };
}

const candidates = {
  available_images: 2,
  items: [
    { index: 1, group: 1, variant: 'a', variant_label: '図解', status: 'ok', filename: 'diagram_001_a.png', excerpt: '抜粋A' },
    { index: 2, group: 1, variant: 'b', variant_label: '地図', status: 'ok', filename: 'diagram_001_b.png', excerpt: '抜粋A' },
  ],
  adopted: ['diagram_001_b.png'],
  edits: [{ id: 'e', source: 'diagram_001_a.png', output: 'diagram_001_a__e1.png', status: 'running', label: '文字を全部消す' }],
  retention: { days: 30, expires_at: '2026-10-24T10:00' },
};

test('順番待ちの手直しは完了扱いにせず、待機と処理中を分ける', async () => {
  const waiting = { ...candidates, edits: [{ ...candidates.edits[0], status: 'queued' }] };
  const p = page(waiting);
  await p.run('pollItems()');
  p.element('modalImg').src = '';
  p.run("modalState = {idx: 1, source: 'diagram_001_a.png', shown: 'diagram_001_a.png', pending: 'diagram_001_a__e1.png'}; renderModal()");
  assert.match(p.element('versionStrip').innerHTML, /順番待ち/);
  assert.match(p.element('editStatus').textContent, /処理中 0件・順番待ち 1件/);
  assert.equal(p.run('modalState.pending'), 'diagram_001_a__e1.png');
  assert.doesNotMatch(p.element('versionStrip').innerHTML, /src="[^\"]+__e1.png/);
});

test('再起動による中断を表示し、未生成画像を待機中にしない', async () => {
  const p = page({items: [{index: 1, status: 'interrupted'}]}, 'interrupted');
  await p.run('pollStatus()');
  await p.run('pollItems()');
  assert.match(p.element('statusBadge').innerHTML, /中断/);
  assert.match(p.element('imgGrid').innerHTML, /中断（未生成）/);
  assert.equal(p.element('restartBtn').classList.contains('hidden'), false);
});

test('候補は同じ抜粋の案を横に並べ、案の番号と種類を出す', async () => {
  const p = page(candidates);
  await p.run('pollItems()');
  const grid = p.element('imgGrid');
  assert.equal(grid.className, 'space-y-3');
  assert.match(grid.innerHTML, /No\.001/);
  assert.match(grid.innerHTML, /001a/);
  assert.match(grid.innerHTML, /001b/);
  assert.match(grid.innerHTML, /地図/);
  assert.match(grid.innerHTML, /diagram_001_a\.png\?preview=card/);
  assert.doesNotMatch(p.run("imageUrl('diagram_001_a.png')"), /preview/);
});

test('一覧の先読みは2件ずつ。画面外、更新済み、取得失敗のカードで詰まらない', async () => {
  let notify;
  class Observer {
    constructor(fn) { notify = fn; }
    unobserve() {}
    observe() {}
    disconnect() {}
  }
  const p = page(candidates, 'completed', null, 'original', {IntersectionObserver: Observer});
  await p.run('pollItems()');
  assert.match(p.element('imgGrid').innerHTML, /data-preview="[^"]+preview=card/);
  const images = Array.from({length: 7}, (_, i) =>
    ({isConnected: true, dataset: {preview: 'url' + i}}));
  notify(images.map(target => ({target, isIntersecting: true})));
  assert.equal(images.filter(i => i.src).length, 2);
  notify([{target: images[2], isIntersecting: false}]);
  images[3].isConnected = false;
  images[0].onerror();
  assert.equal(images[4].src, 'url4');
  p.run("observeCards(els.imgGrid)");
  images[1].onload();
  images[4].onload();
  assert.equal(p.run('loadingCards'), 0);
  assert.equal(images.filter(i => i.src).length, 3);
  notify([{target: images[2], isIntersecting: true}]);
  assert.equal(images[2].src, 'url2');
});

test('採用した画像があると「採用画像を保存」を枚数つきで出す', async () => {
  const p = page(candidates);
  await p.run('pollItems()');
  assert.equal(p.element('adoptedBtn').classList.contains('hidden'), false);
  assert.match(p.element('adoptedLabel').textContent, /採用画像を保存（1枚・ZIP）/);
  assert.match(p.element('adoptedBtn').href, /^\/download-adopted\//);
  assert.match(p.element('imgGrid').innerHTML, /★/);
});

test('帯なし表示を選ぶと一覧・拡大・単体保存・採用分と全候補のZIPが同じ画角を使う', async () => {
  const p = page(candidates, 'completed', null, 'full');
  p.element('adoptStart').value = '12';
  await p.run('pollItems()');
  assert.match(p.element('imgGrid').innerHTML, /diagram_001_a\.png\?photo=full&preview=card/);
  assert.match(p.element('downloadBtn').href, /\?photo=full$/);
  assert.match(p.element('adoptedBtn').href, /\?start=12&photo=full$/);
  p.element('modalImg').src = '';
  p.run("modalState = {idx: 1, source: 'diagram_001_a.png', shown: 'diagram_001_a.png'}; renderModal()");
  assert.match(p.element('modalImg').src, /diagram_001_a\.png\?photo=full$/);
  assert.equal(p.element('modalDownload').href, p.element('modalImg').src);
  assert.match(p.element('versionStrip').innerHTML, /diagram_001_a\.png\?photo=full/);
});

test('手直し中の画像に印を出し、公開後の整理を知らせる', async () => {
  const p = page(candidates);
  await p.run('pollItems()');
  assert.match(p.element('imgGrid').innerHTML, /直し中/);
  assert.equal(p.element('retentionNote').classList.contains('hidden'), false);
  assert.match(p.element('retentionNote').textContent, /動画公開から30日後以降/);
  assert.match(p.element('retentionNote').textContent, /採用画像を含めて整理/);
});

test('採用の有無にかかわらず保存指定を知らせる', async () => {
  const p = page({ ...candidates, adopted: [], edits: [] });
  await p.run('pollItems()');
  assert.match(p.element('retentionNote').textContent, /動画公開から30日後以降/);
  assert.match(p.element('retentionNote').textContent, /画像の保存を指定/);
});

test('保存期限の整理後は、採用画像だけを残したと知らせる', async () => {
  const p = page({ ...candidates, retention: { days: 30, expires_at: null, trimmed: true } });
  await p.run('pollItems()');
  assert.equal(p.element('retentionNote').classList.contains('hidden'), false);
  assert.match(p.element('retentionNote').textContent, /採用した画像だけを残しています/);
});

test('公開済みの回は、公開日と片付ける日を目立つ帯で知らせ、「残す」にしたら日付を出さない', async () => {
  const note = async extra => {
    const p = page({ ...candidates, retention: { days: 30, expires_at: null, trimmed: false, ...extra } });
    await p.run('pollItems()');
    assert.equal(p.element('retentionKeep').classList.contains('hidden'), false);  // 残す指定への入口は、いつも一緒に出る
    return p.element('retentionNote');
  };
  const due = await note({ published: '2026/12/01', due: '2026/12/31' });
  assert.match(due.textContent, /2026\/12\/01 に公開済み.*2026\/12\/31 以降に、採用した画像も含めて自動で片付けます/);
  assert.match(due.textContent, /「この案件の画像を残す」/);
  assert.equal(due.classList.contains('release-soon'), true);
  assert.equal(due.classList.contains('hidden'), false);
  const pinned = await note({ pinned: true });
  assert.match(pinned.textContent, /「残す」に指定されています/);
  assert.equal(pinned.classList.contains('release-soon'), false);
  assert.equal(pinned.classList.contains('hidden'), false);
});

test('1案のジョブは従来どおりの格子で、採用が無ければ採用ボタンを隠す', async () => {
  const p = page({ available_images: 1, items: [{ index: 1, status: 'ok', filename: 'diagram_001.png' }] });
  await p.run('pollItems()');
  assert.match(p.element('imgGrid').className, /^grid /);
  assert.equal(p.element('adoptedBtn').classList.contains('hidden'), true);
  assert.equal(p.element('adoptHint').classList.contains('hidden'), false);
  assert.equal(p.element('retentionNote').classList.contains('hidden'), true);
  assert.equal(p.element('retentionKeep').classList.contains('hidden'), true);
});


test('4つの段階: 抽出中は②が進行中で①は完了、経過時間も出す', async () => {
  const p = page(candidates, 'running', { status: 'running', phase: 1, percent: 12,
    message: '視覚化ポイントを 10 個抽出中...', elapsed_seconds: 75 });
  await p.run('pollStatus()');
  assert.match(p.element('step1').className, /green/);
  assert.match(p.element('step2').className, /purple/);
  assert.match(p.element('step3').className, /gray/);
  assert.equal(p.element('elapsedNote').textContent, '経過 1分15秒');
});

test('4つの段階: 完了で全部済み、止まった時はその段階を赤で示す', async () => {
  const done = page(candidates, 'completed', { status: 'completed', phase: 3, percent: 100, elapsed_seconds: 575 });
  await done.run('pollStatus()');
  [1, 2, 3, 4].forEach(n => assert.match(done.element(`step${n}`).className, /green/));
  assert.equal(done.element('elapsedNote').textContent, '所要 9分35秒');
  const failed = page(candidates, 'error', { status: 'error', phase: 2, percent: 30, elapsed_seconds: 200 });
  await failed.run('pollStatus()');
  assert.match(failed.element('step3').className, /red/);
});

test('採用の内訳と、番号の開始つきの採用分ZIP', async () => {
  const p = page({ ...candidates, adopted: ['diagram_001_b.png', 'diagram_001_a__e1.png'] });
  await p.run('pollItems()');
  assert.equal(p.element('adoptTools').classList.contains('hidden'), false);
  assert.equal(p.element('adoptSummary').textContent,
    '採用 2枚（地図 1・図解 1）／ 採用が決まった箇所 1 / 1');
  assert.match(p.element('adoptedBtn').href, /\?start=1$/);
  p.element('adoptStart').value = '105';
  await p.run('updateDownload()');
  assert.match(p.element('adoptedBtn').href, /\?start=105$/);
});
