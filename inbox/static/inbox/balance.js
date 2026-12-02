(() => {
  const id = (name) => document.getElementById(name);
  const app = id('balance-app');
  const token = document.querySelector('#csrf input').value;
  const working = new Set(['detecting', 'identifying', 'queued', 'requesting', 'waiting', 'activating']);
  const stages = {phone: 0, carrier: 1, testing: 2, result: 3, settings: 4};
  let data, poll, clock, pending;
  let screen = 'loading', settingsMode = 'enable';
  let editingRequest = false;
  let posting = false;

  const value = (name) => id(name).value.trim();
  const say = (name, message) => {
    const element = id(name);
    if (element.textContent !== message) element.textContent = message;
  };
  const twoDigits = (number) => String(number).padStart(2, '0');
  function date(timestamp) {
    if (!timestamp) return 'Not yet';
    const local = new Date(timestamp);
    const day = [twoDigits(local.getDate()), twoDigits(local.getMonth() + 1), String(local.getFullYear()).padStart(4, '0')];
    const time = [local.getHours(), local.getMinutes(), local.getSeconds()].map(twoDigits);
    return day.join('.') + ' ' + time.join(':');
  }
  const money = (amount, currency) => amount == null ? 'Not available' : [amount, currency].filter(Boolean).join(' ');
  const frequency = (hours) => hours === 1 ? 'Every hour' : 'Every ' + hours + ' hours';

  function show(name) {
    screen = name;
    app.querySelectorAll('[data-screen]').forEach((element) => {
      element.hidden = element.dataset.screen !== name;
    });
    const wizard = data.wizard;
    const stage = name === 'testing' ?
      ({detecting: 0, identifying: 1, activating: 4}[wizard.state] ?? (wizard.can_test ? 2 : 0)) :
      stages[name];
    id('balance-steps').hidden = stage === undefined || (name === 'settings' && settingsMode === 'settings');
    [...id('balance-steps').children].forEach((step, index) => {
      if (index === stage) step.setAttribute('aria-current', 'step');
      else step.removeAttribute('aria-current');
      step.classList.toggle('complete', index < stage);
    });
  }

  function showError(message) {
    say('balance-error', message);
    id('balance-error').hidden = !message;
  }

  function schedule() {
    clearTimeout(poll);
    const active = !data || working.has(data.wizard.state) || data.summary.checking;
    poll = setTimeout(() => request(), active ? 2000 : 15000);
  }

  async function request(action, payload = {}) {
    if (posting) return;
    clearTimeout(poll);
    pending?.abort();
    const controller = new AbortController();
    pending = controller;
    posting = Boolean(action);
    if (posting) {
      showError('');
      app.classList.add('submitting');
    }
    const options = action ? {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-CSRFToken': token},
      body: JSON.stringify({action, ...payload}),
    } : {};
    try {
      const response = await fetch(action ? app.dataset.actionUrl : app.dataset.statusUrl, {
        ...options, cache: 'no-store', credentials: 'same-origin', signal: controller.signal,
      });
      if (response.redirected || response.status === 403 && !action) {
        location.assign(response.redirected ? response.url : '/login/');
        return;
      }
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || 'Could not load balance settings.');
      render(result, action);
      if (!action && id('balance-error').dataset.pollError) showError('');
      delete id('balance-error').dataset.pollError;
    } catch (error) {
      if (error.name !== 'AbortError') {
        if (!action) id('balance-error').dataset.pollError = 'true';
        showError(error instanceof SyntaxError ? 'Could not load balance settings.' : error.message);
      }
    } finally {
      if (pending === controller) {
        pending = null;
        posting = false;
        app.classList.remove('submitting');
        schedule();
      }
    }
  }

  function renderOverview(summary) {
    const settings = summary.settings;
    say('inactive-detail', summary.detail || 'Test a balance request to start monitoring your SIM.');
    say('summary-amount', money(summary.amount, summary.currency));
    id('summary-low').hidden = !summary.low;
    say('summary-detail', [
      summary.checking ? 'Balance check in progress.' : '',
      summary.stale ? 'Showing the last confirmed balance.' : '',
      summary.detail,
    ].filter(Boolean).join(' '));
    app.querySelector('[data-action="check"]').disabled = summary.checking;
    say('summary-checked', date(summary.checked_at));
    say('summary-next', summary.checking ? 'In progress' : date(summary.next_check_at));
    say('summary-interval', summary.interval_hours ? frequency(summary.interval_hours) : '');
    say('summary-profile', summary.profile);
    say('summary-method', summary.method);
    say('summary-threshold', settings.threshold == null ? 'No threshold set' :
      'Alert at or below ' + money(settings.threshold, summary.currency));
    say('summary-email', settings.email || 'Not configured');
    say('summary-phone', settings.phone || 'Not configured');
    const alertLabels = {
      pending: 'Pending', sending: 'Sending', sent: 'Accepted by the delivery service', failed: 'Failed', unknown: 'Delivery status unknown',
    };
    for (const channel of ['email', 'sms']) {
      const state = summary.alerts[channel];
      say('summary-' + channel + '-state', alertLabels[state] || state || '');
    }
  }

  function transport() {
    const method = value('transport');
    return method === 'ussd' && id('code-reply').checked ? 'code' : method;
  }

  function updateTransport() {
    const method = transport();
    const sms = method === 'sms';
    id('code-field').hidden = id('code-reply-field').hidden = sms;
    id('destination-field').hidden = id('text-field').hidden = !sms;
    id('sender-field').hidden = method === 'ussd';
    id('code').required = !sms;
    id('destination').required = sms;
  }

  function fillRequest(wizard) {
    say('carrier-number', wizard.subscriber_number);
    say('carrier-name', wizard.carrier || 'Unknown carrier');
    say('carrier-network', wizard.network ? 'MCC/MNC ' + wizard.network : 'MCC/MNC unavailable');
    const ussd = wizard.routes.find((route) => route.transport !== 'sms');
    const sms = wizard.routes.find((route) => route.transport === 'sms');
    const guidance = ussd
      ? 'The catalog lists USSD code ' + ussd.code + (ussd.transport === 'code' ? ' with an SMS reply.' : '.')
      : 'The catalog has no USSD code for this carrier.';
    const plan = sms ? ' The catalog provides an SMS request.' :
      ussd ? ' Check that it applies to your plan.' : ' Enter the request your carrier uses for your plan.';
    say('suggested-request', guidance + plan);

    const selected = wizard.request.transport ? wizard.request : ussd || sms || {transport: 'ussd'};
    id('transport').value = selected.transport === 'sms' ? 'sms' : 'ussd';
    const selectedUssd = selected.transport === 'sms' ? ussd : selected;
    const selectedSms = selected.transport === 'sms' ? selected : sms;
    id('code').value = selectedUssd?.code || '';
    id('code-reply').checked = selectedUssd?.transport === 'code';
    id('destination').value = selectedSms?.destination || '';
    id('text').value = selectedSms?.text || '';
    id('sender').value = selected.sender || '';
    id('currency').value = selected.currency || '';
    updateTransport();
  }

  function editRequest() {
    editingRequest = true;
    showError('');
    fillRequest(data.wizard);
    show('carrier');
    id('transport').focus();
  }

  function renderTest(wizard) {
    const {state, detail, deadline} = wizard;
    const failed = state === 'failed';
    const canRetry = failed && wizard.can_test && Boolean(wizard.request.transport);
    say('test-heading', {
      detecting: 'Reading the SIM phone number',
      identifying: 'Identifying the home carrier',
      activating: 'Enabling monitoring',
      failed: 'Balance setup paused',
    }[state] || 'Testing balance request');
    say('test-detail', detail);
    id('retry-setup').hidden = !failed || canRetry;
    id('retry-test').hidden = !canRetry;
    id('edit-test').hidden = !canRetry;
    say('test-cancel', failed ? 'Close' : 'Cancel setup');

    const progress = id('progress');
    const duration = wizard.timeout_seconds || 1;
    progress.hidden = state === 'identifying' || state === 'activating';
    progress.max = duration;
    if (failed) progress.value = duration;
    else progress.removeAttribute('value');
    clearInterval(clock);
    id('countdown').hidden = !deadline;
    if (deadline) {
      const update = () => {
        const seconds = Math.max(0, Math.ceil((new Date(deadline) - Date.now()) / 1000));
        progress.value = duration - Math.min(duration, seconds);
        say('countdown', 'Time remaining ' + Math.floor(seconds / 60) + ':' + twoDigits(seconds % 60));
      };
      update();
      clock = setInterval(update, 1000);
    }
  }

  function renderReply(wizard, initialize) {
    const hasAmount = wizard.amount != null;
    say('result-detail', hasAmount ? 'Confirm that the reply came from your carrier and that the balance is correct.' :
      'A reply arrived, but the balance could not be recognized. Adjust the currency or enter the text before the amount.');
    id('result-balance').hidden = id('confirm-balance').hidden = !hasAmount;
    say('result-amount', money(wizard.amount, wizard.currency));
    say('result-reply', wizard.reply);
    say('result-original', wizard.original_reply);
    id('original-reply').hidden = !wizard.original_reply;
    id('result-candidate').hidden = !wizard.candidate;
    say('result-sender', wizard.reply_sender ? 'SMS sender · ' + wizard.reply_sender : '');
    id('result-sender').hidden = !wizard.reply_sender;
    if (initialize) {
      id('original-reply').open = false;
      id('recognize').open = !hasAmount;
      id('recognize-currency').value = wizard.currency;
      id('recognize-marker').value = wizard.request.marker || '';
    }
  }

  function render(result, action) {
    const previous = data?.wizard.state;
    data = result;
    const {summary, wizard} = result;
    renderOverview(summary);
    if (action || previous !== wizard.state) editingRequest = false;
    if (editingRequest) return;
    if (working.has(wizard.state) || wizard.state === 'failed') {
      renderTest(wizard);
      show('testing');
      return;
    }
    clearInterval(clock);
    if (wizard.state === 'phone') {
      if (previous !== 'phone') id('subscriber-number').value = '';
      say('subscriber-detail', wizard.detail || 'The modem could not read the phone number. Enter the number for the SIM in your LTE device.');
      show('phone');
      if (previous !== 'phone') id('subscriber-number').focus();
    } else if (wizard.state === 'carrier') {
      if (previous !== 'carrier') fillRequest(wizard);
      show('carrier');
    } else if (wizard.state === 'manual_result' || wizard.state === 'verified') {
      renderReply(wizard, previous !== wizard.state || Boolean(action));
      show('result');
    } else if (wizard.state === 'confirmed') {
      if (previous !== 'confirmed' || screen !== 'settings') openSettings('enable');
    } else if (action || screen !== 'settings') {
      show(summary.enabled ? 'overview' : 'inactive');
    }
  }

  function updateSettingsFields() {
    const custom = value('interval') === 'custom';
    id('custom-interval-field').hidden = !custom;
    id('custom-interval').required = custom;
    let alerts = false;
    for (const [channel, field] of [['email', 'email'], ['sms', 'phone']]) {
      const enabled = id(channel + '-enabled').checked;
      id(field + '-field').hidden = !enabled;
      id(field).required = enabled;
      alerts ||= enabled;
    }
    id('threshold').required = alerts;
  }

  function openSettings(mode) {
    settingsMode = mode;
    const enabling = mode === 'enable';
    const settings = data.summary.settings;
    const profile = enabling ? data.wizard : data.summary;
    say('threshold-label', 'Alert threshold (' + profile.currency + ')');
    id('threshold').value = settings.threshold ?? '';
    id('threshold').placeholder = 'Optional';
    const defaults = enabling ? profile.default_interval_hours : (profile.method === 'USSD' ? 6 : 24);
    id('interval').options[0].textContent = frequency(defaults) + ' (method default)';
    const interval = String(settings.interval_hours ?? '');
    id('interval').value = ['', '1', '6', '24', '168'].includes(interval) ? interval : 'custom';
    id('custom-interval').value = interval;
    for (const [channel, field, dependency] of [['email', 'email', 'smtp'], ['sms', 'phone', 'sms']]) {
      const checkbox = id(channel + '-enabled');
      const available = data.dependencies[dependency];
      checkbox.checked = Boolean(settings[field]);
      checkbox.disabled = !available && !checkbox.checked;
      id(field).value = settings[field] || '';
      id(channel + '-guidance').hidden = available;
    }
    say('save-settings', enabling ? 'Enable monitoring' : 'Save settings');
    showError('');
    updateSettingsFields();
    show('settings');
  }

  function stepThreshold(step) {
    const input = id('threshold');
    const parts = /^(\d{1,12})(\.\d{1,4})?$/.exec(input.value || '0');
    if (!parts || input.validity.badInput) return;
    const next = Number(parts[1]) + step;
    const maxUnits = Number(input.max.split('.')[0]);
    if (!input.value && step < 0) input.value = input.min;
    else if (next >= Number(input.min) && next <= maxUnits) input.value = next + (parts[2] || '');
  }

  for (const button of app.querySelectorAll('[data-threshold-step]')) {
    button.addEventListener('click', () => stepThreshold(Number(button.dataset.thresholdStep)));
  }
  id('threshold').addEventListener('keydown', (event) => {
    if (event.key !== 'ArrowUp' && event.key !== 'ArrowDown') return;
    event.preventDefault();
    stepThreshold(event.key === 'ArrowUp' ? 1 : -1);
  });

  for (const button of app.querySelectorAll('[data-action]')) {
    button.addEventListener('click', () => request(button.dataset.action));
  }
  id('edit-test').addEventListener('click', editRequest);
  id('edit-result').addEventListener('click', editRequest);
  id('retry-test').addEventListener('click', () => {
    const {transport, code, destination, text, sender, currency, marker} = data.wizard.request;
    request('test', {transport, code, destination, text, sender, currency, marker});
  });
  for (const name of ['transport', 'code-reply']) {
    id(name).addEventListener('change', () => {
      id('sender').value = '';
      updateTransport();
    });
  }
  for (const name of ['interval', 'email-enabled', 'sms-enabled']) id(name).addEventListener('change', updateSettingsFields);
  id('edit-settings').addEventListener('click', () => openSettings('settings'));
  id('cancel-settings').addEventListener('click', () => {
    showError('');
    if (settingsMode === 'enable') request('review');
    else show('overview');
  });
  id('disable').addEventListener('click', () => {
    if (confirm('Disable SIM balance monitoring?')) request('disable');
  });
  id('subscriber-form').addEventListener('submit', (event) => {
    event.preventDefault();
    request('phone', {subscriber_number: value('subscriber-number')});
  });
  id('request-form').addEventListener('submit', (event) => {
    event.preventDefault();
    const method = transport();
    const fields = method === 'sms' ? {destination: value('destination'), text: value('text')} : {code: value('code')};
    if (method !== 'ussd') fields.sender = value('sender');
    const previous = data.wizard.request;
    const sameRequest = previous.transport === method && Object.entries(fields).every(([key, field]) => previous[key] === field);
    const marker = sameRequest ? previous.marker : '';
    request('test', {...fields, transport: method, currency: value('currency').toUpperCase(), marker});
  });
  id('recognize-form').addEventListener('submit', (event) => {
    event.preventDefault();
    request('recognize', {currency: value('recognize-currency').toUpperCase(), marker: value('recognize-marker')});
  });
  id('settings-form').addEventListener('submit', (event) => {
    event.preventDefault();
    const interval = value('interval');
    request(settingsMode, {
      interval_hours: interval === 'custom' ? value('custom-interval') : interval,
      threshold: value('threshold'),
      email: id('email-enabled').checked ? value('email') : '',
      phone: id('sms-enabled').checked ? value('phone') : '',
    });
  });

  request();
})();
