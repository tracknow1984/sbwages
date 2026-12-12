'use strict';

(() => {
  const toast = document.getElementById('ob-toast');
  let toastTimer;
  const tell = message => {
    if (!toast) return;
    toast.textContent = message;
    toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { toast.hidden = true; }, 5000);
  };

  const accountChoice = document.getElementById('ob-existing-user');
  const newPerson = document.getElementById('ob-new-person');
  if (accountChoice && newPerson) {
    const fields = Array.from(newPerson.querySelectorAll('input, select'));
    fields.forEach(field => { field.dataset.obRequired = field.required ? 'yes' : 'no'; });
    const updateAccountFields = () => {
      const existing = Boolean(accountChoice.value);
      newPerson.hidden = existing;
      fields.forEach(field => {
        field.disabled = existing;
        field.required = !existing && field.dataset.obRequired === 'yes';
      });
    };
    accountChoice.addEventListener('change', updateAccountFields);
    updateAccountFields();
  }

  document.querySelectorAll('[data-ob-copy]').forEach(button => {
    button.addEventListener('click', async () => {
      const input = document.getElementById(button.dataset.obCopy);
      if (!input) return;
      try {
        await navigator.clipboard.writeText(input.value);
        tell('Access link copied. Share it directly with this employee.');
      } catch (_) {
        input.focus();
        input.select();
        tell('The link is selected. Use your device’s Copy command.');
      }
    });
  });

  document.querySelectorAll('[data-ob-print]').forEach(button => {
    button.addEventListener('click', () => window.print());
  });

  document.querySelectorAll('[data-ob-reason-required]').forEach(button => {
    button.addEventListener('click', event => {
      const reason = button.form.querySelector('[name="reason"]');
      if (reason && !reason.value.trim()) {
        event.preventDefault();
        reason.setCustomValidity('Explain the changes the employee needs to make.');
        reason.reportValidity();
        reason.focus();
      }
    });
  });
  document.querySelectorAll('textarea[name="reason"]').forEach(field => {
    field.addEventListener('input', () => field.setCustomValidity(''));
  });

  // Keep normal server-rendered form posts and CSRF handling intact. There is
  // deliberately no client-side storage of employee, payroll or document data.
  document.querySelectorAll('form').forEach(form => {
    form.addEventListener('submit', event => {
      if (!form.checkValidity()) return;
      const button = event.submitter;
      if (button) {
        button.setAttribute('aria-busy', 'true');
        // Do not disable the submitter: its action name/value is part of the POST.
        button.classList.add('is-submitting');
      }
    });
  });
})();
