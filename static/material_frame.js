'use strict';
// Keep the address of a selected job bookmarkable in the materials workspace.
// No editor commands or content are exchanged. All writes stay on this origin.
(() => {
  if (window.parent === window) return;
  const host = 'https://sozai.apprendre.jp';
  document.documentElement.classList.add('in-materials');
  const notify = () => {
    window.parent.postMessage({type:'diagram-view-v1', path:location.pathname,
      photo:new URLSearchParams(location.search).get('photo') === 'full',
      retry:new URLSearchParams(location.search).get('retry') || '',
      card:document.getElementById('hubCard')?.value || new URLSearchParams(location.search).get('card') || ''
    }, host);
  };
  document.addEventListener('DOMContentLoaded', notify);
  window.addEventListener('pageshow', notify);
  window.addEventListener('message', event => {
    if (event.origin === host && event.source === window.parent && event.data === 'diagram-view-request-v1') notify();
  });
})();
