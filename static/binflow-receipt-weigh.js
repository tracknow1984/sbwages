'use strict';
const form = document.querySelector('[data-receipt-weigh]');
if (form) {
  const updateNet = () => {
    const gross = form.elements.gross_kg.valueAsNumber;
    const tare = form.elements.tare_kg.valueAsNumber;
    const grams = Math.round(gross * 1000) - Math.round(tare * 1000);
    form.querySelector('[data-receipt-net]').textContent = Number.isFinite(grams) && grams > 0
      ? 'Net stock weight: ' + (grams / 1000).toLocaleString('en-AU', {maximumFractionDigits: 3}) + ' kg'
      : '';
  };
  form.addEventListener('input', updateNet);
  updateNet();
}
