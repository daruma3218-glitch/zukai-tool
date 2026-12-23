'use strict';
// 生成の開始に付ける番号。通信が切れた後に同じ内容のまま押し直しても、同じ回が2つできないようにする（2026-12-23）。
// 番号は、送る内容そのものを比べて決める。入力の知らせ（input・change）で付け直す作りだと、ドラッグで入れた原稿や
// カードから読んだ原稿では知らせが来ず、別の原稿なのに前の回が開いた（2026-12-24）。
(root => {
  const fresh = () => root.crypto?.randomUUID ? root.crypto.randomUUID() : 's' + Date.now() + Math.random().toString(36).slice(2);
  // ファイルは名前・大きさ・更新日時で見分ける。選んでいない欄も空のファイルとして入ってくる
  const plain = value => typeof value === 'string' ? value : value?.name ? [value.name, value.size, value.lastModified] : '';
  const contents = data => JSON.stringify([...data.entries()].filter(([name]) => name !== 'start_key').map(([name, value]) => [name, plain(value)]));

  function create(make = fresh) {
    const keys = new Map();
    return {
      // 同じ内容なら、間に別の内容を送っていても同じ番号
      of(data) {
        const text = contents(data);
        if (!keys.has(text)) keys.set(text, make());
        return keys.get(text);
      },
      clear() { keys.clear(); },
    };
  }
  const api = {create};
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.StartKey = api;
})(typeof window === 'object' ? window : globalThis);
