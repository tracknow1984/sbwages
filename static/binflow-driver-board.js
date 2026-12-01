'use strict';
(() => {
  const board = document.querySelector('[data-driver-board]');
  const token = document.querySelector('meta[name="bf-driver-presence"]')?.content;
  if (!board && !token) return;
  let busy = false;
  async function update() {
    if (busy || document.hidden) return;
    busy = true;
    try {
      if (token) await fetch('/binflow/driver/presence', {method:'POST',body:new URLSearchParams({csrf:token})});
      if (board) {
        const response = await fetch(board.dataset.driverBoard,{cache:'no-store'});
        if (!response.ok || response.redirected) throw new Error();
        board.querySelector('[data-board-rows]').innerHTML = await response.text();
        board.querySelector('[data-board-fresh]').textContent = 'Updated '+new Date().toLocaleTimeString('en-AU');
      }
    } catch (_) {
      if (board) board.querySelector('[data-board-fresh]').textContent = 'Connection interrupted · showing last update';
    } finally { busy = false; }
  }
  window.setInterval(update,board ? 20000 : 30000);
  document.addEventListener('visibilitychange',update);
  window.addEventListener('online',update);
  if (token) update();
})();
