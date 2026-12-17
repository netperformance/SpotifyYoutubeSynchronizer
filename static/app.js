// Gemeinsame UI-Bausteine fuer alle Seiten: App-Leiste, Verbindungsstatus, Toasts.

const ICONS = {
  logo: '<svg viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M4 12a8 8 0 0 1 13.7-5.6L20 8.7"/><path d="M20 4v4.7h-4.7"/><path d="M20 12a8 8 0 0 1-13.7 5.6L4 15.3"/><path d="M4 20v-4.7h4.7"/></svg>',
  search: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>',
  reload: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-2.6-6.4L21 8"/><path d="M21 3v5h-5"/></svg>',
  sync: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 12a8 8 0 0 1 13.7-5.6L20 8.7"/><path d="M20 4v4.7h-4.7"/><path d="M20 12a8 8 0 0 1-13.7 5.6L4 15.3"/><path d="M4 20v-4.7h4.7"/></svg>',
  x: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M6 6l12 12M18 6 6 18"/></svg>',
  retry: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/></svg>',
};

function escapeHtml(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

// ---------- Toasts (statt alert) ----------
function toast(msg, kind = 'info', ms = 5000) {
  let box = document.querySelector('.toasts');
  if (!box) { box = document.createElement('div'); box.className = 'toasts'; document.body.appendChild(box); }
  const el = document.createElement('div');
  el.className = 'toast ' + kind;
  el.setAttribute('role', kind === 'err' ? 'alert' : 'status');
  el.innerHTML = `<span class="ic">${kind === 'ok' ? '✓' : kind === 'err' ? '!' : 'i'}</span>
    <span class="body">${escapeHtml(msg)}</span><button class="close" aria-label="Schließen">×</button>`;
  el.querySelector('.close').onclick = () => el.remove();
  box.appendChild(el);
  if (ms) setTimeout(() => el.remove(), kind === 'err' ? Math.max(ms, 9000) : ms);
}

// ---------- App-Leiste ----------
function renderAppbar(active) {
  const bar = document.createElement('header');
  bar.className = 'appbar';
  bar.innerHTML = `
    <div class="appbar-inner">
      <div class="brand"><span class="logo">${ICONS.logo}</span>Playlist Sync</div>
      <nav class="seg" aria-label="Bereiche">
        <a href="/" class="${active === 'sync' ? 'active' : ''}">Synchronisieren</a>
        <a href="/review" class="${active === 'review' ? 'active' : ''}">Fehlende Lieder <span class="count-badge hidden" id="nav-review-count"></span></a>
      </nav>
      <span class="spacer"></span>
      <div class="conn">
        <span class="chip off" id="chip-sp" title=""><span class="dot"></span><span class="lbl">Spotify</span><span class="re">· neu anmelden</span></span>
        <span class="chip off" id="chip-yt" title=""><span class="dot"></span><span class="lbl">YouTube</span><span class="re">· neu anmelden</span></span>
      </div>
      <div class="quota" title="YouTube erlaubt ca. 10.000 Einheiten pro Tag (Reset um Mitternacht Pazifikzeit). Eine Suche kostet 100, ein Hinzufügen/Entfernen 50.">
        <span>Quota</span><span class="meter"><i id="quota-fill"></i></span><span id="quota-text">–</span>
      </div>
    </div>`;
  document.body.prepend(bar);
}

function setChip(id, service, label, on) {
  const c = document.getElementById(id);
  c.className = 'chip ' + (on ? 'on' : 'off');
  c.querySelector('.lbl').textContent = on ? `${label} verbunden` : `${label} nicht verbunden`;
  c.title = on ? `Klicken, um ${label} neu anzumelden` : '';
  c.onclick = on ? () => { location.href = `/login/${service}`; } : null;
}

function setQuota(used, limit) {
  const pct = Math.min(100, Math.round((used / (limit || 10000)) * 100));
  const fill = document.getElementById('quota-fill');
  fill.style.width = pct + '%';
  fill.style.background = pct > 85 ? 'var(--err)' : pct > 60 ? 'var(--warn)' : 'var(--ok)';
  document.getElementById('quota-text').textContent =
    `${Number(used).toLocaleString('de-DE')} / ${Number(limit).toLocaleString('de-DE')}`;
}

async function fetchStatus() {
  const s = await (await fetch('/api/status')).json();
  setChip('chip-sp', 'spotify', 'Spotify', s.spotify);
  setChip('chip-yt', 'youtube', 'YouTube', s.youtube);
  setQuota(s.quota_used_today, s.quota_limit);
  return s;
}

// Meldung aus dem OAuth-Callback (?error=... / ?connected=...) als Toast zeigen
function showFlashFromUrl() {
  const q = new URLSearchParams(location.search);
  if (q.get('error')) toast(q.get('error'), 'err', 0);
  else if (q.get('connected')) toast((q.get('connected') === 'spotify' ? 'Spotify' : 'YouTube') + ' erfolgreich verbunden.', 'ok');
  if (q.has('error') || q.has('connected')) history.replaceState(null, '', location.pathname);
}

async function errorText(r, fallback) {
  try { const e = await r.json(); if (e.detail) return typeof e.detail === 'string' ? e.detail : JSON.stringify(e.detail); } catch {}
  return fallback;
}

function syncSettings() {
  try { return JSON.parse(localStorage.getItem('syncSettings')) || {}; } catch { return {}; }
}
function saveSyncSettings(patch) {
  localStorage.setItem('syncSettings', JSON.stringify({ ...syncSettings(), ...patch }));
}
