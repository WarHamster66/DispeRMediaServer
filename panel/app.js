'use strict';
const $ = (s) => document.querySelector(s);
const pages = {
  home: ['Обзор', 'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z'],
  queue: ['Загрузки', 'M12 3v12 M6 9l6 6 6-6 M4 16v5h16v-5'],
  library: ['Медиатека', 'M3 4h18v16H3z M10 8l6 4-6 4z'],
  series: ['Подписки', 'M3 6h18v14H3z M8 2l4 4 4-4 M7 11h10 M7 15h6'],
  files: ['Файлы', 'M3 5h7l2 3h9v12H3z'],
  trash: ['Корзина', 'M3 6h18 M9 3h6 M6 6l1 15h10l1-15 M10 10v7 M14 10v7'],
  logs: ['Журнал', 'M4 3h16v18H4z M8 8h8 M8 12h8 M8 16h5'],
  settings: ['Настройки', 'M3 6h5 M12 6h9 M3 18h9 M16 18h5 M8 4h4v4H8z M12 16h4v4h-4z'],
};
const labels = {
  current_time: 'Время',
  weather: 'Погода',
  uptime: 'Время работы',
  internet_speed: 'Скорость сети',
  internal_ip: 'Локальный IP',
  external_ip: 'Внешний IP',
  wifi_signal: 'Подключение',
  cpu_percent: 'Загрузка CPU',
  cpu_temperature: 'Температура CPU',
  hdd_temperature: 'Температура дисков',
  memory_percent: 'Память',
  disk_info: 'Диски',
  services: 'Службы',
  logs: 'Последние записи журнала',
  network_usage: 'Трафик',
};
let page = 'home',
  version = 0,
  token = sessionStorage.getItem('session'),
  path = '',
  section = '',
  offset = 0,
  toastTimer;
