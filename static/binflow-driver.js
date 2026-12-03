'use strict';
(() => {
  const stock = document.querySelector('[data-driver-stock]');
  const form = document.querySelector('[data-scan-form]');
  if (!stock && !form) return;
  let busy = false;
  async function refreshStock() {
    if (busy || document.hidden || !stock?.dataset.stateUrl) return;
    try {
      const response = await fetch(stock.dataset.stateUrl, {headers: {Accept: 'application/json'}, cache: 'no-store'});
      if (response.ok && response.headers.get('content-type')?.includes('application/json')) {
        const data = await response.json();
        if (!busy) stock.innerHTML = data.html;
      }
    } catch (_) { /* Keep the last confirmed manifest while connectivity returns. */ }
  }
  window.setInterval(refreshStock, 20000);
  if (!form) return;
  const feedbackSound = form.hasAttribute('data-lookup') ? null : window.binflowScanFeedback;
  form.addEventListener('keydown', () => feedbackSound?.enable());
  const confirmQR = form.hasAttribute('data-qr-confirm');
  const input = form.querySelector('[data-scan-code]');
  const material = form.querySelector('[data-pickup-material]');
  const feedback = form.querySelector('[data-scan-feedback]');
  const context = form.querySelector('[data-scan-context]');
  const video = form.querySelector('[data-camera]');
  const start = form.querySelector('[data-camera-start]');
  const stop = form.querySelector('[data-camera-stop]');
  const photoButton = form.querySelector('[data-camera-photo]');
  const photoInput = form.querySelector('[data-qr-photo]');
  const canvas = document.createElement('canvas');
  const ctx = canvas.getContext('2d', {willReadFrequently: true});
  let stream = null, timer = null, lastCode = '', lastSeenAt = 0, opening = false, cameraGeneration = 0;
  function say(message, error = false) {
    feedback.textContent = message;
    feedback.classList.toggle('is-error', error);
  }
  function stopCamera() {
    if (!video) return;
    cameraGeneration++;
    window.clearTimeout(timer);
    if (stream) stream.getTracks().forEach(track => track.stop());
    stream = null;
    lastCode = '';
    video.srcObject = null;
    video.hidden = stop.hidden = true;
    start.hidden = false;
  }
  function setAction() {
    const selected = form.querySelector('[name="action"]:checked') || form.querySelector('[name="action"]');
    context.textContent = context.dataset[selected.value] || '';
    lastCode = '';
    say('');
  }
  form.querySelectorAll('[data-scan-action]').forEach(radio => radio.addEventListener('change', setAction));
  if (context) setAction();
  async function scan(code) {
    if (busy || (!confirmQR && !code?.trim())) return;
    if (material && !material.value) {
      say('Select the pickup material.', true);
      material.focus();
      return;
    }
    busy = true;
    form.setAttribute('aria-busy', 'true');
    if (input) input.value = code;
    const data = new FormData(form);
    const buttons = [...form.querySelectorAll('button[type="submit"],input[name="action"]')];
    buttons.forEach(b => { b.disabled = true; });
    say('Saving scan…');
    try {
      let result;
      if (window.binflowDevice && !form.hasAttribute('data-lookup')) {
        result = await window.binflowDevice.capture(data);
        if (result.local) {
          if (!result.duplicate) feedbackSound?.saved(true);
          say(result.message);
          if (input) input.value = '';
          return;
        }
        if (result.replayed) {
          say(result.message);
          if (!window.binflowDevice.pending) location.reload();
          return;
        }
      } else {
        const response = await fetch(form.getAttribute('action'), {method: 'POST', body: data, headers: {Accept: 'application/json'}});
        if (!response.headers.get('content-type')?.includes('application/json')) {
          stopCamera();
          throw new Error('Your session may have expired. Refresh and sign in, then scan this bin again.');
        }
        result = await response.json();
        if (response.status===401 && result.login_url) {stopCamera(); location.assign(result.login_url); return;}
        if (!response.ok || !result.ok) throw new Error(result.message || 'Scan could not be saved. Try again.');
      }
      if (form.dataset.lookup && result.redirect) { stopCamera(); location.assign(result.redirect); return; }
      if (result.html && stock) stock.innerHTML = result.html;
      const sound = result.duplicate ? null : feedbackSound?.saved();
      const stepChanged = form.dataset.guided && (form.dataset.guided.includes(':') ? result.step_key : result.stage) !== form.dataset.guided;
      if (confirmQR || stepChanged) {
        stopCamera();
        await sound;
        location.assign(result.redirect);
        return;
      }
      say(result.message);
      input.value = '';
    } catch (error) {
      say(error instanceof TypeError ? 'Connection lost. Scan again to confirm.' : error.message, true);
    } finally {
      busy = false;
      form.removeAttribute('aria-busy');
      buttons.forEach(b => { b.disabled = false; });
      if (!stream && input && input.closest('details')?.open !== false) input.focus();
    }
  }
  stock?.addEventListener('click', event => {
    const button=event.target.closest('[data-demo-code]');
    if (button) {
      feedbackSound?.enable();
      scan(button.dataset.demoCode);
    }
  });
  form.addEventListener('submit', event => {
    event.preventDefault();
    feedbackSound?.enable();
    scan(input?.value);
  });
  function readQR(source, width, height, maxSide) {
    const scale = Math.min(1, maxSide / Math.max(width, height));
    canvas.width = Math.max(1, Math.round(width * scale));
    canvas.height = Math.max(1, Math.round(height * scale));
    ctx.drawImage(source, 0, 0, canvas.width, canvas.height);
    const pixels = ctx.getImageData(0, 0, canvas.width, canvas.height);
    return window.jsQR(pixels.data, pixels.width, pixels.height, {inversionAttempts: 'dontInvert'});
  }
  async function openPhoto(file) {
    if (window.createImageBitmap) {
      try { return await createImageBitmap(file); } catch (_) { /* Try the browser's image decoder. */ }
    }
    // The scanner also runs offline. Decode the label on this device.
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onerror = reject;
      reader.onload = () => {
        const image = new Image();
        image.onload = () => resolve(image);
        image.onerror = reject;
        image.src = reader.result;
      };
      reader.readAsDataURL(file);
    });
  }
  function takePhoto() {
    if (busy || (material && !material.reportValidity())) return;
    if (!window.jsQR || !ctx) {
      say('The QR reader could not load. Enter the bin ID, or reopen this page when connected.', true);
      return;
    }
    feedbackSound?.enable();
    stopCamera();
    photoInput.click();
  }
  photoButton?.addEventListener('click', takePhoto);
  photoInput?.addEventListener('change', async () => {
    const file = photoInput.files[0];
    photoInput.value = '';
    if (!file || busy) return;
    photoButton.disabled = start.disabled = true;
    let image;
    try {
      say('Reading bin QR…');
      image = await openPhoto(file);
      const code = readQR(image, image.width, image.height, 1800);
      if (code) await scan(code.data);
      else say('No QR found. Take another photo with one whole bin QR label in focus.', true);
    } catch (_) {
      say('Could not read that photo. Take a new QR photo or enter the bin ID.', true);
    } finally {
      image?.close?.();
      photoButton.disabled = start.disabled = false;
    }
  });
  function frame() {
    if (!stream) return;
    if (!busy && video.readyState >= 2 && video.videoWidth) {
      const code = readQR(video, video.videoWidth, video.videoHeight, 900);
      if (code) {
        lastSeenAt = Date.now();
        if (code.data !== lastCode) {
          lastCode = code.data;
          scan(code.data);
        }
      } else if (Date.now() - lastSeenAt > 1200) lastCode = '';
    }
    timer = window.setTimeout(frame, 250);
  }
  start?.addEventListener('click', async () => {
    if (opening || stream || busy) return;
    if (material && !material.reportValidity()) return;
    if (!navigator.mediaDevices?.getUserMedia && photoInput) {
      takePhoto();
      return;
    }
    if (!navigator.mediaDevices?.getUserMedia || !window.jsQR || !ctx) {
      say('Camera scanning is unavailable here. Enter the bin ID below.', true);
      return;
    }
    feedbackSound?.enable();
    opening = true;
    const generation = cameraGeneration;
    say('Opening live camera… Allow camera access if prompted.');
    try {
      const camera = await navigator.mediaDevices.getUserMedia({video: {facingMode: {ideal: 'environment'}, width: {ideal: 1280}}, audio: false});
      if (generation !== cameraGeneration || document.hidden) {
        camera.getTracks().forEach(track => track.stop());
        if (generation === cameraGeneration) say('Tap the camera button again when you return to the run.');
        return;
      }
      stream = camera;
      video.hidden = stop.hidden = false;
      start.hidden = true;
      video.muted = true;
      video.playsInline = true;
      video.srcObject = stream;
      await video.play();
      if (generation !== cameraGeneration) return;
      say('Point the camera at one bin QR label at a time.');
      frame();
    } catch (error) {
      if (generation !== cameraGeneration) return;
      stopCamera();
      const manualEntry = input?.closest('details');
      if (manualEntry) manualEntry.open = true;
      const denied = error.name === 'NotAllowedError' || error.name === 'SecurityError';
      const message = denied ? 'To scan continuously, allow camera access in this site’s browser settings.' : 'Could not open the live camera.';
      say(message + (photoInput ? ' Use the single-photo button or enter the printed bin ID below.' : ' Enter the printed bin ID below.'), true);
    } finally { opening = false; }
  });
  stop?.addEventListener('click', stopCamera);
  window.addEventListener('pagehide', stopCamera);
  document.addEventListener('visibilitychange', () => { if (document.hidden) { if (stream) stopCamera(); } else refreshStock(); });
})();
