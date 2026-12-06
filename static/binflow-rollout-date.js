'use strict';
(() => {
  function init(scope) {
    const date = scope.querySelector('[data-rollout-date]');
    if (!date || date.dataset.bound) return;
    date.dataset.bound = 'true';
    const booking = date.form;
    const content = date.closest('[data-allocation-content]');
    const lookup = date.closest('form');
    const lookupDate = lookup.querySelector('[data-rollout-lookup-date]');
    const summary = content.querySelector('[data-proposed-date]');
    const save = booking.querySelector('[data-rollout-save]');
    const status = booking.querySelector('[data-rollout-status]');
    const retry = booking.querySelector('[data-rollout-retry]');
    const stateDate = content.querySelector('[data-allocation-state-form] input[name="date"]');
    lookupDate.disabled = false;
    let allowed = !save.disabled;
    let pending;

    function preview() {
      let selected = 0, remaining = 0;
      for (const row of booking.querySelectorAll('[data-rollout-size]')) {
        const count = Number(row.querySelector('select')?.value || 0);
        const left = Number(row.dataset.needed) - count;
        selected += count;
        remaining += left;
        row.querySelector('[data-size-left]').textContent = left;
      }
      const result = booking.querySelector('[data-balance-preview]');
      if (result) result.textContent = selected
        ? 'Deliver ' + selected + ' this run · ' + remaining + ' remaining to book'
        : 'Choose at least one bin · ' + remaining + ' remaining to book';
      save.disabled = !allowed || Boolean(pending) || !selected || date.value !== booking.dataset.previewDate;
    }
    booking.addEventListener('change', event => {
      if (event.target.matches('[data-rollout-size] select')) preview();
    });

    async function refresh() {
      const day = date.value;
      summary.textContent = day ? day.split('-').reverse().join('.') : '—';
      lookupDate.value = day;
      if (stateDate) stateDate.value = day;
      const heading = content.closest('[data-allocation-dialog]')?.querySelector('h2');
      if (heading) heading.textContent = 'Add allocation · ' + (booking.elements.state?.value || 'Choose state') + ' · ' + day;

      if (pending?.day === day) return;
      retry.hidden = true;
      pending?.controller.abort();
      pending = null;
      if (day === booking.dataset.previewDate) {
        preview();
        status.textContent = '';
        return;
      }
      save.disabled = true;
      status.textContent = '';
      if (!date.validity.valid) return;
      const controller = new AbortController();
      pending = {day, controller};
      status.textContent = 'Updating site requirements…';
      try {
        const url = new URL(lookup.action);
        const params = new URLSearchParams(new FormData(lookup));
        // The booking below belongs to the last loaded site and depot.
        params.set('date', day);
        params.set('site', booking.elements.site_id.value);
        params.set('warehouse', booking.elements.warehouse_id.value);
        url.search = params;
        const response = await fetch(url, {signal:controller.signal, cache:'no-store'});
        if (!response.ok) throw Error();
        const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
        const next = doc.querySelector('#bf-rollout-booking');
        if (!next || next.dataset.previewDate !== day) throw Error();
        if (controller.signal.aborted || !date.isConnected || date.value !== day) return;
        const quantities = next.querySelector('[data-rollout-quantities]');
        for (const input of booking.querySelectorAll('[data-rollout-size] select')) {
          const replacement = quantities.querySelector('[name="' + input.name + '"]');
          if (replacement && input.selectedIndex > 0) {
            replacement.value = String(Math.min(Number(input.value), Number(replacement.options[0].value)));
          }
        }
        const truck = booking.elements.truck_id;
        const choices = next.elements.truck_id;
        const previous = truck.value;
        if (previous && !Array.from(choices.options).some(option => option.value === previous)) {
          choices.add(new Option(truck.selectedOptions[0].text.replace(/ · unavailable on this date$/, '') + ' · unavailable on this date',previous));
          choices.setCustomValidity('Choose a truck available on this date or select Assign later.');
        }
        choices.value = previous;
        choices.addEventListener('change', () => choices.setCustomValidity(''));
        for (const selector of ['[data-rollout-planning]', '[data-rollout-quantities]', '[data-rollout-truck]']) {
          content.querySelector(selector).replaceWith(doc.querySelector(selector));
        }
        if (!content.closest('[data-allocation-dialog]')) {
          const address = new URL(location.href);
          address.searchParams.set('date', day);
          for (const field of lookup.querySelectorAll('input[name^="register_"]')) {
            address.searchParams.set(field.name, field.value);
          }
          history.replaceState(history.state, '', address);
        }
        booking.dataset.previewDate = day;
        allowed = !next.querySelector('[data-rollout-save]').disabled;
        status.textContent = '';
      } catch (error) {
        if (controller.signal.aborted || !date.isConnected) return;
        status.textContent = 'Could not refresh the site requirements for this date.';
        retry.hidden = false;
      } finally {
        if (pending?.controller === controller) {
          pending = null;
          preview();
        }
      }
    }
    retry.addEventListener('click', refresh);
    date.addEventListener('input', refresh);
    date.addEventListener('change', refresh);
    booking.addEventListener('submit', event => {
      if (date.value !== booking.dataset.previewDate) {
        event.preventDefault();
        event.stopPropagation();
        refresh();
      }
    });
    if (!content.closest('[data-allocation-dialog]')) window.addEventListener('pageshow', refresh);
    refresh();
  }
  init(document);
  document.addEventListener('bf-allocation-loaded', event => init(event.detail));
})();
