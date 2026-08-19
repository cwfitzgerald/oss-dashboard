// Everything the server cannot do on its own: the SSE stream, the modals, the
// live "resolves to" line, and the narrow-layout measurement. No framework, no
// build step, no polling.

(() => {
  const $ = (sel, root = document) => root.querySelector(sel);
  // The wrapper outlives the fragment inside it, which is replaced whole when
  // the stream reopens, so `list` is re-read rather than captured once.
  const listWrap = $('#list-wrap');
  let list = $('#list');

  // ---------- narrow layout -------------------------------------------------
  // Measured from the list itself, not the viewport, so a split pane behaves.
  const NARROW_AT = 720;
  function measure() {
    if (!list) return;
    list.classList.toggle('is-narrow', list.getBoundingClientRect().width < NARROW_AT);
  }
  if (listWrap) {
    new ResizeObserver(measure).observe(document.documentElement);
    new ResizeObserver(measure).observe(listWrap);
    measure();
  }

  // ---------- collapsed groups ----------------------------------------------
  // Which sections are collapsed is the browser's, not the URL's, so a
  // bookmarked filter stays a filter. The key is the grouping axis plus the
  // group's own identifier, so "Triage" collapsed under priority says nothing
  // about a repository of the same name.
  const COLLAPSED_KEY = 'oss-dashboard:collapsed-groups';

  function collapsedSet() {
    try {
      const raw = JSON.parse(localStorage.getItem(COLLAPSED_KEY) || '[]');
      return new Set(Array.isArray(raw) ? raw : []);
    } catch (err) {
      return new Set(); // unreadable storage costs the memory, not the page
    }
  }

  function storeCollapsed(set) {
    try {
      localStorage.setItem(COLLAPSED_KEY, JSON.stringify([...set]));
    } catch (err) { /* private mode, or a full quota: not worth failing over */ }
  }

  function collapseKeyFor(groupKey) {
    const axis = list ? list.dataset.groupAxis || '' : '';
    return axis + ':' + groupKey;
  }

  function applyCollapsed(section) {
    const header = section.querySelector(':scope > [data-group-toggle]');
    if (!header) return;
    const collapsed = collapsedSet().has(header.dataset.collapseKey);
    section.classList.toggle('collapsed', collapsed);
    header.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
  }

  function restoreCollapsed() {
    if (!list) return;
    list.querySelectorAll('.grp').forEach(applyCollapsed);
  }

  document.addEventListener('click', (event) => {
    const header = event.target.closest('[data-group-toggle]');
    if (!header) return;
    const section = header.closest('.grp');
    if (!section) return;
    const key = header.dataset.collapseKey;
    const collapsed = !section.classList.contains('collapsed');
    section.classList.toggle('collapsed', collapsed);
    header.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
    const set = collapsedSet();
    if (collapsed) set.add(key); else set.delete(key);
    storeCollapsed(set);
  });

  restoreCollapsed();

  // A link from the Log names one row, and the browser scrolls to it on its
  // own. The one case it cannot is a row inside a section this browser has
  // folded away: open that section and scroll there instead. The stored
  // collapsed set is left alone — this is a visit, not a choice.
  function revealTarget(scroll = true) {
    if (!list || !window.location.hash) return;
    const row = document.getElementById(decodeURIComponent(window.location.hash.slice(1)));
    if (!row) return;
    const section = row.closest('.grp');
    if (!section || !section.classList.contains('collapsed')) return;
    section.classList.remove('collapsed');
    const header = section.querySelector(':scope > [data-group-toggle]');
    if (header) header.setAttribute('aria-expanded', 'true');
    if (scroll) requestAnimationFrame(() => row.scrollIntoView({ block: 'center' }));
  }

  revealTarget();
  window.addEventListener('hashchange', revealTarget);

  // The list as the server has it now. The stream carries no ids and the bus
  // keeps no history, so a connection that dropped cannot be replayed — re-read
  // the same fragment the page was rendered with instead.
  async function relist() {
    if (!listWrap) return;
    const res = await fetch('/list' + window.location.search, {
      headers: { accept: 'text/html' },
      cache: 'no-store',
    });
    if (!res.ok) return;
    listWrap.innerHTML = await res.text();
    list = $('#list');
    restoreCollapsed();
    revealTarget(false);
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
    if (action === 'remove-priority') {
      // Removing a level asks first, and says how many items point at it.
      await openModal(
        '/settings/priorities/confirm-remove?id=' + encodeURIComponent(trigger.dataset.priorityId)
      );
      return;
    }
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
        // The item is added either way. `add_error` says its fetch fell short and
        // `add_note` that the row cannot show here, so the field clears and the
        // remark stays under it.
        input.value = '';
        if (data.add_error) renderResolved({ kind: 'error', message: data.add_error });
        else if (data.add_note) renderResolved({ kind: 'note', message: data.add_note });
        else renderResolved({ kind: 'empty' });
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
    if (data.kind === 'error' || data.kind === 'note') {
      // The message already names the tied candidates; do not repeat them.
      resolved.innerHTML = '<span class="' + (data.kind === 'note' ? 'warn' : 'bad') + '"></span>';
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

  // ---------- log page ------------------------------------------------------
  // The run you are watching streams into a card of its own; when it ends, the
  // durable entry replaces the feed beneath it. One fetch of the fragment the
  // page already rendered — no polling, and no second SSE topic.
  const feed = $('#log-feed');
  const liveWrap = $('#live-wrap');
  const liveStream = $('#live-stream');
  const liveRest = $('#live-rest');

  function measureFeed() {
    if (!feed) return;
    const narrow = feed.getBoundingClientRect().width < NARROW_AT;
    feed.classList.toggle('is-narrow', narrow);
    if (liveWrap) liveWrap.classList.toggle('is-narrow', narrow);
  }
  if (feed) {
    new ResizeObserver(measureFeed).observe(document.documentElement);
    new ResizeObserver(measureFeed).observe(feed);
    measureFeed();
  }

  function liveStart(msg) {
    if (!liveWrap) return;
    liveStream.textContent = '';
    if (liveRest) liveRest.textContent = '· running · started ' + clockOf(msg.at);
    liveWrap.hidden = false;
  }

  // A tab that connected mid-run never saw `refresh_started`, so it opens the
  // card without claiming a start time it does not know.
  function liveJoin() {
    if (!liveWrap || !liveWrap.hidden) return;
    if (liveRest) liveRest.textContent = '· running';
    liveWrap.hidden = false;
  }

  function clockOf(iso) {
    const when = new Date(iso);
    return isNaN(when) ? '' : when.toTimeString().slice(0, 5);
  }

  async function liveEnd() {
    if (!feed) return;
    if (liveWrap) liveWrap.hidden = true;
    const res = await fetch('/log/feed' + window.location.search, {
      headers: { accept: 'text/html' },
      cache: 'no-store',
    });
    if (!res.ok) return;
    feed.innerHTML = await res.text();
    measureFeed();
  }

  function logLine(text, cls) {
    // The log page's live card, or the dismissible panel every page carries.
    const body = liveStream || logBody;
    if (!body) return;
    if (body === liveStream) liveJoin();
    else if (log) log.hidden = false;
    const line = document.createElement('div');
    line.className = 'line' + (cls ? ' ' + cls : '');
    line.textContent = text;
    body.appendChild(line);
    body.scrollTop = body.scrollHeight;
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
    const isError = msg.type === 'source_error' || msg.type === 'refresh_error';
    const isDone = msg.type === 'refresh_done';
    const isEnd = isDone || msg.type === 'refresh_error';
    if (msg.type === 'refresh_started') liveStart(msg);

    const parts = [];
    if (msg.source) parts.push(msg.source);
    parts.push(msg.detail || msg.type);
    if (msg.count !== null && msg.count !== undefined) parts.push('(' + msg.count + ')');
    logLine(parts.join(' · '), isError ? 'err' : (isDone ? 'ok' : ''));
    if (msg.rate_limit && rateLimit) {
      rateLimit.textContent = 'rate limit ' + msg.rate_limit.remaining + '/' + msg.rate_limit.limit;
    }

    // Any frame that is not the last one means a run is in flight, whether or
    // not this tab was here when it started.
    setRefreshBusy(!isEnd);
    if (isEnd) {
      // The run is over and its record is written; show the durable entry.
      liveEnd();
    }
  }

  // ---------- SSE -----------------------------------------------------------
  // Every message means "re-render this item", never "add one to a count", so a
  // dropped message costs freshness and not correctness.
  function rowFor(itemId) {
    return list ? list.querySelector('[data-item-id="' + CSS.escape(itemId) + '"]') : null;
  }

  // A section built here matches the server's markup, collapse control included,
  // and starts in whatever state this browser last left that group in.
  function chevron() {
    const chev = list && list.querySelector('.grp .chev');
    return chev ? chev.innerHTML : '';
  }

  function groupSection(info) {
    let section = list.querySelector('.grp[data-group-key="' + CSS.escape(info.key) + '"]');
    if (section) return section;
    section = document.createElement('section');
    section.className = 'grp';
    section.dataset.groupKey = info.key;
    section.dataset.groupSort = info.sort;
    const header = document.createElement('button');
    header.className = 'group';
    header.type = 'button';
    header.setAttribute('data-group-toggle', '');
    header.dataset.collapseKey = collapseKeyFor(info.key);
    header.innerHTML =
      '<span class="chev">' + chevron() + '</span>' +
      '<span class="label"></span><span class="count">0</span>';
    header.querySelector('.label').textContent = info.label;
    section.appendChild(header);
    const after = [...list.querySelectorAll('.grp')].find((s) => s.dataset.groupSort > info.sort);
    list.insertBefore(section, after || list.querySelector('.empty'));
    applyCollapsed(section);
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

  // The browser reconnects on its own, on a fresh subscription that knows
  // nothing of the gap. Re-read both fragments; the next frame says whether a
  // refresh is still running, so the button starts from unlocked.
  let opened = false;
  source.addEventListener('open', () => {
    if (!opened) { opened = true; return; }
    setRefreshBusy(false);
    relist();
    liveEnd();
  });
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
