// Everything the server cannot do on its own: the SSE stream, the modals, the
// live "resolves to" line, and the narrow-layout measurement. No framework, no
// build step, no polling.

(() => {
  const $ = (sel, root = document) => root.querySelector(sel);
  const list = $('#list');

  // ---------- narrow layout -------------------------------------------------
  // Measured from the list itself, not the viewport, so a split pane behaves.
  const NARROW_AT = 720;
  function measure() {
    if (!list) return;
    list.classList.toggle('is-narrow', list.getBoundingClientRect().width < NARROW_AT);
  }
  if (list) {
    new ResizeObserver(measure).observe(document.documentElement);
    new ResizeObserver(measure).observe(list);
    measure();
  }

  // ---------- actions -------------------------------------------------------
  async function post(path, fields) {
    const body = new URLSearchParams(fields);
    const res = await fetch(path, {
      method: 'POST',
      headers: { 'content-type': 'application/x-www-form-urlencoded', accept: 'application/json' },
      body,
    });
    return res;
  }

  function itemIdOf(el) {
    const holder = el.closest('[data-item-id]');
    return holder ? holder.dataset.itemId : null;
  }

  document.addEventListener('click', async (event) => {
    const trigger = event.target.closest('[data-action]');
    if (!trigger) return;
    const action = trigger.dataset.action;
    const itemId = itemIdOf(trigger);

    if (action === 'dismiss') { closeModal(); return; }
    if (action === 'pick-preset') { pickPreset(trigger); return; }
    if (!itemId) return;

    switch (action) {
      case 'done':
        await post('/items/done', { item_id: itemId });
        closeModal();
        break;
      case 'reactivate':
        await post('/items/reactivate', { item_id: itemId });
        closeModal();
        break;
      case 'priority':
        closeMenus();
        await post('/items/priority', { item_id: itemId, priority: trigger.dataset.priority });
        break;
      case 'snooze':
        await snooze({ item_id: itemId, ...pickedTime(trigger) });
        break;
      case 'remind':
        await remind({ item_id: itemId, ...pickedTime(trigger) });
        break;
      case 'both':
        // One instant, both actions: quiet until it, a guaranteed return at it.
        // The reminder route writes the pair, so the two land together.
        await remind({ item_id: itemId, ...pickedTime(trigger), also_snooze: '1' });
        break;
      case 'cancel-reminder':
        closeMenus();
        await post('/items/remind/cancel', { item_id: itemId });
        closeModal();
        break;
      case 'history':
        await openModal('/items/history?id=' + encodeURIComponent(itemId));
        break;
      default:
        return;
    }
  });

  // A rejected snooze — a wake time already in the past, a preset that is gone —
  // says so where the page already speaks, rather than failing silently.
  async function snooze(fields) {
    const res = await post('/items/snooze', fields);
    if (res.ok) {
      closeMenus();
      closeModal();
      return;
    }
    const data = await res.json().catch(() => ({}));
    logLine(data.error || 'That item could not be snoozed.', 'err');
  }

  // ---------- time menus ----------------------------------------------------
  // In both menus a preset and the explicit date-time only pick a time; the two
  // buttons at the bottom are what apply it. Neither can be pressed until
  // something is picked, so there is no "apply what exactly?" case to define.

  function pickPreset(button) {
    const menu = button.closest('.menu');
    if (!menu) return;
    menu.querySelectorAll('[data-action="pick-preset"]').forEach((entry) => {
      entry.classList.toggle('on', entry === button);
    });
    const at = menu.querySelector('[data-pick-at]');
    if (at) at.value = '';
    armApply(menu);
  }

  // The explicit date and time is the other way to pick, so it clears a preset.
  document.addEventListener('input', (event) => {
    const at = event.target.closest('[data-pick-at]');
    if (!at) return;
    const menu = at.closest('.menu');
    if (!menu) return;
    if (at.value) {
      menu.querySelectorAll('[data-action="pick-preset"].on').forEach((entry) => {
        entry.classList.remove('on');
      });
    }
    armApply(menu);
  });

  function picked(menu) {
    if (!menu) return null;
    const at = menu.querySelector('[data-pick-at]');
    if (at && at.value) return { at: at.value };
    const preset = menu.querySelector('[data-action="pick-preset"].on');
    return preset ? { preset: preset.dataset.preset } : null;
  }

  function pickedTime(button) {
    return picked(button.closest('.menu')) || {};
  }

  function armApply(menu) {
    const ready = picked(menu) !== null;
    menu.querySelectorAll('[data-apply]').forEach((button) => {
      button.disabled = !ready;
    });
  }

  async function remind(fields) {
    const res = await post('/items/remind', fields);
    if (res.ok) {
      closeMenus();
      closeModal();
      return;
    }
    const data = await res.json().catch(() => ({}));
    logLine(data.error || 'That reminder could not be set.', 'err');
  }

  document.addEventListener('submit', async (event) => {
    const form = event.target;
    if (form.id === 'add-form') {
      event.preventDefault();
      const input = $('#add-input');
      const res = await post('/add', { text: input.value });
      const data = await res.json().catch(() => ({}));
      if (res.ok) {
        // The item is added; `add_error` only says its fetch fell short, so the
        // field clears and the complaint stays under it.
        input.value = '';
        renderResolved(
          data.add_error ? { kind: 'error', message: data.add_error } : { kind: 'empty' }
        );
      } else {
        renderResolved(data);
      }
    }
  });

  // The title opens GitHub in a new tab and the modal here at the same time, so
  // the action is already in front of you when you come back.
  document.addEventListener('click', (event) => {
    const title = event.target.closest('[data-open-item]');
    if (!title) return;
    const itemId = itemIdOf(title);
    if (!itemId) return;
    if (title.getAttribute('href') === '#') event.preventDefault();
    openModal('/items/modal?id=' + encodeURIComponent(itemId));
  });

  // ---------- modal ---------------------------------------------------------
  const scrim = $('#scrim');
  const modal = $('#modal');

  async function openModal(url) {
    const res = await fetch(url, { headers: { accept: 'text/html' } });
    if (!res.ok) return;
    modal.innerHTML = await res.text();
    modal.hidden = false;
    scrim.hidden = false;
  }
  function closeModal() {
    if (!modal || modal.hidden) return;
    modal.hidden = true;
    scrim.hidden = true;
    modal.innerHTML = '';
  }
  function closeMenus(except) {
    document.querySelectorAll('details.dd[open]').forEach((dd) => {
      if (dd !== except) dd.open = false;
    });
  }
  if (scrim) scrim.addEventListener('click', closeModal);
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') { closeModal(); closeMenus(); }
  });
  document.addEventListener('click', (event) => {
    if (!event.target.closest('details.dd')) closeMenus();
  }, true);

  // ---------- dropdown menus ------------------------------------------------
  // A row lives inside the list, and the modal scrolls its own body, so an
  // absolutely positioned menu is clipped by one or the other. Pin the open one
  // to the viewport instead, and clamp it so it is fully on screen either way.
  const MENU_GAP = 4;
  const MENU_EDGE = 8;
  // On a short viewport a long preset list fits neither above nor below. Take
  // the roomier side and scroll the menu rather than letting its last entry sit
  // off screen where nothing can reach it.
  const MENU_MIN = 96;

  function pin(dd) {
    const summary = dd.querySelector(':scope > summary');
    const menu = dd.querySelector(':scope > .menu');
    if (!summary || !menu) return;
    menu.style.position = 'fixed';
    menu.style.right = 'auto';
    menu.style.bottom = 'auto';
    // Measure unclamped: a repin would otherwise keep last pass's max-height.
    menu.style.maxHeight = '';
    menu.style.overflowY = '';
    const anchor = summary.getBoundingClientRect();
    const box = menu.getBoundingClientRect();
    const roomAbove = anchor.top - MENU_GAP - MENU_EDGE;
    const roomBelow = window.innerHeight - MENU_EDGE - MENU_GAP - anchor.bottom;
    let up = dd.classList.contains('up');
    if (up && box.height > roomAbove && box.height <= roomBelow) up = false;
    if (!up && box.height > roomBelow && box.height <= roomAbove) up = true;
    if (box.height > roomAbove && box.height > roomBelow) up = roomAbove > roomBelow;

    const room = Math.max(up ? roomAbove : roomBelow, MENU_MIN);
    const height = Math.min(box.height, room);
    if (box.height > room) {
      menu.style.maxHeight = room + 'px';
      menu.style.overflowY = 'auto';
    }
    const top = up ? anchor.top - MENU_GAP - height : anchor.bottom + MENU_GAP;
    const left = up ? anchor.right - box.width : anchor.left;
    menu.style.top =
      Math.max(MENU_EDGE, Math.min(top, window.innerHeight - MENU_EDGE - height)) + 'px';
    menu.style.left =
      Math.max(MENU_EDGE, Math.min(left, window.innerWidth - box.width - MENU_EDGE)) + 'px';
  }

  function unpin(dd) {
    const menu = dd.querySelector(':scope > .menu');
    if (menu) menu.removeAttribute('style');
  }

  // `toggle` does not bubble, so this listens in the capture phase; it reaches
  // menus rendered later by SSE or by the modal without any re-binding.
  document.addEventListener('toggle', (event) => {
    const dd = event.target;
    if (!(dd instanceof HTMLElement) || !dd.matches('details.dd')) return;
    if (dd.open) { closeMenus(dd); pin(dd); } else { unpin(dd); }
  }, true);

  const repin = () => document.querySelectorAll('details.dd[open]').forEach(pin);
  window.addEventListener('resize', repin);
  window.addEventListener('scroll', repin, true);

  // ---------- settings: selects that save themselves ------------------------
  document.addEventListener('change', (event) => {
    const select = event.target.closest('[data-submit-on-change]');
    if (select && select.form) select.form.requestSubmit();
  });

  // ---------- add field: live resolution ------------------------------------
  const addInput = $('#add-input');
  const resolved = $('#add-resolved');

  function renderResolved(data) {
    if (!resolved) return;
    if (!data || data.kind === 'empty') { resolved.textContent = ''; return; }
    if (data.kind === 'error') {
      // The message already names the tied candidates; do not repeat them.
      resolved.innerHTML = '<span class="bad"></span>';
      resolved.firstChild.textContent = data.message;
      return;
    }
    const label = data.kind === 'github' ? 'Resolves to ' : 'Adds a TODO ';
    resolved.textContent = label;
    const span = document.createElement('span');
    span.className = 'ok';
    span.textContent = data.display;
    resolved.appendChild(span);
    resolved.appendChild(document.createTextNode(' · press Enter to add'));
  }

  if (addInput) {
    let timer = null;
    addInput.addEventListener('input', () => {
      clearTimeout(timer);
      timer = setTimeout(async () => {
        const res = await fetch('/api/resolve?q=' + encodeURIComponent(addInput.value));
        renderResolved(await res.json());
      }, 120);
    });
  }

  // ---------- refresh -------------------------------------------------------
  const refreshBtn = $('#refresh');
  const log = $('#log');
  const logBody = $('#log-body');
  const rateLimit = $('#ratelimit');

  function logLine(text, cls) {
    if (!logBody) return;
    log.hidden = false;
    const line = document.createElement('div');
    line.className = 'line' + (cls ? ' ' + cls : '');
    line.textContent = text;
    logBody.appendChild(line);
    logBody.scrollTop = logBody.scrollHeight;
  }
  if ($('#log-dismiss')) $('#log-dismiss').addEventListener('click', () => { log.hidden = true; });

  // Disabled for as long as a refresh is running, so a second click cannot ask
  // for one the server is bound to refuse.
  function setRefreshBusy(busy) {
    if (!refreshBtn) return;
    refreshBtn.disabled = busy;
    refreshBtn.classList.toggle('busy', busy);
  }

  if (refreshBtn) {
    refreshBtn.addEventListener('click', async () => {
      if (refreshBtn.dataset.unavailable) {
        logLine('Refresh is not available: no GitHub integration is wired up.', 'err');
        return;
      }
      if (refreshBtn.disabled) return;
      setRefreshBusy(true);
      const res = await post('/refresh', {});
      const data = await res.json().catch(() => ({}));
      if (data.status === 'started') {
        logLine('Refresh started.');
      } else {
        logLine(data.detail || 'Refresh could not start.', 'err');
        setRefreshBusy(false);
      }
    });
  }

  function onRefreshMessage(msg) {
    const parts = [];
    if (msg.source) parts.push(msg.source);
    parts.push(msg.detail || msg.type);
    if (msg.count !== null && msg.count !== undefined) parts.push('(' + msg.count + ')');
    const isError = msg.type === 'source_error' || msg.type === 'refresh_error';
    const isDone = msg.type === 'refresh_done';
    logLine(parts.join(' · '), isError ? 'err' : (isDone ? 'ok' : ''));
    if (msg.rate_limit && rateLimit) {
      rateLimit.textContent = 'rate limit ' + msg.rate_limit.remaining + '/' + msg.rate_limit.limit;
    }
    if (msg.type === 'refresh_started') setRefreshBusy(true);
    if (isDone || msg.type === 'refresh_error') setRefreshBusy(false);
  }

  // ---------- SSE -----------------------------------------------------------
  // Every message means "re-render this item", never "add one to a count", so a
  // dropped message costs freshness and not correctness.
  function rowFor(itemId) {
    return list ? list.querySelector('[data-item-id="' + CSS.escape(itemId) + '"]') : null;
  }

  function groupSection(info) {
    let section = list.querySelector('.grp[data-group-key="' + CSS.escape(info.key) + '"]');
    if (section) return section;
    section = document.createElement('section');
    section.className = 'grp';
    section.dataset.groupKey = info.key;
    section.dataset.groupSort = info.sort;
    section.innerHTML = '<div class="group"><span class="label"></span> <span class="count">0</span></div>';
    section.querySelector('.label').textContent = info.label;
    const after = [...list.querySelectorAll('.grp')].find((s) => s.dataset.groupSort > info.sort);
    list.insertBefore(section, after || list.querySelector('.empty'));
    return section;
  }

  function place(section, row) {
    const descending = list.dataset.sortDesc === '1';
    const key = row.dataset.sort;
    const siblings = [...section.querySelectorAll(':scope > .row')].filter((r) => r !== row);
    const before = siblings.find((r) => (descending ? r.dataset.sort < key : r.dataset.sort > key));
    section.insertBefore(row, before || null);
  }

  function tidy() {
    let total = 0;
    list.querySelectorAll('.grp').forEach((section) => {
      const rows = section.querySelectorAll(':scope > .row').length;
      total += rows;
      if (rows === 0) section.remove();
      else section.querySelector('.count').textContent = rows;
    });
    const empty = list.querySelector('.empty');
    if (empty) empty.hidden = total > 0;
  }

  function onItemMessage(msg) {
    if (!list) return;
    const existing = rowFor(msg.item_id);
    if (!msg.match) {
      if (existing) existing.remove();
      tidy();
      return;
    }
    const holder = document.createElement('div');
    holder.innerHTML = msg.html.trim();
    const row = holder.firstElementChild;
    if (!row) return;
    if (existing) existing.remove();
    place(groupSection(msg.group), row);
    tidy();
    measure();
  }

  // A back/forward restore from bfcache brings back whatever the page looked
  // like when it was cached, and the old EventSource with it: dead, and blind
  // to everything that happened while cached. Start from a fresh render.
  window.addEventListener('pageshow', (event) => {
    if (event.persisted) window.location.reload();
  });

  const source = new EventSource('/events' + window.location.search);
  source.addEventListener('item', (event) => {
    try { onItemMessage(JSON.parse(event.data)); } catch (err) { /* malformed frame */ }
  });
  source.addEventListener('refresh', (event) => {
    try { onRefreshMessage(JSON.parse(event.data)); } catch (err) { /* malformed frame */ }
  });
  // The server dropped a message meant for this connection, so at least one row
  // is wrong and nothing later will correct it. Start from a fresh render.
  source.addEventListener('stale', () => { window.location.reload(); });
})();
