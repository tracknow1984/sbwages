'use strict';
(() => {
  let audio, resuming;
  function enable() {
    // Start audio during a camera tap or scanner keystroke, before the network reply.
    try {
      const Audio = window.AudioContext || window.webkitAudioContext;
      if (!Audio) return;
      audio ||= new Audio();
      if (audio.state !== 'running' && !resuming) {
        resuming = audio.resume().catch(() => {}).finally(() => { resuming = null; });
      }
    } catch (_) { /* Visual confirmation still works without audio. */ }
  }

  async function saved(onDevice = false) {
    try { navigator.vibrate?.(80); } catch (_) { /* Optional device feedback. */ }
    if (resuming && audio?.state !== 'running') {
      await Promise.race([resuming, new Promise(resolve => window.setTimeout(resolve, 200))]);
    }
    if (audio?.state !== 'running') return;
    try {
      const tone = audio.createOscillator();
      const gain = audio.createGain();
      const start = audio.currentTime;
      tone.frequency.value = onDevice ? 550 : 880;
      gain.gain.setValueAtTime(0.001, start);
      gain.gain.exponentialRampToValueAtTime(0.22, start + 0.008);
      gain.gain.exponentialRampToValueAtTime(0.001, start + 0.14);
      tone.connect(gain);
      gain.connect(audio.destination);
      const finished = new Promise(resolve => {
        // A phone may suspend audio mid-tone. Never hold up the next screen.
        const timeout = window.setTimeout(resolve, 300);
        tone.onended = () => {
          window.clearTimeout(timeout);
          tone.disconnect();
          gain.disconnect();
          resolve();
        };
      });
      tone.start(start);
      tone.stop(start + 0.15);
      return finished;
    } catch (_) { /* The server has already saved the movement. */ }
  }

  window.binflowScanFeedback = {enable, saved};
})();