const posters = new Set();
const view = $('#view');
const escape = (s) => String(s ?? '').replace(/[<>"'&]/g, (c) => `&#${c.charCodeAt(0)};`);
const bytes = (n) =>
  n >= 2 ** 30
    ? (n / 2 ** 30).toFixed(1) + ' ГиБ'
    : n >= 2 ** 20
      ? (n / 2 ** 20).toFixed(1) + ' МиБ'
      : Math.round(n / 1024) + ' КиБ';
const btn = (action, text, kind = '') =>
  `<button class="${kind}" data-action="${escape(action)}">${escape(text)}</button>`;
const row = (title, details, actions = '') =>
  `<div class="row"><div><h3>${escape(title)}</h3><p>${escape(details)}</p></div><div class="actions">${actions}</div></div>`;
const box = (html, empty = 'Нет данных') => `<div class="box">${html || `<p>${escape(empty)}</p>`}</div>`;
function toast(message) {
  clearTimeout(toastTimer);
  $('#toast').textContent = message;
  $('#toast').hidden = false;
  toastTimer = setTimeout(() => ($('#toast').hidden = true), 4200);
}
function signedIn(ok) {
  $('#login').hidden = ok;
  $('#shell').hidden = !ok;
  if (!ok) {
    token = null;
    sessionStorage.removeItem('session');
    $('#modal').close();
    view.replaceChildren();
    version++;
    releasePosters();
  }
}
async function api(action, data = {}) {
  const r = await fetch('/api/' + action, {
    method: 'POST',
    headers: { Authorization: 'Bearer ' + (token || ''), 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
  if (r.status === 401) {
    signedIn(false);
    throw Error('Запросите новый код через /panel в Telegram.');
  }
  if (!r.ok) throw Error((await r.json().catch(() => ({}))).error || 'Сервис недоступен');
  return action === 'poster' ? r.blob() : r.json();
}
function modal(title, text) {
  $('#detail').innerHTML = `<h2>${escape(title)}</h2><p>${escape(text)}</p>`;
  $('#modal').showModal();
}
function graph(title, values, unit, color) {
  const max = Math.max(1, ...values);
  const points = values.map(
    (v, i) => `${(i * 400) / Math.max(1, values.length - 1)},${124 - (v * 106) / max}`,
  );
  if (points.length === 1) points.unshift('0,124');
  return `<article><div class="between"><h3>${title}</h3><small>${max.toFixed(1)} ${unit} · шкала</small></div>
        <svg class="graphs" viewBox="0 0 400 138" preserveAspectRatio="none" aria-label="${title}" role="img">
        <path d="M0 18H400M0 53H400M0 88H400M0 124H400" stroke="#333941" fill="none"/>
        <polygon points="0,124 ${points.join(' ')} 400,124" fill="${color}" opacity=".10"/>
        <polyline points="${points.join(' ')}" fill="none" stroke="${color}" stroke-width="2.5" vector-effect="non-scaling-stroke"/></svg>
        <small>${values.length} замеров · каждые 30 с</small></article>`;
}
async function home(refresh) {
  const data = await api(refresh ? 'check' : 'status');
  const samples = data.metrics,
    m = samples.at(-1) || {};
  const cards = [
    ['Процессор', m.cpu, '%'],
    ['Температура', m.temp, '°C'],
    ['Память', m.ram, '%'],
    ['Входящий поток', m.down == null ? null : (m.down / 2 ** 20).toFixed(1), ' МиБ/с'],
  ];
  return `<div class="stats">${cards.map(([name, v, unit]) => `<article><small>${name}</small><strong>${v == null ? '—' : escape(v) + unit}</strong></article>`).join('')}</div>
    <div class="charts">${graph(
      'Температура CPU',
      samples.filter((s) => s.temp != null).map((s) => s.temp),
      '°C',
      '#ff9b67',
    )}${graph(
      'Сетевой трафик ↓ + ↑',
      samples.map((s) => (s.down + s.up) / 2 ** 20),
      'МиБ/с',
      '#66dec0',
    )}</div>
    <h2>Службы и подключения</h2><div class="services">${data.services.map((s) => `<article><h3><i class="dot ${s.ok == null ? '' : s.ok ? 'ok' : 'bad'}"></i>${escape(s.name)}</h3><p>${escape(s.detail)}</p><small>${escape(s.at)}${s.ms != null ? ' · ' + s.ms + ' мс' : ''}</small>${s.last_fail ? `<small>Сбой · ${escape(s.last_fail)}</small>` : ''}${s.last_ok && !s.ok ? `<small>Последний успех · ${escape(s.last_ok)}</small>` : ''}</article>`).join('')}</div>`;
}
let rows = [];
async function render(refresh = false) {
  const id = ++version;
  let content = '',
    list = [];
  if (page === 'home') content = await home(refresh);
  if (page === 'queue') {
    list = await api('queue');
    const states = {
      downloading: 'Загрузка',
      stopped: 'Пауза',
      seeding: 'Раздача',
      checking: 'Проверка',
      'download pending': 'В очереди',
      'seed pending': 'Ждёт раздачи',
    };
    content = box(
      list
        .map(
          (t, i) => `<article>${row(
            t.name,
            `${states[t.status] || t.status} · ${t.pct}% из ${bytes(t.size)} · ${bytes(t.speed)}/с ${t.eta ? ' · ≈ ' + Math.ceil(t.eta / 60) + ' мин' : ''} ${t.error}`,
            (t.status === 'stopped' ? btn('resume:' + i, 'Продолжить') : btn('pause:' + i, 'Пауза')) +
              btn('list:' + i, 'Файлы') +
              btn('cancel:' + i, 'Отменить', 'danger'),
          )}
            <progress max="100" value="${Number(t.pct)}"></progress></article>`,
        )
        .join(''),
      'Очередь пуста. Добавьте торрент через Telegram.',
    );
  }
  if (page === 'series') {
    list = await api('series');
    content = box(
      list
        .map((s, i) =>
          row(
            s.title,
            `${s.paused ? 'Приостановлена' : 'Активна'} · После ${s.last}` +
              (s.report ? ` · Не найдено ${s.report.missing.length} из ${s.report.total}` : ''),
            `<select aria-label="Качество" data-sub="${i}">${['', '2160p', '1080p', '720p', 'SD'].map((q) => `<option value="${q}" ${s.quality === q ? 'selected' : ''}>${q || 'По умолчанию'}</option>`).join('')}</select>` +
              btn('inspect:' + i, 'Серии') +
              btn('toggle:' + i, s.paused ? 'Продолжить' : 'Пауза'),
          ),
        )
        .join(''),
      'Добавьте подписку через /follow в Telegram.',
    );
    const schedule = list
      .flatMap((s) =>
        (s.report?.upcoming || []).map((e) => `${e.date} · ${s.title} · S${e.season}E${e.episode}`),
      )
      .sort();
    content +=
      '<h2>Календарь LostFilm</h2>' +
      box(schedule.map((x) => row(x, '')).join(''), 'Нажмите «Серии», чтобы обновить даты анонсов.');
  }
  if (page === 'library') {
    const libs = await api('sections');
    if (!section) section = libs[0]?.key;
    if (!section) content = box('', 'Нет доступных библиотек фильмов или сериалов.');
    else {
      const data = await api('catalog', { key: section, offset });
      list = data.items;
      content = `<div class="actions toolbar">${libs.map((l) => btn('section:' + l.key, l.title, l.key === section ? 'primary' : '')).join('')}</div>
            <div class="postergrid">${list.map((x, i) => `<button class="poster" data-action="card:${i}"><img data-cover="${i}" alt=""><b>${escape(x.title)}</b><small>${escape(x.year)} ${x.rating ? ' · ★ ' + escape(x.rating) : ''}</small></button>`).join('')}</div>
            <div class="actions">${offset ? btn('prev', '← Назад') : ''}${data.total} в библиотеке${offset + 36 < data.total ? btn('next', 'Далее →') : ''}</div>`;
    }
  }
  if (page === 'files') {
    list = await api('browse', { path });
    content =
      `<div class="between toolbar"><h3>Медиа / ${escape(path)}</h3><div class="actions">${path ? btn('up', '↑ Выше') + btn('mkdir', 'Новая папка') : ''}</div></div>` +
      box(
        list
          .map((x, i) =>
            row(
              x.name,
              x.directory ? 'Папка' : bytes(x.size),
              (x.directory ? btn('open:' + i, 'Открыть') : '') +
                (path ? btn('move:' + i, 'Переместить') + btn('delete:' + i, 'В корзину', 'danger') : ''),
            ),
          )
          .join(''),
        'Здесь пока пусто',
      );
  }
  if (page === 'trash') {
    list = await api('trash');
    content = box(
      list
        .map((x, i) =>
          row(
            x.name,
            'Хранится до ' + new Date(x.until * 1000).toLocaleString('ru-RU'),
            btn('restore:' + i, 'Восстановить'),
          ),
        )
        .join(''),
      'Корзина пуста',
    );
  }
  if (page === 'logs') content = box('<pre>' + escape((await api('logs')).join('\n')) + '</pre>');
  if (page === 'settings') {
    const d = await api('settings');
    content =
      box(
        `<h2>Ежедневный отчёт в Telegram</h2><div class="between">Время отправки<input id="time" type="time" value="${escape(d.REPORT_TIME)}"></div>` +
          Object.entries(d.REPORT_SETTINGS)
            .map(
              ([k, v]) =>
                `<label class="row"><span>${escape(labels[k] || k)}</span><input type="checkbox" data-flag="${escape(k)}" ${v ? 'checked' : ''}></label>`,
            )
            .join(''),
      ) + btn('save', 'Сохранить', 'primary');
  }
  if (id !== version) return;
  rows = list;
  releasePosters();
  view.innerHTML = content;
  if (page === 'library') loadPosters(id, list);
}
function releasePosters() {
  posters.forEach((url) => URL.revokeObjectURL(url));
  posters.clear();
}
function loadPosters(id, list) {
  const images = [...document.querySelectorAll('[data-cover]')];
  async function worker() {
    while (images.length && id === version) {
      const img = images.shift();
      try {
        const thumb = list[img.dataset.cover].thumb;
        if (!thumb) continue;
        const blob = await api('poster', { thumb });
        if (id !== version) return;
        img.src = URL.createObjectURL(blob);
        posters.add(img.src);
      } catch {}
    }
  }
  for (let i = 0; i < 4; i++) worker();
}
async function action(key) {
  const [op, i] = key.split(':');
  const x = rows[i];
  if (op === 'list') {
    const files = await api('files', { hash: x.hash });
    return modal(
      x.name,
      files.map((f) => `${bytes(f.size)} · ${f.name}`).join('\n') || 'Метаданные ещё не получены',
    );
  }
  if (['pause', 'resume', 'cancel'].includes(op)) {
    if (op === 'cancel' && !confirm(`Убрать «${x.name}» из очереди? Файлы останутся на диске.`)) return;
    await api('control', { action: op, hash: x.hash });
  }
  if (op === 'toggle') await api('subscription', { key: x.key, field: 'paused', value: !x.paused });
  if (op === 'inspect') {
    const r = await api('inspect', { key: x.key });
    modal(
      x.title,
      `Не найдены по именам файлов (${r.missing.length} из ${r.total})\n${r.missing.join(', ') || 'Пропусков нет'}`,
    );
  }
  if (op === 'section') {
    section = i;
    offset = 0;
  }
  if (op === 'prev') offset -= 36;
  if (op === 'next') offset += 36;
  if (op === 'card')
    return modal(x.title, `${x.year || ''} · ★ ${x.rating || '—'}\n\n${x.summary || 'В Plex нет описания.'}`);
  if (op === 'up') path = path.split('/').slice(0, -1).join('/');
  if (op === 'open') path = [path, x.name].filter(Boolean).join('/');
  if (op === 'mkdir') {
    const name = prompt('Имя новой папки');
    if (!name) return;
    await api('file', { action: 'mkdir', path, name });
  }
  if (op === 'move') {
    const folder = prompt('Куда переместить? Укажите путь от корня медиатеки.', path);
    if (!folder) return;
    const name = prompt('Имя файла или папки', x.name);
    if (!name) return;
    await api('file', { action: 'move', path: path + '/' + x.name, name, folder });
  }
  if (op === 'delete') {
    if (!confirm(`Переместить «${x.name}» в корзину на 7 дней?`)) return;
    await api('file', { action: 'trash', path: path + '/' + x.name });
  }
  if (op === 'restore') await api('restore', { id: x.id });
  if (op === 'save') {
    const flags = Object.fromEntries(
      [...document.querySelectorAll('[data-flag]')].map((e) => [e.dataset.flag, e.checked]),
    );
    await api('settings_save', { time: $('#time').value, flags });
    toast('Настройки сохранены');
  }
  await render();
}
async function safe(task, element) {
  if (element) element.disabled = true;
  try {
    await task();
  } catch (e) {
    toast(e.message);
  } finally {
    if (element) element.disabled = false;
  }
}
function switchPage(name) {
  page = name;
  $('header h1').textContent = pages[name][0];
  window.scrollTo(0, 0);
  document
    .querySelectorAll('nav button')
    .forEach((e) => e.classList.toggle('active', e.dataset.page === name));
  view.innerHTML = '<p>Загрузка…</p>';
  safe(() =>
    render().catch((e) => {
      view.textContent = e.message;
    }),
  );
}
$('nav').innerHTML = Object.entries(pages)
  .map(
    ([key, [title, icon]]) =>
      `<button data-page="${key}"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"><path d="${icon}"/></svg>${title}</button>`,
  )
  .join('');
$('nav').onclick = (e) => {
  const nav = e.target.closest('button');
  if (nav) switchPage(nav.dataset.page);
};
view.onclick = (e) => {
  const b = e.target.closest('[data-action]');
  if (b) safe(() => action(b.dataset.action), b);
};
view.onchange = (e) => {
  if (e.target.dataset.sub != null) {
    const x = rows[e.target.dataset.sub];
    safe(async () => {
      await api('subscription', { key: x.key, field: 'quality', value: e.target.value });
      await render();
    }, e.target);
  }
};
$('#refresh').onclick = () => safe(() => render(true), $('#refresh'));
$('#close').onclick = () => $('#modal').close();
$('#auth').onsubmit = async (e) => {
  e.preventDefault();
  $('#error').textContent = '';
  const code = $('#code').value.trim();
  $('#code').value = '';
  try {
    token = (await api('login', { code })).token;
    sessionStorage.setItem('session', token);
    signedIn(true);
    switchPage('home');
  } catch (err) {
    $('#error').textContent = err.message;
  }
};
$('#logout').onclick = async () => {
  try {
    await api('logout');
  } finally {
    signedIn(false);
  }
};
if (token) {
  signedIn(true);
  switchPage('home');
}
let updating = false;
setInterval(async () => {
  if (token && !document.hidden && !updating && ['home', 'queue'].includes(page) && !$('#modal').open) {
    updating = true;
    try {
      await safe(() => render());
    } finally {
      updating = false;
    }
  }
}, 10000);
