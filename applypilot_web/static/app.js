/* ApplyPilot console — no build step, no dependencies. */
(() => {
  const CSRF = document.querySelector('meta[name="csrf"]').content;
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];

  async function post(url, body) {
    const r = await fetch(url, {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-CSRF-Token': CSRF},
      body: JSON.stringify(body || {}),
    });
    let data = {};
    try { data = await r.json(); } catch (_) { /* empty body */ }
    if (!r.ok && !data.error) data.error = data.detail || `HTTP ${r.status}`;
    if (r.status === 403 && /CSRF/.test(data.error || '')) {
      // the console was restarted since this page loaded (new token per process): nothing was saved
      data.error = 'The console was restarted since this page loaded, so nothing was saved. Reload the page (⌘R) and try again.';
      document.body.classList.add('stale');
    }
    return data;
  }

  // patch #50: page errors and failed saves go to logs/web/console.log on the server, and on screen
  function clientLog(where, msg) {
    fetch('/api/client-log', {method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-CSRF-Token': CSRF},
      body: JSON.stringify({where, msg: String(msg)})}).catch(() => {});
  }
  window.addEventListener('error', (e) => {
    clientLog('js-error', `${e.message} at ${e.filename}:${e.lineno}:${e.colno}`);
    toast(`Page error: ${e.message}`, true);
  });
  window.addEventListener('unhandledrejection', (e) => {
    const why = (e.reason && (e.reason.stack || e.reason.message)) || e.reason;
    clientLog('js-rejection', why);
    toast(`Page error: ${(e.reason && e.reason.message) || e.reason}`, true);
  });

  let toastTimer;
  function toast(msg, bad = false) {
    const t = $('#toast');
    t.textContent = msg;
    t.className = 'show' + (bad ? ' bad' : '');
    clearTimeout(toastTimer);
    if (bad && document.body.classList.contains('stale')) return;  // stays until the page is reloaded
    toastTimer = setTimeout(() => { t.className = ''; }, bad ? 6000 : 2500);
  }

  // -- header bar: queue counts + run indicator ---------------------------------
  // One poller for every page: fast while a run is going, slow when idle, immediately when the tab
  // comes back or a page sees a run end. A run that ends updates the counts, swaps "running" for its
  // final status, and says so once (toast + "app:runfinished" event for the page).
  const header = {active: null, lastId: 0, announced: new Set(), timer: null};

  function renderRunPill(r) {
    const a = $('#active-run');
    if (!a) return;
    const last = r.last_run;
    if (r.active_run) {
      a.className = 'running';
      a.href = `/runs/${r.active_run}`;
      a.textContent = `● run #${r.active_run} running`;
      a.title = last && last.id === r.active_run ? last.label : '';
    } else if (last) {
      a.className = `st-${last.status}`;
      a.href = `/runs/${last.id}`;
      a.textContent = `last run #${last.id} ${last.status}`;
      a.title = last.label || '';
    } else {
      a.className = 'hidden';
    }
  }

  function refreshRunTables() {
    // board + runs page: reload the run history table from the page itself
    const t = $('table.runs');
    if (!t) return;
    fetch(location.pathname).then(r => r.text()).then(html => {
      const fresh = new DOMParser().parseFromString(html, 'text/html').querySelector('table.runs');
      if (fresh) t.replaceWith(fresh);
    }).catch(() => {});
  }

  function runFinished(id, last) {
    if (header.announced.has(id)) return;
    header.announced.add(id);
    const st = last && last.id === id ? last.status : 'finished';
    const reload = document.body.classList.contains('queue-page') ? ' — reload to refresh this list' : '';
    toast(`Run #${id} ${last && last.id === id ? `(${last.label}) ` : ''}${st}${reload}`, st === 'error');
    refreshRunTables();
    document.dispatchEvent(new CustomEvent('app:runfinished', {detail: {id, status: st}}));
  }

  async function refreshCounts() {
    clearTimeout(header.timer);
    let r = null;
    try {
      r = await (await fetch('/api/counts', {cache: 'no-store'})).json();
      for (const [k, v] of Object.entries(r.counts)) $$(`[data-count="${k}"]`).forEach(e => { e.textContent = v; });
      renderRunPill(r);
      const last = r.last_run;
      // ended since the last look: the run we saw going, or a newer one that came and went between polls
      if (header.active && header.active !== r.active_run) runFinished(header.active, last);
      if (last && !r.active_run && last.id > header.lastId) runFinished(last.id, last);
      if (r.active_run && r.active_run !== header.active) refreshRunTables();
      header.active = r.active_run || null;
      if (last) header.lastId = Math.max(header.lastId, last.id);
    } catch (_) { /* server restarting; try again on the next tick */ }
    header.timer = setTimeout(refreshCounts, header.active ? 2000 : 10000);
    return r;
  }

  function startHeader() {
    const a = $('#active-run');
    const id = a ? Number(a.getAttribute('href').split('/').pop()) || 0 : 0;
    header.active = a && a.classList.contains('running') ? id || null : null;
    header.lastId = id;
    header.timer = setTimeout(refreshCounts, header.active ? 2000 : 10000);
    document.addEventListener('visibilitychange', () => { if (!document.hidden) refreshCounts(); });
  }

  // Scroll `el` into view inside its own scroll box only. Element.scrollIntoView() also scrolls every
  // scrollable ancestor (the window too), which pushed the header and the run buttons off screen.
  function keepVisible(el, box) {
    if (!el || !box) return;
    const head = $('thead', box);
    const b = box.getBoundingClientRect(), r = el.getBoundingClientRect();
    const top = b.top + box.clientTop + (head ? head.offsetHeight : 0);
    const bottom = b.top + box.clientTop + box.clientHeight;
    if (r.top < top) box.scrollTop -= top - r.top;
    else if (r.bottom > bottom) box.scrollTop += r.bottom - bottom;
  }

  // -- live log (SSE) ---------------------------------------------------------
  function follow(runId, pre, onDone) {
    if (!runId || !pre) return null;
    pre.textContent = '';
    const es = new EventSource(`/api/runs/${runId}/stream`);
    let atBottom = true;
    pre.addEventListener('scroll', () => { atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 20; });
    es.onmessage = (ev) => {
      pre.append(JSON.parse(ev.data) + '\n');
      if (atBottom) pre.scrollTop = pre.scrollHeight;
    };
    es.addEventListener('done', (ev) => {
      es.close();
      const st = JSON.parse(ev.data).status;
      pre.append(`\n[console] run finished: ${st}\n`);
      if (atBottom) pre.scrollTop = pre.scrollHeight;
      onDone && onDone(st);
    });
    es.onerror = () => { /* browser retries automatically */ };
    return es;
  }

  function wireCancel() {
    const b = $('#cancel-run');
    if (!b) return;
    b.addEventListener('click', async () => {
      if (!b.dataset.run || !confirm('Cancel this run? It gets SIGINT first, then SIGTERM after 20 s.')) return;
      const r = await post(`/api/runs/${b.dataset.run}/cancel`);
      toast(r.ok ? 'Cancelling…' : 'Run is not active', !r.ok);
    });
  }

  async function startRun(kind, opts) {
    const r = await post('/api/runs', {kind, opts});
    if (!r.ok) { toast(r.error || 'could not start', true); return null; }
    toast(`Run #${r.id} started`);
    return r.id;
  }

  // -- board ------------------------------------------------------------------
  function board() {
    const form = $('#runform');
    const pre = $('#log');
    const cancel = $('#cancel-run');
    const showOpts = () => {
      const kind = form.kind.value;
      $$('.opts label', form).forEach(l => l.classList.toggle('hidden', !l.dataset.for.split(' ').includes(kind)));
    };
    form.kind.addEventListener('change', showOpts);
    showOpts();
    $$('button.run').forEach(b => b.addEventListener('click', () => {
      form.kind.value = b.dataset.kind; showOpts();
      form.classList.remove('flash'); void form.offsetWidth; form.classList.add('flash');
      form.querySelector('button[type=submit]').focus({preventScroll: true});
    }));
    let es = null;
    const watch = (id, active) => {
      es && es.close();
      pre.dataset.run = id;
      cancel.dataset.run = id;
      cancel.classList.toggle('hidden', !active);
      es = follow(id, pre, () => { cancel.classList.add('hidden'); refreshCounts(); });
    };
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const kind = form.kind.value;
      const opts = {};
      $$('.opts label:not(.hidden) input, .opts label:not(.hidden) select', form).forEach(i => {
        opts[i.name] = i.type === 'checkbox' ? i.checked : i.value;
      });
      if (kind === 'apply' && !opts.dry_run &&
          !confirm(`Really submit up to ${opts.limit} application(s)? Dry run is OFF.`)) return;
      const id = await startRun(kind, opts);
      if (id) { watch(id, true); refreshCounts(); }
    });
    wireCancel();
    wageFloor();
    salaryAsk();
    if (pre.dataset.run) watch(pre.dataset.run, !!document.querySelector('#active-run.running'));
  }

  // -- wage floor (searches.yaml min_salary) ------------------------------------
  function wageFloor() {
    const f = $('#wage-floor');
    if (!f) return;
    const input = f.min_salary, hint = $('#wage-floor-hint');
    const money = n => '$' + Math.round(n).toLocaleString('en-US');
    const showHint = () => {
      const n = Number(input.value) || 0;
      hint.textContent = n > 0 ? `${money(n)}/yr ≈ ${money(n / 2080)}/hr.` : 'Off: pay never drops a job.';
    };
    input.addEventListener('input', showHint);
    showHint();
    f.addEventListener('submit', async (e) => {
      e.preventDefault();
      const r = await post('/api/settings', {min_salary: input.value});
      if (!r.ok) { toast(r.error || 'save failed', true); return; }
      input.value = r.min_salary;
      showHint();
      const pill = $('#wage-floor-pill');
      if (pill) { pill.textContent = r.min_salary ? money(r.min_salary) : 'off'; pill.className = r.min_salary ? '' : 'warn'; }
      const changes = [r.demoted && `${r.demoted} dropped`, r.restored && `${r.restored} restored`].filter(Boolean);
      toast(`Wage floor ${r.min_salary ? money(r.min_salary) : 'off'}` + (changes.length ? ` · ${changes.join(', ')}` : ''));
      refreshCounts();
    });
  }

  // -- salary ask bump (searches.yaml salary_ask_bump, patch #45) ---------------
  function salaryAsk() {
    const f = $('#salary-ask');
    if (!f) return;
    const input = f.salary_ask_bump, hint = $('#salary-ask-hint');
    const floorInput = $('#wage-floor') && $('#wage-floor').min_salary;
    const money = n => '$' + Math.round(n).toLocaleString('en-US');
    const showHint = () => {
      const bump = Number(input.value) || 0, floor = Number(floorInput && floorInput.value) || 0;
      hint.textContent = floor > 0
        ? `No posted pay → asks ${money(floor + bump)}/yr.`
        : `Wage floor is off, so the profile's salary_expectation is the base.`;
    };
    input.addEventListener('input', showHint);
    if (floorInput) floorInput.addEventListener('input', showHint);
    showHint();
    f.addEventListener('submit', async (e) => {
      e.preventDefault();
      const r = await post('/api/settings', {salary_ask_bump: input.value});
      if (!r.ok) { toast(r.error || 'save failed', true); return; }
      input.value = r.salary_ask_bump;
      showHint();
      toast(`Salary ask: floor + ${money(r.salary_ask_bump)} when no pay is posted`);
    });
  }

  // -- run page ---------------------------------------------------------------
  function runPage() {
    const pre = $('#log');
    wireCancel();
    follow(pre.dataset.run, pre, (st) => {
      const s = $('#run-status'); s.textContent = st; s.className = `badge st-${st}`;
      $('#cancel-run').classList.add('hidden');
      refreshCounts();
    });
  }

  // -- queue page -------------------------------------------------------------
  // local patch #46: answer one agent question (job panel or saved-answers page)
  async function submitAnswer(form) {
    const scopeEl = form.elements.scope;
    const scope = form.elements.global ? (form.elements.global.checked ? 'global' : 'job')
                                       : (scopeEl ? scopeEl.value : 'global');
    const answer = form.elements.answer.value.trim();
    if (!answer) { toast('type an answer first', true); return null; }
    let r;
    try {
      r = await post('/api/answer', {id: Number(form.dataset.id), answer, scope});
    } catch (err) {  // network failure: the console is not running or not reachable
      toast(`Not saved: could not reach the console (${err.message}). Is it running?`, true);
      return null;
    }
    if (r.error) { clientLog('answer', `save refused: ${r.error}`); toast(`Not saved: ${r.error}`, true); return null; }
    const others = r.answered.length - 1;
    toast((r.requeued.length ? `saved; ${r.requeued.length} job(s) back in Approved to send` : 'saved')
          + (others > 0 ? ` (also answered ${others} other open question(s))` : ''));
    refreshCounts();
    return r;
  }

  function answersPage() {
    document.addEventListener('submit', async (e) => {
      const form = e.target.closest('form.answer-q');
      if (!form) return;
      e.preventDefault();
      await submitAnswer(form);
    });
    $$('button[data-delete]').forEach(b => b.addEventListener('click', async () => {
      if (!confirm('Delete this saved answer? The agent will ask again when it meets the question.')) return;
      const r = await post('/api/answer/delete', {id: Number(b.dataset.delete)});
      if (r.error) { toast(r.error, true); return; }
      b.closest('tr').remove(); toast('deleted'); refreshCounts();
    }));
  }

  function queue(actions) {
    const bulk = $('#bulk');
    const qkey = bulk.dataset.queue;
    const tbody = $('#jobs tbody');
    const detail = $('#detail');
    const undoBtn = $('#undo-last');
    let cur = -1;
    let lastBatch = null;  // urls of the last decision, for page-level undo
    const rows = () => $$('tr[data-url]', tbody);
    const selected = () => rows().filter(r => $('.sel', r).checked);
    const updateSel = () => { $('#sel-count').textContent = `${selected().length} selected`; };

    async function show(i) {
      const rs = rows();
      if (!rs.length) { detail.innerHTML = '<p class="dim">Queue is empty.</p>'; cur = -1; return; }
      cur = Math.max(0, Math.min(i, rs.length - 1));
      rs.forEach((r, k) => r.classList.toggle('cur', k === cur));
      const row = rs[cur];
      keepVisible(row, tbody.closest('.list'));
      const url = row.dataset.url;
      const html = await (await fetch(`/job?url=${encodeURIComponent(url)}&queue=${qkey}`)).text();
      if (rows()[cur] === row) {
        detail.innerHTML = html;
        detail.scrollTop = 0;
        // bring the first open agent question into view so its answer box and Save are visible
        const openQ = $('form.answer-q.open', detail);
        if (openQ) openQ.scrollIntoView({block: 'nearest'});
        $$('.tabs button', detail).forEach(b => b.addEventListener('click', () => {
          $$('.tabs button', detail).forEach(x => x.classList.toggle('on', x === b));
          $$('.tab', detail).forEach(t => t.classList.toggle('hidden', t.dataset.tab !== b.dataset.tab));
        }));
      }
    }

    const targetRows = () => {
      const t = selected();
      return t.length ? t : (cur >= 0 && rows()[cur] ? [rows()[cur]] : []);
    };

    function rememberReason(reason) {
      const list = $('#reason-list');
      if (!reason || !list) return;
      if ([...list.options].some(o => o.value.toLowerCase() === reason.toLowerCase())) return;
      const o = document.createElement('option'); o.value = reason; list.prepend(o);
    }

    function setBadge(row, reason) {
      const b = $('.rej', row);
      if (!b) return;
      b.textContent = `✗ ${b.dataset.stage}${reason ? ': ' + reason : ''}`;
      b.title = reason || '';
    }

    async function act(action, opts = {}) {
      if (!actions.includes(action) && action !== 'undo') return;
      const targets = opts.rows || targetRows();
      if (!targets.length) { toast('Nothing selected', true); return; }
      const urls = targets.map(r => r.dataset.url);
      if (action === 'mark_applied' && !confirm(`Mark ${urls.length} job(s) as applied?`)) return;
      const reason = (opts.reason !== undefined ? opts.reason : (($('#reason') || {}).value || '')).trim();
      const r = await post('/api/act', {urls, action, reason, queue: qkey});
      if (r.error) { toast(r.error, true); return; }
      if (r.errors && r.errors.length) toast(r.errors.join('\n'), true);
      if (r.done && (action === 'reject' || action === 'reason')) rememberReason(reason);
      if (r.done && action === 'reason') {
        // rows stay in the Rejected queue -- just update them
        toast(reason ? `reason set on ${r.done} job(s): ${reason}` : `reason cleared on ${r.done} job(s)`);
        lastBatch = urls; undoBtn.classList.remove('hidden');
        targets.forEach(t => { if (!r.errors.some(e => e.startsWith(t.dataset.url + ':'))) setBadge(t, reason); });
        if (cur >= 0) show(cur);
        return;
      }
      if (r.done && (action === 'release' || action === 'hold')) {
        toast(`${action === 'release' ? 'sent to scoring' : 'back to the role gate'}: ${r.done} job(s)`);
        setTimeout(() => location.reload(), 600);  // rows stay in the unfiltered list: reload to refresh badges
        return;
      }
      if (r.done) {
        toast(`${action.replace('_', ' ')}: ${r.done} job(s)${action === 'reject' && reason ? ' — ' + reason : ''}`);
        if (['approve', 'reject', 'send_approve', 'clear', 'send_clear'].includes(action)) {
          lastBatch = urls; undoBtn.classList.remove('hidden');
        }
        const firstIdx = rows().indexOf(targets[0]);
        targets.forEach(t => { if (!r.errors.some(e => e.startsWith(t.dataset.url + ':'))) t.remove(); });
        $('#select-all').checked = false;
        updateSel();
        show(firstIdx);
        refreshCounts();
      }
    }

    async function undoLast() {
      if (!lastBatch) return;
      const r = await post('/api/act', {urls: lastBatch, action: 'undo', queue: qkey});
      if (r.done) { toast(`Undid ${r.done}; reloading`); setTimeout(() => location.reload(), 400); }
      else toast((r.errors || []).join('\n') || 'nothing to undo', true);
    }

    // Shift+R: ask for a reason for just this reject
    const dlg = $('#reason-dlg');
    function rejectWithPrompt() {
      if (!dlg || !actions.includes('reject')) return;
      const targets = targetRows();
      if (!targets.length) { toast('Nothing selected', true); return; }
      const input = $('#reason-dlg-input');
      $('#reason-dlg-n').textContent = `${targets.length} job${targets.length > 1 ? 's' : ''}`;
      input.value = ($('#reason') || {}).value || '';
      dlg.returnValue = '';
      dlg.showModal();
      input.focus(); input.select();
      dlg.addEventListener('close', () => {
        if (dlg.returnValue === 'ok') act('reject', {rows: targets, reason: input.value});
      }, {once: true});
    }

    // reason edit form inside the detail panel (rejected jobs)
    detail.addEventListener('submit', async (e) => {
      const form = e.target.closest('form.reason-edit');
      if (!form) return;
      e.preventDefault();
      const row = rows().find(r => r.dataset.url === form.dataset.url);
      const reason = form.elements.reason.value.trim();
      const r = await post('/api/act', {urls: [form.dataset.url], action: 'reason', reason, queue: qkey});
      if (r.error || (r.errors && r.errors.length)) { toast(r.error || r.errors.join('\n'), true); return; }
      rememberReason(reason);
      if (row) setBadge(row, reason);
      lastBatch = [form.dataset.url]; undoBtn.classList.remove('hidden');
      toast(reason ? `reason saved: ${reason}` : 'reason cleared');
      if (cur >= 0) show(cur);
    });

    // agent questions inside the detail panel
    detail.addEventListener('submit', async (e) => {
      const form = e.target.closest('form.answer-q');
      if (!form) return;
      e.preventDefault();
      const r = await submitAnswer(form);
      if (!r) return;
      // patch #49: stay on the job once its last question is answered, so its panel can offer
      // "Apply now"; the row leaves the Needs-your-answers list on the next page load
      const row = cur >= 0 ? rows()[cur] : null;
      if (row && qkey === 'needs_input' && r.requeued.includes(row.dataset.url)) row.classList.add('moved');
      if (cur >= 0) show(cur);
    });

    // patch #49: "Apply now" in the detail panel -- an apply run for this one job
    detail.addEventListener('click', async (e) => {
      const btn = e.target.closest('button.apply-now-btn');
      if (!btn) return;
      const box = btn.closest('.apply-now');
      const dry = $('input[name=dry_run]', box).checked;
      const what = dry ? 'Fill the application for' : 'Submit the application for';
      if (!confirm(`${what} "${box.dataset.title || box.dataset.url}" now?` +
                   (dry ? '' : '\n\nThis sends it to the employer.'))) return;
      btn.disabled = true;
      const id = await startRun('apply', {url: box.dataset.url, limit: 1, dry_run: dry, headless: false});
      btn.disabled = false;
      if (id) { refreshCounts(); window.location.href = `/runs/${id}`; }
    });

    tbody.addEventListener('click', (e) => {
      const row = e.target.closest('tr[data-url]');
      if (!row) return;
      if (e.target.classList.contains('sel')) { updateSel(); return; }
      show(rows().indexOf(row));
    });
    $('#select-all').addEventListener('change', (e) => {
      rows().forEach(r => { $('.sel', r).checked = e.target.checked; }); updateSel();
    });
    $$('button[data-act]', bulk).forEach(b => b.addEventListener('click', () => act(b.dataset.act)));
    undoBtn.addEventListener('click', undoLast);
    $$('button.run[data-quick]').forEach(b => b.addEventListener('click', async () => {
      const kind = b.dataset.kind;
      const msg = kind === 'apply' ? 'Start apply (dry run, 1 job, visible Chrome)?' : `Start "${b.textContent.trim()}" with default options?`;
      if (!confirm(msg)) return;
      const id = await startRun(kind, kind === 'apply' ? {dry_run: true, limit: 1} : {});
      if (id) location.href = `/runs/${id}`;
    }));

    document.addEventListener('keydown', (e) => {
      if (e.target.matches('input[type=text], input:not([type]), select, textarea') || e.metaKey || e.ctrlKey || e.altKey) return;
      const k = e.key;
      if (k === 'j' || k === 'ArrowDown') { e.preventDefault(); show(cur + 1); }
      else if (k === 'k' || k === 'ArrowUp') { e.preventDefault(); show(cur - 1); }
      else if (k === 'x' && cur >= 0) { const c = $('.sel', rows()[cur]); c.checked = !c.checked; updateSel(); }
      else if (k === 'a') act('approve');
      else if (k === 's') act('send_approve');
      else if (k === 'r') act('reject');
      else if (k === 'R') { e.preventDefault(); rejectWithPrompt(); }
      else if (k === 'u') undoLast();
      else if (k === 'o' && cur >= 0) {
        const a = $('.links a', detail);
        if (a && a.getAttribute('href') !== '#') window.open(a.href, '_blank', 'noopener');
      }
      else if (k === '?') $('#keys').showModal();
    });

    if (rows().length) show(0);
  }

  startHeader();
  window.APP = {board, queue, runPage, answersPage, toast, refreshCounts};
})();
