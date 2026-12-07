'use strict';
(() => {
  const calendar = document.querySelector('[data-mobile-calendar]');
  if (!calendar) return;
  const picker = calendar.querySelector('.bf-cal-mobile-picker');
  const jump = calendar.querySelector('.bf-calendar-jump input[type=date]');
  const grid = calendar.querySelector('.bf-date-grid');
  const days = new Map([...grid.querySelectorAll('td[data-date]')].map(cell => [cell.dataset.date, cell]));
  const links = new Map([...picker.querySelectorAll('[data-mobile-date]')].map(link => [link.dataset.mobileDate, link]));
  const relatedLinks = [...document.querySelectorAll('[data-mobile-date-link]')];
  let selected = null;

  function selectDay(date) {
    if (!days.has(date) || !links.has(date) || date === selected) return;
    days.get(selected)?.classList.remove('is-mobile-selected');
    links.get(selected)?.removeAttribute('aria-current');
    days.get(date).classList.add('is-mobile-selected');
    links.get(date).setAttribute('aria-current', 'date');
    selected = date;
  }

  picker.addEventListener('click', event => {
    const link = event.target.closest('[data-mobile-date]');
    if (!link || link.classList.contains('is-outside') || event.defaultPrevented ||
        event.button !== 0 || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
    const date = link.dataset.mobileDate;
    if (!days.has(date)) return;
    event.preventDefault();
    selectDay(date);
    if (calendar.dataset.chosen) calendar.dataset.chosen = date;
    jump.value = date;
    const url = new URL(location.href);
    url.searchParams.set('date', date);
    history.replaceState(history.state, '', url);
    for (const control of relatedLinks) {
      const target = new URL(control.href);
      target.searchParams.set('date', date);
      control.href = target.href;
      const label = control.querySelector('[data-mobile-date-label]');
      if (label) label.textContent = link.dataset.dateLabel;
    }
  });

  function updateActivityMarkers() {
    for (const [date, cell] of days) {
      links.get(date)?.classList.toggle('has-work',
        Boolean(cell.querySelector('.bf-cal-event, .bf-cal-dropoff, [data-progress-key], [data-closed-state]')));
    }
  }

  selectDay(calendar.dataset.mobileChosen);
  if (selected) calendar.classList.add('has-mobile-picker');
  updateActivityMarkers();
  // Update after live progress and after the editor redraws cards. Observe the grid
  // only, so changing the marker classes never triggers this observer.
  new MutationObserver(updateActivityMarkers).observe(grid, {childList:true, subtree:true});
})();
