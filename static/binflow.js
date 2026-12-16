'use strict';
(() => {
  const root = document.querySelector('.bf');
  if (!root) return;
  root.querySelectorAll('[data-calendar-open]').forEach(button => button.addEventListener('click', () => {
    const dialog = document.getElementById(button.dataset.calendarOpen);
    if (dialog instanceof HTMLDialogElement) dialog.showModal();
  }));
  root.querySelectorAll('.bf-calendar-dialog').forEach(dialog => {
    dialog.querySelectorAll('[data-calendar-close]').forEach(button => button.addEventListener('click', () => dialog.close()));
    dialog.addEventListener('click', event => {
      if (event.target !== dialog) return;
      const rect = dialog.getBoundingClientRect();
      if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) dialog.close();
    });
  });
  root.querySelectorAll('[data-print]').forEach(button => button.addEventListener('click', () => window.print()));
  root.querySelectorAll('[data-autosubmit]').forEach(select => select.addEventListener('change', () => select.form.requestSubmit()));
  const preselect = root.querySelector('[data-label-preselect]');
  if (preselect) {
    const boxes = [...preselect.querySelectorAll('input[name="bin"]')];
    const firstFour = preselect.querySelector('[data-select-all]');
    function updateSelection() {
      const count = boxes.filter(box => box.checked).length;
      boxes.forEach(box => { box.disabled = !box.checked && count >= 4; });
      firstFour.checked = !!boxes.length && boxes.slice(0, 4).every(box => box.checked);
      firstFour.indeterminate = count > 0 && !firstFour.checked;
    }
    firstFour.addEventListener('change', () => {
      boxes.forEach((box, index) => { box.checked = firstFour.checked && index < 4; });
    });
    preselect.addEventListener('change', updateSelection);
    window.addEventListener('pageshow', updateSelection);
    updateSelection();
  }
  const size = root.querySelector('[data-size-select]');
  if (size) size.addEventListener('change', () => { root.querySelector('[data-default-tare]').value = size.selectedOptions[0].dataset.tare; });
  function initAllocation(root) {
  const deliveryInputs = [...root.querySelectorAll('[data-delivery-size]')];
  const deliveryCount = sid => deliveryInputs.filter(input => !sid || input.dataset.deliverySize===sid)
    .reduce((total,input)=>total+Math.max(0,Math.min(Number(input.max),Math.floor(Number(input.value)||0))),0);
  function updateCounts() {
    ['collect', 'deliver'].forEach(name => {
      const count = name==='deliver' && deliveryInputs.length ? deliveryCount() : root.querySelectorAll('input[name="' + name + '"]:checked').length;
      const target = root.querySelector('[data-selected-count="' + name + '"]');
      if (target) target.textContent = count + ' selected';
    });
    updateLoading();
  }
  function updateLoading() {
    let shortfall = 0;
    root.querySelectorAll('[data-plan-size]').forEach(row => {
      const sid = row.dataset.planSize;
      const count = direction => root.querySelectorAll('input[name="'+direction+'"][data-size-id="'+sid+'"]:checked').length;
      const collect = count('collect'), selected = deliveryInputs.length ? deliveryCount(sid) : count('deliver');
      const needed = Math.max(0, Number(row.dataset.target) - Number(row.dataset.projected) + collect);
      row.dataset.needed = needed;
      row.querySelector('[data-plan-collect]').textContent = collect;
      row.querySelector('[data-plan-needed]').textContent = needed;
      row.querySelector('[data-plan-selected]').textContent = selected;
      row.querySelector('[data-plan-short]').textContent = Math.max(0,needed-selected);
      row.querySelector('[data-plan-short]').classList.toggle('bf-plan-short',needed>selected);
      shortfall += Math.max(0,needed-selected);
    });
    const note = root.querySelector('[data-load-note]');
    if (note) note.textContent = shortfall ? shortfall+' empties short of the suggested load. Use available stock or review the job before saving.' : 'The selected empties cover the suggested load.';
  }
  root.querySelectorAll('[data-group]').forEach(group => {
    const boxes = [...group.querySelectorAll('input[type="checkbox"]')];
    const quantity = group.querySelector('[data-quantity]');
    quantity.value = boxes.filter(b => b.checked).length;
    quantity.addEventListener('input', () => {
      const count = Math.max(0, Math.min(boxes.length, Number(quantity.value) || 0));
      boxes.forEach((box, i) => { box.checked = i < count; });
      updateCounts();
    });
    boxes.forEach(box => box.addEventListener('change', () => { quantity.value = boxes.filter(b => b.checked).length; updateCounts(); }));
  });
  deliveryInputs.forEach(input=>input.addEventListener('input',updateCounts));
  root.querySelector('[data-use-load]')?.addEventListener('click', () => {
    root.querySelectorAll('[data-plan-size]').forEach(row => {
      const input = deliveryInputs.find(input=>input.dataset.deliverySize===row.dataset.planSize);
      if (input) { input.value=Math.min(Number(input.max),Number(row.dataset.needed)); return; }
      const group = root.querySelector('[data-group][data-direction="deliver"][data-size-id="'+row.dataset.planSize+'"]');
      if (!group) return;
      const boxes = [...group.querySelectorAll('input[name="deliver"]')];
      const quantity = Math.min(boxes.length,Number(row.dataset.needed));
      boxes.forEach((box,i)=>{box.checked=i<quantity;});
      group.querySelector('[data-quantity]').value = quantity;
    });
    updateCounts();
  });
  updateCounts();
  }
  initAllocation(root);
  document.addEventListener('bf-allocation-loaded', event => initAllocation(event.detail));
  root.querySelectorAll('[data-confirm-scan]').forEach(button => {
    const form = button.form;
    const input = form.querySelector('[data-manifest-scan]');
    const confirm = () => {
      let code = input.value.trim();
      try { if (/^https?:\/\//.test(code)) code = new URL(code).pathname.split('/').filter(Boolean).pop(); } catch (_) {}
      const box = [...form.querySelectorAll('input[name="confirmed"]')].find(b => b.dataset.code.toUpperCase() === code.toUpperCase() || b.dataset.token === code);
      const result = form.querySelector('[data-scan-result]');
      if (box) { box.checked = true; result.textContent = box.dataset.code + ' confirmed.'; input.value = ''; }
      else result.textContent = 'This bin is not on this manifest. Check the bin ID.';
      input.focus();
    };
    button.addEventListener('click', confirm);
    input.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); confirm(); } });
  });
  root.querySelectorAll('.bf-weigh-form').forEach(form => {
    const gross = form.querySelector('[data-gross]'), tare = form.querySelector('[data-tare]'), output = form.querySelector('[data-net]');
    const calc = () => {
      const value = Number(gross.value) - Number(tare.value);
      output.textContent = gross.value === '' ? '— kg' : value < 0 ? 'Check gross / tare' : value.toLocaleString('en-AU', {maximumFractionDigits:3}) + ' kg';
    };
    [gross, tare].forEach(input => input.addEventListener('input', calc));
    calc();
  });
  root.querySelectorAll('[data-signature]').forEach(container => {
    const canvas = container.querySelector('canvas'), ctx = canvas.getContext('2d'), hidden = container.querySelector('input');
    let strokes = [], active = null;
    const point = e => { const r = canvas.getBoundingClientRect(); return [Math.max(0,Math.min(600,(e.clientX-r.left)*600/r.width)), Math.max(0,Math.min(200,(e.clientY-r.top)*200/r.height))]; };
    function draw() {
      ctx.clearRect(0,0,600,200); ctx.strokeStyle = '#172e4d'; ctx.lineWidth = 2.5; ctx.lineCap = 'round'; ctx.lineJoin = 'round';
      strokes.forEach(stroke => { ctx.beginPath(); stroke.forEach((p,i) => i ? ctx.lineTo(...p) : ctx.moveTo(...p)); ctx.stroke(); });
      hidden.value = JSON.stringify(strokes.filter(s => s.length > 1));
    }
    canvas.addEventListener('pointerdown', e => { e.preventDefault(); if (strokes.length >= 100) return; active = [point(e)]; strokes.push(active); canvas.setPointerCapture(e.pointerId); });
    canvas.addEventListener('pointermove', e => { if (!active) return; e.preventDefault(); if (active.length < 3000 && strokes.reduce((n,s) => n+s.length,0)<6000) active.push(point(e)); draw(); });
    ['pointerup','pointercancel'].forEach(event => canvas.addEventListener(event, () => { active=null; draw(); }));
    container.querySelector('[data-clear-signature]').addEventListener('click', () => { strokes=[]; active=null; draw(); });
    const select = container.closest('form').querySelector('[data-confirmation]');
    const update = () => { container.hidden = select.value !== 'signed'; };
    if (select) { select.addEventListener('change', update); update(); }
  });
  root.querySelectorAll('[data-pod-location]').forEach(field => {
    const form = field.closest('form');
    const manual = field.querySelector('[data-enter-place]');
    const place = field.querySelector('[name="signed_place"]');
    const status = field.querySelector('[data-location-status]');
    const button = form.querySelector('button.primary');
    let requesting = false;
    let hasFix = false;
    function updateMode() {
      field.querySelector('[data-place-field]').hidden = !manual.checked;
      place.required = manual.checked;
      form.elements.location_method.value = manual.checked ? 'manual' : 'device';
      status.textContent = manual.checked ? 'This place will be marked as entered by the signer.' :
        'Your device will request your location when you sign.';
    }
    manual.addEventListener('change', updateMode);
    updateMode();
    form.addEventListener('submit', event => {
      if (manual.checked || hasFix) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      if (requesting) return;
      function unavailable() {
        requesting = false;
        button.disabled = false;
        manual.disabled = false;
        status.textContent = 'Location unavailable. Allow location access and retry, or enter your signing location below.';
      }
      if (!navigator.geolocation) { unavailable(); return; }
      requesting = true;
      manual.disabled = true;
      button.disabled = true;
      status.textContent = 'Getting your current location…';
      navigator.geolocation.getCurrentPosition(position => {
        const coords = position.coords;
        form.elements.sign_lat.value = coords.latitude;
        form.elements.sign_lon.value = coords.longitude;
        form.elements.sign_accuracy.value = coords.accuracy;
        hasFix = true;
        requesting = false;
        manual.disabled = false;
        button.disabled = false;
        form.requestSubmit(button);
        hasFix = false;
      }, unavailable, { enableHighAccuracy: true, maximumAge: 0, timeout: 15000 });
    });
  });
  root.querySelectorAll('form[method="post"]:not([data-scan-form])').forEach(form => form.addEventListener('submit', () => {
    // Disable only the submit button; keep all input values in the request.
    const button = form.querySelector('button[type="submit"],button:not([type])');
    if (button) { setTimeout(() => { button.disabled = true; }, 0); }
  }));
})();
