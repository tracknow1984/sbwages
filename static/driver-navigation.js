'use strict';
(() => {
  const page = document.querySelector('meta[name="driver-navigation"]');
  const offline = document.querySelector('#offline-summary');
  if (!page && !offline) return;
  const back = document.querySelector('[data-driver-back]');
  const switcher = document.querySelector('.driver-back-switch');
  const fallback = back?.getAttribute('href');
  const key = 'binflow.driverPages';
  const scope = page?.content;
  const current = page?.dataset.page;
  const valid = path => typeof path === 'string' && /^\/(employee|binflow)\//.test(path)
    && !/[\\\r\n]/.test(path) && path.length < 1500;
  let usingParent = false;
  function update() {
    let previous;
    try {
      const saved = JSON.parse(sessionStorage.getItem(key) || 'null');
      let paths = saved?.scope === scope && Array.isArray(saved.paths) ? saved.paths.filter(valid) : [];
      if (page.hasAttribute('data-root')) paths = [];
      // Returning to an earlier screen, refreshing or saving a form must not add a loop.
      if (valid(current)) {
        const index = paths.indexOf(current);
        if (index >= 0) paths = paths.slice(0,index);
        previous = paths.at(-1);
        paths.push(current);
      } else {
        previous = paths.at(-1);
        if (previous === location.pathname + location.search) previous = paths.at(-2);
      }
      sessionStorage.setItem(key,JSON.stringify({scope,paths:paths.slice(-32)}));
    } catch (_) { /* The server-rendered parent also works with storage disabled. */ }
    if (!back || back.hasAttribute('data-driver-step')) return;
    usingParent = !previous;
    back.setAttribute('href',previous || fallback);
    if (switcher) {
      switcher.hidden = Boolean(previous);
      back.hidden = !previous;
    }
  }
  if (page) {
    update();
    window.addEventListener('pageshow', event => { if (event.persisted) update(); });
  }
  if (!back) return;
  const message = document.querySelector('[data-back-message]');
  function explain(text) {
    message.textContent = text;
    message.hidden = false;
  }
  function showOfflineSummary(show) {
    offline.hidden = !show;
    document.querySelector('#offline-scanner').hidden = show;
    back.hidden = show;
    (show ? document.querySelector('#resume-scanner') : back).focus();
  }
  document.querySelector('#resume-scanner')?.addEventListener('click', () => showOfflineSummary(false));
  function goBack(event) {
    message.hidden = true;
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    // Step back inside a prestart or close the live camera before leaving its page.
    const step = document.querySelector('.bf-inspection-nav [data-inspection-back]:not([hidden])');
    const camera = document.querySelector('[data-camera-stop]:not([hidden])');
    if (document.querySelector('[data-scan-form][aria-busy="true"]')) {
      event.preventDefault();
      explain('Saving this scan. Tap Back again once it is saved.');
    } else if (step || camera) {
      event.preventDefault();
      (step || camera).click();
    } else if (!navigator.onLine) {
      event.preventDefault();
      if (offline) showOfflineSummary(true);
      else explain('Offline. Reconnect to go back. Saved scans will sync automatically.');
    } else if (usingParent) {
      // An app shortcut or direct link has no previous page. Don't add the child
      // as the Back target of its own parent when following the fallback.
      try { sessionStorage.removeItem(key); } catch (_) {}
    }
  }
  back.addEventListener('click',goBack);
  switcher?.addEventListener('submit',goBack);
  window.addEventListener('online',() => { message.hidden = true; });
})();
