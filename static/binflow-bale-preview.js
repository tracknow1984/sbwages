'use strict';
document.addEventListener('click', event => {
  const link = event.target.closest('[data-bale-preview]');
  if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  const dialog = document.getElementById(link.dataset.balePreview);
  if (!dialog || typeof dialog.showModal !== 'function') return;
  dialog.showModal();
  event.preventDefault();
});
