// The SSE stream, the modals, and the narrow-layout measurement. No
// framework, no build step, no polling.

(() => {
  const $ = (sel, root = document) => root.querySelector(sel);
  const dashPage = $('#dash-page');
  let listWrap = $('#list-wrap');
  let list = $('#list');

  // ---------- narrow layout -------------------------------------------------
  const NARROW_AT = 720;
  function measure() {
    if (!list) return;
    list.classList.toggle('is-narrow', list.getBoundingClientRect().width < NARROW_AT);
  }
  // The wrapper a swap replaces is a new node every time; the page around it
  // is not, so that is what the observers watch.
  if (dashPage) {
    new ResizeObserver(measure).observe(document.documentElement);
    new ResizeObserver(measure).observe(dashPage);
    measure();
  }

  // ---------- collapsed groups ----------------------------------------------
  // Key includes the grouping axis, so same-named groups under different axes
  // don't collide.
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

  // A visit does not persist to the collapsed-set storage.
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

  // The bus keeps no history, so a dropped connection re-reads this fragment
  // instead of replaying.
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

  // The door sits outside the list fragment, so its count is kept by hand:
  // re-counted from the unread view whenever a read is written or taken back.
  function setDoorCount(count) {
    const door = $('#unread-door');
    if (!door) return;
    let badge = door.querySelector('.count');
    if (count > 0 && !badge) {
      badge = document.createElement('span');
      badge.className = 'count';
      door.append(' ', badge);
    }
    if (!badge) return;
    if (count > 0) badge.textContent = count;
    else badge.remove();
  }

  async function syncDoor() {
    if (!$('#unread-door')) return;
    const params = new URLSearchParams(window.location.search);
    params.delete('unread');
    params.append('unread', '1');
    const res = await fetch('/list?' + params, {
      headers: { accept: 'text/html' },
      cache: 'no-store',
    });
    if (!res.ok) return;
    const html = await res.text();
    setDoorCount(html.split('class="row is-unread"').length - 1);
  }

  document.addEventListener('click', async (event) => {
    const trigger = event.target.closest('[data-action]');
    if (!trigger) return;
    const action = trigger.dataset.action;
    const itemId = itemIdOf(trigger);

    if (action === 'dismiss') { closeModal(); return; }
    if (action === 'pick-preset') { pickPreset(trigger); return; }
    if (action === 'remove-priority') {
      await openModal(
        '/settings/priorities/confirm-remove?id=' + encodeURIComponent(trigger.dataset.priorityId)
      );
      return;
    }
    // The page's own URL carries the repository, the response rule and the
    // snapshot week, so the panel reads the same view the row was drawn in.
    if (action === 'wait-history') {
      const params = new URLSearchParams(window.location.search);
      params.set('number', trigger.dataset.pr);
      await openModal('/insights/history?' + params);
      return;
    }
    if (action === 'wait-events') { toggleActs(trigger); return; }
    if (!itemId) return;

    switch (action) {
      case 'done':
        await post('/items/done', { item_id: itemId });
        closeModal();
        syncDoor();
        break;
      case 'reactivate':
        await post('/items/reactivate', { item_id: itemId });
        closeModal();
        break;
      case 'read':
        await post('/items/read', { item_id: itemId });
        syncDoor();
        break;
      case 'keep-unread':
        await post('/items/unread', { item_id: itemId });
        closeModal();
        syncDoor();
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

  // Open, a row hands its timestamp column over to the events it lists.
  function toggleActs(button) {
    const group = button.closest('.sit');
    const list = group && group.querySelector('.evs');
    if (!list) return;
    const open = button.getAttribute('aria-expanded') === 'true';
    button.setAttribute('aria-expanded', String(!open));
    list.hidden = open;
    group.classList.toggle('open', !open);
  }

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
        // The item is added either way: add_error means its fetch fell short,
        // add_note means the row can't show here.
        input.value = '';
        if (data.add_error) renderResolved({ kind: 'error', message: data.add_error });
        else if (data.add_note) renderResolved({ kind: 'note', message: data.add_note });
        else renderResolved({ kind: 'empty' });
      } else {
        renderResolved(data);
      }
    }
  });

  document.addEventListener('click', (event) => {
    const title = event.target.closest('[data-open-item]');
    if (!title) return;
    const itemId = itemIdOf(title);
    if (!itemId) return;
    if (title.getAttribute('href') === '#') event.preventDefault();
    // Opening the item is the read; Keep unread in the modal takes it back.
    post('/items/read', { item_id: itemId }).then(syncDoor);
    openModal('/items/modal?id=' + encodeURIComponent(itemId));
  });

  // The copy button: the URL onto the clipboard, the check for a moment after.
  document.addEventListener('click', async (event) => {
    const button = event.target.closest('[data-copy]');
    if (!button) return;
    try {
      await navigator.clipboard.writeText(button.dataset.copy);
    } catch {
      return;
    }
    button.classList.add('copied');
    setTimeout(() => button.classList.remove('copied'), 1500);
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
  // A bar segment and a block are the same phase, so pointing at either lifts
  // both. Delegated, because the panel arrives as HTML long after this runs.
  // Stateless, so replacing the panel cannot leave a lift behind.
  function liftPair(index) {
    modal.querySelectorAll('[data-row]').forEach((node) => {
      node.classList.toggle('hot', node.dataset.row === index);
    });
  }
  if (modal) {
    modal.addEventListener('pointerover', (event) => {
      const node = event.target.closest('[data-row]');
      liftPair(node ? node.dataset.row : null);
    });
    modal.addEventListener('pointerleave', () => liftPair(null));
  }

  if (scrim) scrim.addEventListener('click', closeModal);
  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape') return;
    closeModal();
    // Escape is the one way out of a menu that applies nothing.
    document.querySelectorAll('details.dd.multi[open]').forEach(forget);
    closeMenus();
  });
  document.addEventListener('click', (event) => {
    if (!event.target.closest('details.dd')) closeMenus();
  }, true);

  // ---------- in-place view moves -------------------------------------------
  // A filter, a sort, a grouping, a stretch of time: each is a link the server
  // rendered, and each changes the view where it stands rather than reloading
  // the page under the pointer. The URL still carries the whole state, so every
  // one is a real link underneath and a browser with no script follows it.
  const IN_PLACE = 'a[href^="?"]';

  function plainClick(event) {
    return !(event.metaKey || event.ctrlKey || event.shiftKey || event.altKey ||
      event.button);
  }

  function searchNow() {
    return new URL(window.location.href).searchParams;
  }

  function queryHref(params) {
    const search = params.toString();
    return window.location.pathname + (search ? '?' + search : '');
  }

  // Parameter order is not state, so the same axes in another order is the same
  // view.
  function sameQuery(params) {
    const flat = (p) => [...p.entries()].map(
      ([key, value]) => key + '=' + value).sort().join('&');
    return flat(params) === flat(searchNow());
  }

  // A GET form in the filter bar carries the whole view: the axis it edits as a
  // visible field, every other axis as a hidden one. An empty field is an
  // absent axis, not an empty value.
  function formQuery(form) {
    const params = new URLSearchParams();
    for (const [name, value] of new FormData(form)) {
      if (value !== '') params.append(name, value);
    }
    return params;
  }

  // A swap replaces the controls along with the rows, so what the person was
  // holding when it landed is put back: the menu that stood open, and the field
  // being typed in with its text and its caret.
  function hold(page) {
    const open = page.querySelector('details.dd[open]');
    const openId = open ? open.id : '';
    const field = document.activeElement;
    const typing = field && field.tagName === 'INPUT' && page.contains(field)
      ? { name: field.name, value: field.value, at: field.selectionStart }
      : null;
    return () => {
      const again = openId ? document.getElementById(openId) : null;
      if (again) again.open = true;
      if (!typing) return;
      const back = page.querySelector('input[name="' + typing.name + '"]');
      if (!back) return;
      back.value = typing.value;
      back.focus();
      // A date field holds no caret, and asking one to take a selection throws.
      if (typing.at !== null) back.setSelectionRange(typing.at, typing.at);
    };
  }

  // ---------- dropdown menus ------------------------------------------------
  // Absolute positioning is clipped by the list or the modal's own scroll
  // container; pin the open menu to the viewport instead.
  const MENU_GAP = 4;
  const MENU_EDGE = 8;
  // Minimum height to leave a scrollable menu when neither side has room.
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
    if (dd.open) {
      closeMenus(dd);
      pin(dd);
      if (dd.matches('.multi')) remember(dd);
    } else {
      unpin(dd);
      if (dd.matches('.multi') && dd.dataset.dirty) commit(dd);
    }
  }, true);

  const repin = () => document.querySelectorAll('details.dd[open]').forEach(pin);
  window.addEventListener('resize', repin);
  window.addEventListener('scroll', repin, true);

  // ---------- deferred filter menus -----------------------------------------
  // A multi-value axis works the way GitHub's does: ticks accumulate in the open
  // menu and the axis is written once, when the menu closes. So a selection over
  // several values costs one move rather than one per value. Escape puts back
  // what was applied; every other way out applies. Underneath, each tick is
  // still its own link, which is what a browser with no script follows.
  const applied = new WeakMap();

  function menuValues(dd) {
    return [...dd.querySelectorAll('.menu [data-value]')];
  }

  // A value on the axis that is not one of the ticks: the Snooze axis carries
  // its waking bound this way.
  function menuFields(dd) {
    return [...dd.querySelectorAll('.menu [data-param]')];
  }

  function litValues(dd) {
    return menuValues(dd).filter((el) => el.classList.contains('on'));
  }

  // The All and Any rows tick with the set they stand for, so a menu reads the
  // same whether that set was built one value at a time or in one press.
  function markDoors(dd) {
    const lit = litValues(dd).length;
    const all = dd.querySelector('.menu [data-pick="all"]');
    const none = dd.querySelector('.menu [data-pick="none"]');
    if (all) all.classList.toggle('on', lit > 0 && lit === menuValues(dd).length);
    if (none) none.classList.toggle('on', lit === 0);
  }

  // What the server said this axis holds, kept from the moment the menu opened,
  // so Escape has something to put back.
  function remember(dd) {
    applied.set(dd, {
      on: litValues(dd).map((el) => el.dataset.value),
      fields: menuFields(dd).map((el) => el.value),
    });
    delete dd.dataset.dirty;
  }

  function forget(dd) {
    const held = applied.get(dd);
    delete dd.dataset.dirty;
    if (!held) return;
    const wanted = new Set(held.on);
    menuValues(dd).forEach(
      (el) => el.classList.toggle('on', wanted.has(el.dataset.value)));
    menuFields(dd).forEach((el, at) => { el.value = held.fields[at]; });
    markDoors(dd);
  }

  function pick(dd, entry) {
    if (entry.dataset.pick === 'all') {
      menuValues(dd).forEach((el) => el.classList.add('on'));
    } else if (entry.dataset.pick === 'none') {
      menuValues(dd).forEach((el) => el.classList.remove('on'));
      menuFields(dd).forEach((el) => { el.value = ''; });
    } else {
      entry.classList.toggle('on');
    }
    markDoors(dd);
    dd.dataset.dirty = '1';
  }

  // This axis rewritten from what stands ticked, and every other axis in the URL
  // left as it is — including one written by a move that landed while this menu
  // was open, because the URL is read now and not when the menu was drawn.
  function menuQuery(dd) {
    const axis = dd.dataset.axis;
    const params = searchNow();
    params.delete(axis);
    const lit = litValues(dd);
    if (dd.dataset.every && lit.length === menuValues(dd).length) {
      params.append(axis, dd.dataset.every);
    } else {
      lit.forEach((el) => params.append(axis, el.dataset.value));
    }
    for (const field of menuFields(dd)) {
      params.delete(field.dataset.param);
      if (field.value) params.append(field.dataset.param, field.value);
    }
    return params;
  }

  function commit(dd) {
    delete dd.dataset.dirty;
    const params = menuQuery(dd);
    if (dd.closest('#insights-page')) goInPlace(params);
    else goDash(params);
  }

  // Capture, and the click stops here: a tick is not the navigation its href
  // describes, and nothing further up should read it as one.
  document.addEventListener('click', (event) => {
    const dd = event.target.closest('details.dd.multi');
    if (!dd) return;
    const entry = event.target.closest('.menu [data-value], .menu [data-pick]');
    if (!entry || !plainClick(event)) return;
    event.preventDefault();
    event.stopPropagation();
    pick(dd, entry);
  }, true);

  // Typing a bound is a change to the axis like a tick is.
  document.addEventListener('input', (event) => {
    const dd = event.target.closest('details.dd.multi');
    if (dd && event.target.dataset.param) dd.dataset.dirty = '1';
  });

  // ---------- dashboard view moves ------------------------------------------
  // The whole view is one fragment: the filter bar and the list. The server
  // renders both from this URL, so a swap is all an in-place move has to do and
  // no control is left behind answering for an older view.
  let dashGen = 0;

  function swapDash(html) {
    const held = hold(dashPage);
    dashPage.innerHTML = html;
    listWrap = $('#list-wrap');
    list = $('#list');
    held();
    restoreCollapsed();
    revealTarget(false);
    measure();
  }

  // Two quick moves are two fetches, and they can land out of order. Only the
  // newest may write the DOM, so a slow first answer cannot bury a fast second
  // one and leave the list saying one filter and the URL another.
  async function dashRelist() {
    if (!dashPage) return;
    const gen = ++dashGen;
    const res = await fetch('/view' + window.location.search, {
      headers: { accept: 'text/html' },
      cache: 'no-store',
    });
    if (!res.ok || gen !== dashGen) return;
    const html = await res.text();
    if (gen !== dashGen) return;
    swapDash(html);
  }

  function goDash(params) {
    // The view already on screen is not a move: pressing what is already
    // pressed leaves the history where it is.
    if (sameQuery(params)) return;
    history.pushState(null, '', queryHref(params));
    dashRelist();
    // Each connection carries the filters it opened with, so the stream has to
    // be asked again under the new ones or it keeps answering for the old.
    openStream();
  }

  if (dashPage) {
    dashPage.addEventListener('click', (event) => {
      const move = event.target.closest(IN_PLACE);
      if (!move || !plainClick(event)) return;
      event.preventDefault();
      goDash(new URL(move.href, window.location.href).searchParams);
    });
    // The search box and the typed length write the same axes the links do. A
    // form inside a deferred menu has no apply of its own: Enter closes the
    // menu, and closing it is what applies.
    dashPage.addEventListener('submit', (event) => {
      const form = event.target.closest('form');
      if (!form || form.method.toLowerCase() !== 'get') return;
      event.preventDefault();
      const dd = form.closest('details.dd.multi');
      if (dd) { dd.open = false; return; }
      goDash(formQuery(form));
    });
  }

  // ---------- settings ------------------------------------------------------
  // A setting is written when I leave the field, and the section it lives in is
  // redrawn from the answer. Nothing else on the page moves, and the page never
  // reloads. The Save buttons stay in the markup for a browser without
  // scripting, which posts the same form and follows the same redirect.
  const settingsPage = $('#settings-page');

  document.addEventListener('change', (event) => {
    const select = event.target.closest('[data-submit-on-change]');
    if (select && select.form) select.form.requestSubmit();
  });

  function sectionOf(form) {
    const holder = form.closest('[data-section]');
    if (holder) return holder.dataset.section;
    // The priority remove form lives in the modal, outside every section.
    return form.dataset.section || '';
  }

  // What a landed write reads as, beside the control that carried it.
  const SAVED_MARK = '✓';

  // A control's name is not unique on its own: a radio group shares one across
  // its options, so the value tells them apart.
  const KEY_SPLIT = ' ';

  function keyOf(el) {
    if (!el || !el.name) return null;
    return el.type === 'radio' ? el.name + KEY_SPLIT + el.value : el.name;
  }

  function findByKey(root, key) {
    if (!key) return null;
    const [name, value] = key.split(KEY_SPLIT);
    const found = root.querySelectorAll('[name="' + CSS.escape(name) + '"]');
    if (value === undefined) return found[0] || null;
    for (const el of found) if (el.value === value) return el;
    return null;
  }

  // The mark is positioned in the page's own coordinates rather than laid out,
  // so it scrolls with the control it belongs to and moves nothing.
  let markTimer = null;

  // What the mark is placed after. A control usually sits inside its own
  // wording, and the mark belongs after that rather than in the middle of it.
  // One radio is not the setting either: the setting is the row of options, so
  // the mark clears the whole row. Only the options on that line count — the
  // default and bot columns are a radio group running down a table, and the
  // mark must not jump the width of one.
  function markBox(el) {
    return el.closest('label') || el;
  }

  function anchorFor(control) {
    const own = markBox(control);
    if (control.type !== 'radio' || !control.form) return own;
    const rect = own.getBoundingClientRect();
    const middle = rect.top + rect.height / 2;
    let widest = own;
    for (const peer of control.form.elements) {
      if (peer.type !== 'radio' || peer.name !== control.name) continue;
      const box = markBox(peer);
      const other = box.getBoundingClientRect();
      if (middle < other.top || middle > other.bottom) continue;
      if (other.right > widest.getBoundingClientRect().right) widest = box;
    }
    return widest;
  }

  function showMark(anchor, text, bad) {
    if (!settingsPage || !anchor) return;
    let mark = $('#settings-mark');
    if (!mark) {
      mark = document.createElement('span');
      mark.id = 'settings-mark';
      settingsPage.appendChild(mark);
    }
    const base = settingsPage.getBoundingClientRect();
    const rect = anchorFor(anchor).getBoundingClientRect();
    mark.className = 'settings-mark' + (bad ? ' bad' : ' ok');
    mark.textContent = text;
    mark.style.top = (rect.top - base.top + rect.height / 2) + 'px';
    // A refusal can be a sentence. It is pulled back inside the page rather
    // than pushing the page wider, which would be a scrollbar for a message.
    mark.style.left = '0px';
    const room = base.width - mark.offsetWidth;
    mark.style.left = Math.max(0, Math.min(rect.right - base.left + 8, room)) + 'px';
    clearTimeout(markTimer);
    // An error stands until the next write; a tick has said what it came to say.
    if (!bad) markTimer = setTimeout(() => mark.classList.add('fade'), 1400);
  }

  function sectionNode(name) {
    return settingsPage
      ? settingsPage.querySelector('[data-section="' + name + '"]')
      : null;
  }

  function applyTheme(theme) {
    if (theme) document.documentElement.dataset.theme = theme;
    else delete document.documentElement.dataset.theme;
  }

  function showNotice(text) {
    const notice = $('#notice');
    if (!notice) return;
    notice.textContent = text || '';
    notice.hidden = !text;
  }

  // Redraw one section in place, keeping the focus and the caret where they
  // ended up: a save on blur usually lands the caret in the next field, and
  // swapping the markup under it must not take it away.
  function swapSection(name, html) {
    const holder = sectionNode(name);
    if (!holder) return null;
    const active = document.activeElement;
    const inside = active && holder.contains(active) ? active : null;
    const activeKey = keyOf(inside);
    let caret = null;
    if (inside) {
      try { caret = [inside.selectionStart, inside.selectionEnd]; } catch (err) { caret = null; }
    }
    holder.outerHTML = html;
    const fresh = sectionNode(name);
    if (fresh && activeKey) {
      const again = findByKey(fresh, activeKey);
      if (again) {
        again.focus();
        if (caret && again.setSelectionRange) {
          try { again.setSelectionRange(caret[0], caret[1]); } catch (err) { /* not a text field */ }
        }
      }
    }
    return fresh;
  }

  // A press begins by blurring whatever I was editing, so the write it triggers
  // races the press itself. The write wins that race, and a redraw would take
  // the button out from under the finger already on it. So while the pointer is
  // down the redraw waits: the press lands on the markup it was aimed at, and
  // its own answer redraws the section a moment later.
  let pressing = false;
  let held = null;

  function releaseHeld() {
    pressing = false;
    const queued = held;
    held = null;
    if (queued) queued();
  }

  document.addEventListener('pointerdown', () => { pressing = true; }, true);
  // The click this press produces is dispatched before a task queued here runs,
  // so by now the press has been handled.
  document.addEventListener('pointerup', () => setTimeout(releaseHeld, 0), true);
  document.addEventListener('pointercancel', releaseHeld, true);

  function whenPressDone(apply) {
    if (!pressing) { apply(); return; }
    held = apply;
  }

  async function saveSettings(form, control, submitter) {
    const name = sectionOf(form);
    if (!name) return;
    const body = new URLSearchParams(new FormData(form));
    // A press carries its own field: this is how Remove says which row it is,
    // without that field riding along on every autosave.
    if (submitter && submitter.name) body.set(submitter.name, submitter.value);
    const key = keyOf(control);
    let data = null;
    try {
      const res = await fetch(form.action, {
        method: 'POST',
        headers: {
          'content-type': 'application/x-www-form-urlencoded',
          accept: 'application/json',
          'x-settings-section': name,
        },
        body,
      });
      data = await res.json();
    } catch (err) {
      data = null;
    }
    if (!data || typeof data.html !== 'string') {
      // The write may still have landed, so re-read rather than guess.
      window.location.reload();
      return;
    }
    applyTheme(data.theme);
    showNotice(data.notice);
    whenPressDone(() => {
      const fresh = swapSection(data.section, data.html);
      if (!fresh) return;
      const anchor = findByKey(fresh, key) || fresh.querySelector('h2, h3');
      showMark(anchor, data.error || SAVED_MARK, Boolean(data.error));
    });
  }

  async function refreshSection(name) {
    if (!sectionNode(name)) return;
    const res = await fetch('/settings/section?name=' + encodeURIComponent(name), {
      headers: { accept: 'text/html' },
      cache: 'no-store',
    });
    if (res.ok) swapSection(name, await res.text());
  }

  if (settingsPage) {
    document.addEventListener('change', (event) => {
      const control = event.target;
      const form = control.form;
      if (!form || !form.matches('[data-autosave]')) return;
      if (!settingsPage.contains(control)) return;
      saveSettings(form, control, null);
    });

    document.addEventListener('submit', (event) => {
      const form = event.target;
      if (!(form instanceof HTMLFormElement) || !sectionOf(form)) return;
      event.preventDefault();
      const submitter = event.submitter;
      const inModal = Boolean(form.closest('#modal'));
      saveSettings(form, submitter, submitter).then(() => {
        if (inModal) closeModal();
      });
    });
  }

  // ---------- add field: live resolution ------------------------------------
  const addInput = $('#add-input');
  const resolved = $('#add-resolved');

  function renderResolved(data) {
    if (!resolved) return;
    if (!data || data.kind === 'empty') { resolved.textContent = ''; return; }
    if (data.kind === 'error' || data.kind === 'note') {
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

  // ---------- insights ------------------------------------------------------
  const insightsPage = $('#insights-page');
  const insightsRepo = insightsPage ? insightsPage.dataset.repo : null;
  // The column gap of the percentile row, which its own width has to pay for.
  const STATS_GAP = 14;
  // The mounted chart, or null while this page has no weeks.
  let chart = null;
  // Whether a press is in flight, which the swapped-in button has to be told.
  let insightsBusy = false;

  // The stat block cuts over at the width where the percentile row would wrap,
  // which is what the row is wide enough for and not a fixed number: a
  // percentile more or a longer number moves that width. Every slot holds its
  // width in both layouts, so the answer cannot flap between them.
  function statsWantColumns(block) {
    const row = block.querySelector('#pctstats');
    if (!row || !row.children.length) return false;
    let need = -STATS_GAP;
    for (const part of row.children) {
      need += part.getBoundingClientRect().width + STATS_GAP;
    }
    return need > block.getBoundingClientRect().width;
  }

  function measureInsights() {
    if (!insightsPage) return;
    insightsPage.classList.toggle(
      'is-narrow', insightsPage.getBoundingClientRect().width < NARROW_AT);
    const stats = $('#insights-stats');
    if (stats) stats.classList.toggle('is-cols', statsWantColumns(stats));
  }
  if (insightsPage) {
    new ResizeObserver(measureInsights).observe(document.documentElement);
    new ResizeObserver(measureInsights).observe(insightsPage);
    measureInsights();
  }

  const RELIST_GAP = 2000;
  let lastRelist = 0;
  // Two quick moves are two fetches, and they can land out of order. Only the
  // newest may write the DOM, so a slow first answer cannot bury a fast second
  // one and leave the list saying one week and the URL another.
  let relistGen = 0;

  // The whole view is one fragment: the repository controls, the rule toggle,
  // the notices, the filters, the list, the stat block and the chart card. The
  // server renders every one of them from this URL, so a swap is all an
  // in-place move has to do and no control is left behind on an older view.
  async function insightsRelist(force) {
    if (!insightsPage) return;
    const when = Date.now();
    if (!force && when - lastRelist < RELIST_GAP) return;
    lastRelist = when;
    const gen = ++relistGen;
    const res = await fetch('/insights/list' + window.location.search, {
      headers: { accept: 'text/html' },
      cache: 'no-store',
    });
    if (!res.ok || gen !== relistGen) return;
    const html = await res.text();
    if (gen !== relistGen) return;
    const held = hold(insightsPage);
    insightsPage.innerHTML = html;
    held();
    setInsightsBusy(insightsBusy);
    measureInsights();
    mountChart();
  }

  // The button is inside the fragment, so the run it belongs to is what says
  // whether it is busy, not the markup that happened to land.
  function setInsightsBusy(busy) {
    insightsBusy = busy;
    const button = $('#insights-refresh');
    if (!button) return;
    button.disabled = busy;
    button.classList.toggle('busy', busy);
  }

  async function pressInsights(button) {
    if (button.dataset.unavailable) {
      logLine('The insights refresh is not available: no GitHub integration is wired up.', 'err');
      return;
    }
    if (button.disabled) return;
    setInsightsBusy(true);
    const res = await post('/insights/refresh', { repo: button.dataset.repo });
    const data = await res.json().catch(() => ({}));
    if (data.status === 'started') {
      logLine('Refresh of ' + button.dataset.repo + ' started.');
    } else {
      logLine(data.detail || 'That refresh could not start.', 'err');
      setInsightsBusy(false);
    }
  }

  // ---------- insights time navigation --------------------------------------
  // Only a dragged window needs building here: every other window is a chip the
  // server rendered, with its own href.
  function withRange(value) {
    const params = searchNow();
    params.delete('range');
    if (value) params.append('range', value);
    return params;
  }

  function goInPlace(params) {
    // The view already on screen is not a move: pressing the chip that is
    // already pressed leaves the history where it is.
    if (sameQuery(params)) return;
    history.pushState(null, '', queryHref(params));
    insightsRelist(true);
  }

  // Every control lives inside the fragment a swap replaces, so the listener is
  // on the page element that stays and each link carries its own target query.
  if (insightsPage) {
    insightsPage.addEventListener('click', (event) => {
      const press = event.target.closest('#insights-refresh');
      if (press) { pressInsights(press); return; }
      const pct = event.target.closest('[data-pct]');
      if (pct) { if (chart) chart.toggle(pct); return; }
      const move = event.target.closest(IN_PLACE);
      if (!move || !plainClick(event)) return;
      // A repository is the subject of this page, not an axis on it: the page
      // element names the one being drawn, so changing it is a page load.
      if (move.closest('#insights-repo-combo')) return;
      event.preventDefault();
      goInPlace(new URL(move.href, window.location.href).searchParams);
    });
    // The search box and the typed length write the same axes the links do. A
    // form inside a deferred menu has no apply of its own: Enter closes the
    // menu, and closing it is what applies.
    insightsPage.addEventListener('submit', (event) => {
      const form = event.target.closest('form');
      if (!form || form.method.toLowerCase() !== 'get') return;
      if (form.matches('#rangeform, #insights-repo-combo')) return;
      event.preventDefault();
      const dd = form.closest('details.dd.multi');
      if (dd) { dd.open = false; return; }
      goInPlace(formQuery(form));
    });
    // The date inputs write the same window a drag does. Without a script the
    // form submits `rf`/`rt` and the server reads them; with one, the window
    // changes in place like every other range move.
    insightsPage.addEventListener('submit', (event) => {
      const form = event.target.closest('#rangeform');
      if (!form) return;
      event.preventDefault();
      const from = form.querySelector('[name=rf]').value;
      const to = form.querySelector('[name=rt]').value;
      if (from && to && from <= to) goInPlace(withRange(from + '..' + to));
    });
    // The caret's menu writes the bound and nothing else; without a script the
    // form posts and the server lands back on the repository. With one, the
    // choice stays in place and the view keeps its filters.
    insightsPage.addEventListener('submit', async (event) => {
      const form = event.target.closest('#boundform');
      if (!form) return;
      event.preventDefault();
      const choice = event.submitter ? event.submitter.value : '';
      form.closest('details.dd').open = false;
      await post('/insights/bound', { repo: form.elements.repo.value, bound: choice });
      insightsRelist(true);
    });
    // The repository box: typing filters the server-rendered suggestions, and
    // the list overlays the page. The links and the form need none of this.
    function repoMenu(open) {
      const combo = $('#insights-repo-combo');
      if (!combo) return;
      const needle = combo.querySelector('input').value.trim().toLowerCase();
      let any = false;
      for (const item of combo.querySelectorAll('.menu a')) {
        const hit = !needle || item.dataset.repo.includes(needle);
        item.hidden = !hit;
        any = any || hit;
      }
      combo.classList.toggle('open', Boolean(open && any));
    }
    insightsPage.addEventListener('focusin', (event) => {
      if (event.target.id === 'insights-repo-input') repoMenu(true);
    });
    insightsPage.addEventListener('input', (event) => {
      if (event.target.id === 'insights-repo-input') repoMenu(true);
    });
    insightsPage.addEventListener('focusout', (event) => {
      const combo = event.target.closest('#insights-repo-combo');
      if (!combo) return;
      if (event.relatedTarget && combo.contains(event.relatedTarget)) return;
      combo.classList.remove('open');
    });
    insightsPage.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && event.target.id === 'insights-repo-input') {
        repoMenu(false);
      }
    });
    // Import is one gesture: picking the file is the press.
    insightsPage.addEventListener('change', (event) => {
      const form = event.target.closest('#insights-import');
      if (form && event.target.type === 'file' && event.target.files.length) {
        form.submit();
      }
    });
  }

  window.addEventListener('popstate', () => {
    if (dashPage) { dashRelist(); openStream(); }
    if (insightsPage) insightsRelist(true);
  });

  // ---------- insights chart ------------------------------------------------
  // The weekly distribution of reviewer waits, drawn with the vendored uPlot.
  // Percentile lines never cross, so vertical order matches value order.
  // y-axis is asinh: linear below a day, logarithmic above, to fit waits
  // ranging from hours to years. The URL may name a plain linear axis instead.
  const Y_LINEAR_DAYS = 1;
  const CHART_HEIGHT = 360;
  // The throughput chart below it: the same weeks, the same window, shorter.
  const FLOW_HEIGHT = 220;
  // Fixed, so the two plots' drawing areas start at the same x and a week sits
  // above its own week.
  const Y_AXIS_SIZE = 46;
  // Counts are whole PRs, so the axis must not offer halves of one.
  const COUNT_INCRS = [1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000];
  // Room to the right of the plot for the line-end labels, wide enough for the
  // longest of them ("Max open 1234"). One number for both charts, so their
  // drawing areas are the same width and a week sits above its own week.
  const LABEL_ROOM = 88;
  // Under this many pixels a drag is a click that wandered, not a window.
  const DRAG_MIN = 6;
  // 1-3-10 ladder in days; even spacing would crowd the asinh axis's linear
  // region.
  const Y_TICKS = [0, 0.25, 1, 3, 10, 30, 100, 300, 1000, 3000, 10000];

  function readWeeks() {
    const node = $('#insights-weeks');
    if (!node) return null;
    try { return JSON.parse(node.textContent); } catch (err) { return null; }
  }

  // A canvas has no stylesheet, so colours are read from CSS custom properties.
  function token(name) {
    return getComputedStyle(document.documentElement)
      .getPropertyValue(name).trim();
  }

  function mountChart() {
    if (chart) chart.destroy();
    chart = null;
    const weekData = readWeeks();
    if (!insightsPage || !weekData || !weekData.weeks.length) return;
    if (typeof uPlot === 'undefined') return;
    const ALL = weekData.weeks;
    const NOW_WEEK = ALL.length - 1;
    // The scale the server read, so the mounted axis is the one the URL names.
    const ASINH_Y = weekData.scale !== 'linear';
    const box = $('#chartbox');
    const holder = $('#insights-chart');
    const tip = $('#insights-tooltip');
    const foot = $('#chartfoot');
    const flowBox = $('#flowbox');
    const flowHolder = $('#insights-throughput');
    const flowTip = $('#insights-throughput-tooltip');
    const FONT = getComputedStyle(document.body).fontFamily;
    const ink = { muted: token('--muted'), grid: token('--border-muted') };
    const series = weekData.percentiles.map((q) => ({
      key: 'p' + q,
      q,
      colour: token('--chart-p' + q),
      on: weekData.visible.indexOf(q) >= 0,
    }));

    // The window the server read, never the query: each week says whether the
    // drawn window holds it, so one reading of the range axis decides what the
    // chips, the lines, the table and the list all show.
    const WEEKS = ALL.filter((week) => week.win);
    const LAST = WEEKS.length - 1;
    let plot = null, hoverIdx = null, dragged = false;

    // Found in the whole history, not the drawn window, so a narrowed range
    // doesn't move the baseline. The server clamps the baseline into the
    // history it sent, so a miss can only be a week that is gone.
    function baseWeek(start) {
      const found = ALL.findIndex((week) => week.start === start);
      return ALL[found < 0 ? 0 : found];
    }
    // null (not 0), so a week with nothing waiting breaks the line instead of
    // dropping to zero.
    function valueOf(week, s) {
      const value = week.p[String(s.q)];
      return typeof value === 'number' ? value : null;
    }
    function valueAt(i, s) {
      return valueOf(WEEKS[i], s);
    }
    function nowValue(s) {
      return valueOf(ALL[NOW_WEEK], s);
    }
    function lastWithValue(s) {
      for (let i = LAST; i >= 0; i--) if (valueAt(i, s) !== null) return i;
      return -1;
    }
    // Must match display.days_text: same arithmetic, same double.
    function fmtDays(v) {
      if (v < 1 / 1440) return '<1m';
      if (v < 1 / 24) return Math.round(v * 1440) + 'm';
      if (v < 1) return Math.round(v * 24) + 'h';
      if (v >= 10) return Math.round(v) + 'd';
      const tenths = Math.round(v * 10);
      const tenth = tenths % 10;
      return Math.floor(tenths / 10) + (tenth ? '.' + tenth : '') + 'd';
    }
    const visible = () => series.filter((s) => s.on);

    let cmpWeek = baseWeek(weekData.cmp);

    function replaceParams(edit) {
      const url = new URL(window.location.href);
      edit(url.searchParams);
      history.replaceState(null, '', url.pathname + (
        url.searchParams.toString() ? '?' + url.searchParams.toString() : ''));
    }

    function snapshotHref(week) {
      const url = new URL(window.location.href);
      url.searchParams.set('week', week.start);
      return url.pathname + '?' + url.searchParams.toString();
    }

    function agoLabel(week) {
      const ago = Math.round(
        (Date.parse(ALL[NOW_WEEK].start) - Date.parse(week.start)) / 6048e5);
      return ago === 0 ? 'this week' : ago + 'w ago';
    }

    // The dashed baseline, drawn on both charts, so one week reads across them.
    function drawCmpLine(u) {
      const at = WEEKS.indexOf(cmpWeek);
      if (at < 0) return;
      const dpr = window.devicePixelRatio || 1;
      const ctx = u.ctx;
      ctx.save();
      ctx.lineWidth = 1;
      ctx.strokeStyle = ink.muted;
      ctx.setLineDash([4 * dpr, 3 * dpr]);
      const cx = Math.round(u.valToPos(u.data[0][at], 'x', true)) + 0.5;
      ctx.beginPath();
      ctx.moveTo(cx, u.bbox.top);
      ctx.lineTo(cx, u.bbox.top + u.bbox.height);
      ctx.stroke();
      ctx.restore();
    }

    // One label a line, in the room the padding left to the right of the plot.
    // Labels are pushed apart so two lines ending together stay both readable.
    function drawEndLabels(u, labels) {
      if (!labels.length) return;
      const dpr = window.devicePixelRatio || 1;
      const ctx = u.ctx;
      ctx.save();
      ctx.font = '600 ' + (11 * dpr) + 'px ' + FONT;
      ctx.textAlign = 'left';
      ctx.textBaseline = 'middle';
      labels.sort((a, b) => b.y - a.y);
      const gap = 13 * dpr;
      for (let i = 1; i < labels.length; i++) {
        labels[i].y = Math.min(labels[i].y, labels[i - 1].y - gap);
      }
      const top = u.bbox.top;
      const over = top + gap / 2 - labels[labels.length - 1].y;
      const x = u.bbox.left + u.bbox.width + 6 * dpr;
      for (const label of labels) {
        ctx.fillStyle = label.colour;
        ctx.fillText(label.text, x, label.y + Math.max(0, over));
      }
      ctx.restore();
    }

    function drawMarks(u) {
      drawCmpLine(u);
      const labels = [];
      for (const s of visible()) {
        const i = lastWithValue(s);
        if (i < 0) continue;
        labels.push({
          colour: s.colour,
          text: s.key + ' ' + fmtDays(valueAt(i, s)),
          y: u.valToPos(valueAt(i, s), 'y', true),
        });
      }
      drawEndLabels(u, labels);
    }

    function hideHover() {
      tip.style.display = 'none';
    }

    function refreshCmp() {
      updateStats(hoverIdx === null ? cmpWeek : WEEKS[hoverIdx]);
      updateFoot();
    }

    function deltaSpan(s, base) {
      const now = nowValue(s), then = valueOf(base, s);
      const swatch = '<span class="sw" style="--pc:var(--chart-' + s.key + ')"></span>';
      if (now === null) return '<span>' + swatch + s.key + ' <b>—</b></span>';
      let delta = '', cls = '';
      if (then === null) {
        delta = '(new)';
      } else {
        const change = now - then;
        const up = change > 0.05, down = change < -0.05;
        cls = up ? 'up' : (down ? 'down' : '');
        delta = up || down
          ? '(' + (up ? '+' : '−') + fmtDays(Math.abs(change)) + ')'
          : '(±0d)';
      }
      return '<span>' + swatch + s.key + ' <b>' + fmtDays(now) + '</b> ' +
        '<span class="delta ' + cls + '">' + delta + '</span></span>';
    }

    // setCursor fires on every mouse frame, and the row only depends on the
    // week it names, so it is rewritten when that week changes and not before.
    let statsBase = null;

    function updateStats(base) {
      const target = $('#pctstats');
      if (!target || base === statsBase) return;
      statsBase = base;
      const parts = ['<a href="' + snapshotHref(base) + '" class="cmplabel" ' +
        'title="Open this week\'s snapshot">vs week of ' + base.label +
        ' · ' + agoLabel(base) + '</a>'];
      for (const s of series) parts.push(deltaSpan(s, base));
      target.innerHTML = parts.join('');
    }

    function updateFoot() {
      if (!foot) return;
      if (hoverIdx !== null && WEEKS[hoverIdx] !== cmpWeek) {
        foot.innerHTML = 'Previewing <span class="pin">week of ' +
          WEEKS[hoverIdx].label + '</span> as the comparison — click to set it.';
        return;
      }
      // No dashed line to name when the baseline falls outside the drawn
      // window: the deltas still compare against it, and drawMarks skips it.
      const drawn = WEEKS.indexOf(cmpWeek) >= 0;
      foot.innerHTML = 'Comparing with <span class="pin">week of ' +
        cmpWeek.label + ' · ' + agoLabel(cmpWeek) + '</span>' +
        (drawn ? '' : ' — outside this window') +
        '. Hover to preview, click to move it.';
    }

    // One tooltip, placed inside its own card and held clear of both edges.
    function placeTip(tipEl, boxEl, u, html, left) {
      tipEl.innerHTML = html;
      tipEl.style.display = 'block';
      const bounds = boxEl.getBoundingClientRect();
      const width = tipEl.getBoundingClientRect().width;
      const px = left + u.over.getBoundingClientRect().left - bounds.left;
      tipEl.style.left = Math.min(Math.max(px + 14, 0), bounds.width - width - 4) + 'px';
      tipEl.style.top = '18px';
    }

    function showAt(i, left) {
      if (!plot) return;
      const week = WEEKS[i];
      const parts = [];
      for (const s of visible()) {
        const v = valueAt(i, s);
        if (v !== null) parts.push(s.key + ' <b>' + fmtDays(v) + '</b>');
      }
      placeTip(tip, box, plot,
        '<div class="tt-date">Week of ' + week.label + '</div>' +
        '<div class="tt-line">' + (parts.join(' · ') || 'nothing waiting') + '</div>' +
        '<div class="tt-line"><b>' + week.count + '</b> PRs waiting for a reviewer</div>',
        left);
    }

    function toggle(button) {
      const s = series.find((entry) => String(entry.q) === button.dataset.pct);
      if (!s || (s.on && visible().length === 1)) return;
      s.on = !s.on;
      button.setAttribute('aria-pressed', String(s.on));
      replaceParams((params) => {
        params.delete('pct');
        const on = visible().map((entry) => entry.q);
        const isDefault = on.length === series.length;
        if (!isDefault) for (const q of on) params.append('pct', q);
      });
      plot.setSeries(series.indexOf(s) + 1, { show: s.on });
    }

    function syncChips() {
      const chips = $('#pctchips');
      if (!chips) return;
      for (const button of chips.querySelectorAll('[data-pct]')) {
        const s = series.find((entry) => String(entry.q) === button.dataset.pct);
        if (s) button.setAttribute('aria-pressed', String(s.on));
      }
    }

    // Asinh keeps a floor under the lowest line so the log region has room; a
    // linear axis starts at zero, where the eye already expects it.
    function yRange(u, min, max) {
      if (max === null || !isFinite(max) || max <= 0) return [0, 1];
      if (!ASINH_Y) return [0, max * 1.15];
      const low = min === null || !isFinite(min) ? 0 : min;
      return [low < Y_LINEAR_DAYS ? 0 : low / 1.3, max * 1.15];
    }

    // Days, on either scale.
    const dayValues = (u, splits) =>
      splits.map((v) => (v === 0 ? '0' : fmtDays(v)));

    // uPlot writes its defaults into the options object given, so each axis
    // needs its own.
    function axis(extra) {
      return Object.assign({
        stroke: ink.muted,
        font: '11px ' + FONT,
        grid: { stroke: ink.grid, width: 1 },
        ticks: { stroke: ink.grid, width: 1, size: 4 },
      }, extra);
    }
    const opts = {
      width: Math.max(320, holder.clientWidth),
      height: CHART_HEIGHT,
      padding: [12, LABEL_ROOM, 0, 0],
      // Weeks are Mondays in UTC; a local clock would name the Sunday.
      tzDate: (ts) => uPlot.tzDate(new Date(ts * 1000), 'Etc/UTC'),
      legend: { show: false },
      // Dragging across the chart picks a window; uPlot only draws the band,
      // because the window the URL names is what decides the scale.
      cursor: { y: false, drag: { x: true, y: false, setScale: false, dist: DRAG_MIN } },
      select: { show: true },
      scales: {
        y: ASINH_Y
          ? { distr: 4, asinh: Y_LINEAR_DAYS, range: yRange }
          : { range: yRange },
      },
      axes: [
        axis(),
        // The ladder is for the asinh axis alone; a linear one is evenly spaced
        // already, so the library's own ticks are the right ones.
        axis(Object.assign({ size: Y_AXIS_SIZE }, ASINH_Y ? {
          splits: (u, ai, min, max) => {
            const kept = Y_TICKS.filter((v) => v >= min && v <= max);
            return kept.length ? kept : [min, max];
          },
          filter: (u, splits) => splits,
          values: dayValues,
        } : { values: dayValues })),
      ],
      series: [{}].concat(series.map((s) => ({
        label: s.key,
        stroke: s.colour,
        width: 2,
        spanGaps: false,
        points: { show: false },
        show: s.on,
      }))),
      hooks: {
        draw: [drawMarks],
        setCursor: [(u) => {
          const at = u.cursor.idx;
          hoverIdx = at === null || at === undefined ? null : at;
          if (hoverIdx === null) hideHover(); else showAt(hoverIdx, u.cursor.left);
          refreshCmp();
        }],
      },
    };
    const data = [WEEKS.map((week) => Date.parse(week.start + 'T00:00:00Z') / 1000)]
      .concat(series.map((s) => WEEKS.map((week, i) => valueAt(i, s))));

    syncChips();
    plot = new uPlot(opts, data, holder);

    // Both plots draw the one comparison week, so a move on either redraws both.
    const plots = [plot];
    function pickWeek(at) {
      if (at === null || at === undefined) return;
      cmpWeek = WEEKS[at];
      for (const each of plots) each.redraw(false);
      refreshCmp();
      const params = searchNow();
      params.set('cmp', cmpWeek.start);
      params.set('week', cmpWeek.start);
      goInPlace(params);
    }

    // A click is one week: it becomes the baseline and the list becomes that
    // week's snapshot in the same move.
    plot.over.addEventListener('click', () => {
      if (!dragged) pickWeek(plot.cursor.idx);
    });

    // A drag is a window. Both ends fall back to the Monday of the week they
    // land in, so the window covers every week the band touched.
    function monday(value) {
      const day = new Date(value * 1000);
      day.setUTCDate(day.getUTCDate() - ((day.getUTCDay() + 6) % 7));
      return day.toISOString().slice(0, 10);
    }
    function clearBand() {
      plot.setSelect({ left: 0, top: 0, width: 0, height: 0 }, false);
    }
    plot.over.addEventListener('mousedown', (event) => {
      if (plainClick(event)) dragged = false;
    });
    function onUp() {
      const band = plot.select;
      if (!band || band.width < DRAG_MIN) {
        if (band && band.width) clearBand();
        return;
      }
      dragged = true;
      const from = monday(plot.posToVal(band.left, 'x'));
      const to = monday(plot.posToVal(band.left + band.width, 'x'));
      clearBand();
      goInPlace(withRange(from + '..' + to));
    }
    window.addEventListener('mouseup', onUp);
    // ---- throughput -------------------------------------------------------
    // The same weeks and the same window, counted rather than measured: what
    // was filed, what closed or merged, and the highest open non-draft count
    // the week held. Counts are whole numbers from zero, so this axis is
    // linear whatever scale the wait chart is mounted on.
    const flow = [
      { key: 'opened', field: 'opened', label: 'Opened' },
      { key: 'closed', field: 'closed', label: 'Closed' },
      { key: 'maxopen', field: 'maxopen', label: 'Max open' },
    ].map((s) => Object.assign(s, { colour: token('--chart-' + s.key) }));

    function countAt(i, s) {
      const value = WEEKS[i][s.field];
      return typeof value === 'number' ? value : 0;
    }

    function drawFlowMarks(u) {
      drawCmpLine(u);
      drawEndLabels(u, flow.map((s) => ({
        colour: s.colour,
        text: s.label + ' ' + countAt(LAST, s),
        y: u.valToPos(countAt(LAST, s), 'y', true),
      })));
    }

    function showFlowAt(i, left) {
      if (!flowPlot) return;
      const week = WEEKS[i];
      const parts = flow.map(
        (s) => s.label + ' <b>' + countAt(i, s) + '</b>');
      placeTip(flowTip, flowBox, flowPlot,
        '<div class="tt-date">Week of ' + week.label + '</div>' +
        '<div class="tt-line">' + parts.join(' · ') + '</div>',
        left);
    }

    let flowPlot = null;
    if (flowHolder && LAST >= 0) {
      const flowOpts = {
        width: Math.max(320, flowHolder.clientWidth),
        height: FLOW_HEIGHT,
        padding: [12, LABEL_ROOM, 0, 0],
        tzDate: (ts) => uPlot.tzDate(new Date(ts * 1000), 'Etc/UTC'),
        legend: { show: false },
        cursor: { y: false, drag: { x: false, y: false } },
        scales: {
          y: {
            range: (u, min, max) => [0, max > 0 ? max * 1.15 : 1],
          },
        },
        axes: [
          axis(),
          axis({
            size: Y_AXIS_SIZE,
            incrs: COUNT_INCRS,
            values: (u, splits) => splits.map((v) => String(v)),
          }),
        ],
        series: [{}].concat(flow.map((s) => ({
          label: s.label,
          stroke: s.colour,
          width: 2,
          points: { show: false },
        }))),
        hooks: {
          draw: [drawFlowMarks],
          setCursor: [(u) => {
            const at = u.cursor.idx;
            hoverIdx = at === null || at === undefined ? null : at;
            if (hoverIdx === null) flowTip.style.display = 'none';
            else showFlowAt(hoverIdx, u.cursor.left);
            refreshCmp();
          }],
        },
      };
      const flowData = [data[0]].concat(
        flow.map((s) => WEEKS.map((week, i) => countAt(i, s))));
      flowPlot = new uPlot(flowOpts, flowData, flowHolder);
      flowPlot.over.addEventListener('click', () => pickWeek(flowPlot.cursor.idx));
      plots.push(flowPlot);
    }

    let drawn = opts.width;
    let flowDrawn = flowPlot ? flowPlot.width : 0;
    const watcher = new ResizeObserver(() => {
      const width = Math.max(320, holder.clientWidth);
      if (width !== drawn) {
        drawn = width;
        plot.setSize({ width, height: CHART_HEIGHT });
      }
      if (!flowPlot) return;
      const flowWidth = Math.max(320, flowHolder.clientWidth);
      if (flowWidth === flowDrawn) return;
      flowDrawn = flowWidth;
      flowPlot.setSize({ width: flowWidth, height: FLOW_HEIGHT });
    });
    watcher.observe(holder);
    if (flowHolder) watcher.observe(flowHolder);
    refreshCmp();
    chart = {
      toggle,
      destroy: () => {
        window.removeEventListener('mouseup', onUp);
        watcher.disconnect();
        for (const each of plots) each.destroy();
      },
    };
  }

  // Only follow-system theme changes without a reload; repaint the canvas then.
  if (insightsPage && window.matchMedia) {
    window.matchMedia('(prefers-color-scheme: dark)')
      .addEventListener('change', () => { if (chart) mountChart(); });
  }
  mountChart();

  // ---------- refresh -------------------------------------------------------
  const refreshBtn = $('#refresh');
  const log = $('#log');
  const logBody = $('#log-body');
  const logRest = $('#log-rest');
  const logDot = log ? log.querySelector('.live-dot') : null;
  const logWhat = log ? log.querySelector('.what') : null;
  const rateLimit = $('#ratelimit');

  // ---------- rate limit ----------------------------------------------------
  // Reset time is computed locally from the stored reading; never polled from
  // GitHub.
  let rateLimitTimer = null;

  function paintRateLimit(remaining, limit, resetAt) {
    if (!rateLimit) return;
    if (rateLimitTimer) {
      clearTimeout(rateLimitTimer);
      rateLimitTimer = null;
    }
    const reset = resetAt ? new Date(resetAt) : null;
    const known = reset && !isNaN(reset);
    if (known && Date.now() >= reset.getTime()) {
      rateLimit.textContent = 'rate limit ' + count(limit) + '/' + count(limit);
      return;
    }
    let text = 'rate limit ' + count(remaining) + '/' + count(limit);
    if (known) {
      text += ' · resets ' + clockOf(resetAt);
      rateLimitTimer = setTimeout(
        () => paintRateLimit(remaining, limit, resetAt),
        Math.max(0, reset.getTime() - Date.now()) + 1000,
      );
    }
    rateLimit.textContent = text;
  }

  function count(value) {
    return Number(value).toLocaleString('en-US');
  }

  if (rateLimit && rateLimit.dataset.limit) {
    paintRateLimit(
      rateLimit.dataset.remaining,
      rateLimit.dataset.limit,
      rateLimit.dataset.resetAt || null,
    );
  }

  function panelWhat(repo) {
    if (logWhat) logWhat.textContent = repo ? 'Refresh ' + repo : 'Refresh';
  }

  // Dashboard refresh and insights press can run at once and share this panel.
  const liveScopes = new Set();
  let insightsRunRepo = null;

  function panelSubject() {
    // Both live: the page-wide refresh names the panel.
    if (liveScopes.has('dashboard')) return null;
    return liveScopes.has('insights') ? insightsRunRepo : null;
  }

  function liveMark(running, failed) {
    if (!log) return;
    log.classList.toggle('live', running);
    log.classList.toggle('failed', !running && failed);
    if (logDot) logDot.hidden = !running;
  }

  function liveStart(msg) {
    if (!log) return;
    logBody.textContent = '';
    liveMark(true, false);
    if (logRest) logRest.textContent = '· running · started ' + clockOf(msg.at);
    log.hidden = false;
  }

  // A tab that joined mid-run has no start time to show.
  function liveJoin() {
    if (!log) return;
    liveMark(true, false);
    if (logRest && !logRest.textContent) logRest.textContent = '· running';
    log.hidden = false;
  }

  function clockOf(iso) {
    const when = new Date(iso);
    return isNaN(when) ? '' : when.toTimeString().slice(0, 5);
  }

  function logLine(text, cls) {
    if (!logBody) return;
    if (log) log.hidden = false;
    const line = document.createElement('div');
    line.className = 'line' + (cls ? ' ' + cls : '');
    line.textContent = text;
    logBody.appendChild(line);
    logBody.scrollTop = logBody.scrollHeight;
  }
  if ($('#log-dismiss')) $('#log-dismiss').addEventListener('click', () => { log.hidden = true; });

  // ---------- log page ------------------------------------------------------
  // Replaces the feed with one fetch; no polling, no second SSE topic.
  const feed = $('#log-feed');

  function measureFeed() {
    if (!feed) return;
    feed.classList.toggle('is-narrow', feed.getBoundingClientRect().width < NARROW_AT);
  }
  if (feed) {
    new ResizeObserver(measureFeed).observe(document.documentElement);
    new ResizeObserver(measureFeed).observe(feed);
    measureFeed();
  }

  async function liveEnd() {
    if (!feed) return;
    if (log) log.hidden = true;
    const res = await fetch('/log/feed' + window.location.search, {
      headers: { accept: 'text/html' },
      cache: 'no-store',
    });
    if (!res.ok) return;
    feed.innerHTML = await res.text();
    measureFeed();
  }

  function setRefreshBusy(busy) {
    if (!refreshBtn) return;
    refreshBtn.disabled = busy;
    refreshBtn.classList.toggle('busy', busy);
  }

  // Only the tab that pressed the button turns the Unread door on when the run
  // finishes; a tab merely watching the same stream leaves its view alone.
  let pressedRefreshHere = false;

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
        pressedRefreshHere = true;
        logLine('Refresh started.');
      } else {
        logLine(data.detail || 'Refresh could not start.', 'err');
        setRefreshBusy(false);
      }
    });
  }

  // After the refresh I pressed: anything left unread turns the door on in
  // place. A quiet refresh, or a view already behind the door, changes nothing.
  async function autoUnread() {
    if (!dashPage) return;
    const params = new URLSearchParams(window.location.search);
    if (params.get('unread')) { syncDoor(); return; }
    params.append('unread', '1');
    const res = await fetch('/view?' + params, {
      headers: { accept: 'text/html' },
      cache: 'no-store',
    });
    if (!res.ok) return;
    const html = await res.text();
    // Nothing left unread behind the door, so nothing to turn on.
    if (!html.includes('is-unread')) return;
    history.pushState(null, '', window.location.pathname + '?' + params);
    // The door and its count are in the fragment, so the swap draws them.
    swapDash(html);
    openStream();
  }

  function onRefreshMessage(msg) {
    const isError = msg.type === 'source_error' || msg.type === 'refresh_error';
    const isDone = msg.type === 'refresh_done';
    const isEnd = isDone || msg.type === 'refresh_error';
    const insights = msg.scope === 'insights';
    const scope = insights ? 'insights' : 'dashboard';
    if (insights) insightsRunRepo = msg.repo || null;
    const joining = !isEnd && !liveScopes.has(scope);
    if (isEnd) liveScopes.delete(scope);
    else liveScopes.add(scope);
    if (joining || (isEnd && liveScopes.size === 1)) panelWhat(panelSubject());
    if (msg.type === 'refresh_started' && liveScopes.size === 1) liveStart(msg);
    else if (!isEnd) liveJoin();

    const parts = [];
    if (msg.source) parts.push(msg.source);
    parts.push(msg.detail || msg.type);
    if (msg.count !== null && msg.count !== undefined) parts.push('(' + msg.count + ')');
    logLine(parts.join(' · '), isError ? 'err' : (isDone ? 'ok' : ''));
    if (msg.rate_limit && rateLimit) {
      paintRateLimit(
        msg.rate_limit.remaining,
        msg.rate_limit.limit,
        msg.rate_limit.reset_at || null,
      );
    }

    if (insights) setInsightsBusy(!isEnd);
    else setRefreshBusy(!isEnd);
    if (!insights && isDone && pressedRefreshHere && msg.unread > 0) {
      pressedRefreshHere = false;
      autoUnread();
    } else if (!insights && isEnd) {
      pressedRefreshHere = false;
    }
    if (insights && insightsRepo && msg.repo === insightsRepo &&
        (msg.type === 'source_done' || isDone)) insightsRelist(isDone);
    if (isEnd && liveScopes.size === 0) {
      liveMark(false, isError);
      if (logRest) logRest.textContent = '';
      liveEnd();
    }
  }

  // ---------- SSE -----------------------------------------------------------
  // Every message re-renders one item; none of them increment a count. A
  // dropped message costs freshness, not correctness.
  function rowFor(itemId) {
    return list ? list.querySelector('[data-item-id="' + CSS.escape(itemId) + '"]') : null;
  }

  // Must match the server's markup, including the collapse control.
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

  // bfcache restores the page with its old, dead EventSource; reload instead
  // of resuming it.
  window.addEventListener('pageshow', (event) => {
    if (event.persisted) window.location.reload();
  });

  // Each connection carries the filters that were in the URL when it opened,
  // and the server answers "does this row still belong here" under them. A view
  // that moves in place therefore needs a new connection, not the old one.
  let source = null;

  function openStream() {
    if (source) source.close();
    const stream = new EventSource('/events' + window.location.search);
    source = stream;
    // EventSource reconnects on its own with no memory of the gap; re-read both
    // fragments and reset button state. Its own first open is that connection
    // opening, not a reconnection.
    let opened = false;
    stream.addEventListener('open', () => {
      if (!opened) { opened = true; return; }
      liveScopes.clear();
      setRefreshBusy(false);
      setInsightsBusy(false);
      relist();
      insightsRelist(true);
      liveEnd();
    });
    stream.addEventListener('item', (event) => {
      try { onItemMessage(JSON.parse(event.data)); } catch (err) { /* malformed frame */ }
    });
    stream.addEventListener('refresh', (event) => {
      try { onRefreshMessage(JSON.parse(event.data)); } catch (err) { /* malformed frame */ }
    });
    // Server sends this when it dropped a message for this connection; nothing
    // later corrects it. Settings draws no items, so only its data section can
    // have gone stale, and redrawing that keeps the page where it is.
    stream.addEventListener('stale', () => {
      if (settingsPage) { refreshSection('data'); return; }
      window.location.reload();
    });
  }

  openStream();
})();
