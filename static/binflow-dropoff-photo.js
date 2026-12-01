'use strict';
(() => {
  const form = document.querySelector('[data-dropoff-upload]');
  if (!form) return;
  const button = form.querySelector('button'), note = form.querySelector('[role=status]');
  let working = 0;
  for (const input of form.querySelectorAll('[type=file]')) input.addEventListener('change', async () => {
    const file = input.files[0];
    if (!file || !window.createImageBitmap || !window.DataTransfer) return;
    working++; button.disabled = true; note.textContent = 'Preparing photo…';
    let bitmap;
    try {
      bitmap = await createImageBitmap(file);
      const scale = Math.min(1,1600/Math.max(bitmap.width,bitmap.height));
      const canvas = document.createElement('canvas');
      canvas.width = Math.max(1,Math.round(bitmap.width*scale));
      canvas.height = Math.max(1,Math.round(bitmap.height*scale));
      canvas.getContext('2d').drawImage(bitmap,0,0,canvas.width,canvas.height);
      const jpeg = await new Promise(resolve => canvas.toBlob(resolve,'image/jpeg',0.88));
      if (jpeg && input.files[0]===file) {
        const transfer = new DataTransfer();
        transfer.items.add(new File([jpeg],'drop-off.jpg',{type:'image/jpeg'}));
        input.files = transfer.files;
      }
    } catch (_) { /* The server also validates and resizes supported original images. */ }
    finally { bitmap?.close(); working--; button.disabled = working>0; if (!working) note.textContent = ''; }
  });
  form.addEventListener('submit', event => {
    if (!navigator.onLine || working) {
      event.preventDefault();
      note.textContent = working ? 'Preparing photo…' : 'Offline. Keep the photo and save it when connected.';
    }
  });
})();
