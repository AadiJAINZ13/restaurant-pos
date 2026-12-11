/* UI-only preference. Never reads or changes account, order or payment storage. */
(function () {
  'use strict';
  const key = '3moms.ui.theme.v1';
  const valid = value => value === 'dark' || value === 'light';
  let choice = null;
  try { const saved = localStorage.getItem(key); if (valid(saved)) choice = saved; } catch (_) {}
  let media = null;
  try { media = window.matchMedia('(prefers-color-scheme: dark)'); } catch (_) {}
  let current = choice || (media && media.matches ? 'dark' : 'light');
  let control = null, button = null;
  const icons = {
    dark: '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="M20.4 14.1A8.6 8.6 0 0 1 9.9 3.6a8.7 8.7 0 1 0 10.5 10.5Z"/></svg>',
    light: '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M4.9 4.9l1.4 1.4m11.4 11.4 1.4 1.4M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>'
  };
  function paint() {
    document.documentElement.dataset.theme = current;
    document.documentElement.style.colorScheme = current;
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute('content', current === 'dark' ? '#101a15' : '#f6f7f4');
    if (button) {
      const next = current === 'dark' ? 'light' : 'dark';
      const label = next === 'dark' ? 'Dark mode' : 'Light mode';
      button.innerHTML = icons[next] + '<span class="theme-switch-label">' + label + '</span>';
      button.setAttribute('aria-label', 'Switch to ' + next + ' mode');
      button.setAttribute('aria-pressed', String(current === 'dark'));
      button.title = 'Current: ' + current + ' mode. Switch to ' + next + ' mode';
    }
  }
  function set(value) {
    if (!valid(value)) return;
    choice = current = value;
    try { localStorage.setItem(key, value); } catch (_) {}
    paint();
  }
  function mount() {
    if (!control) return;
    const account = document.querySelector('.topbar .account');
    const target = account || document.body;
    control.classList.toggle('theme-floating', !account);
    if (target && control.parentNode !== target) target.appendChild(control);
  }
  function ready() {
    control = document.getElementById('themeControl');
    button = document.getElementById('themeSwitch');
    if (!control || !button) return;
    button.addEventListener('click', () => set(current === 'dark' ? 'light' : 'dark'));
    paint(); mount();
    const root = document.getElementById('root');
    if (root && typeof MutationObserver !== 'undefined') {
      // Only full shell/login changes; live chart/card updates do not trigger this observer.
      new MutationObserver(mount).observe(root, {childList: true});
    }
  }
  const systemChanged = () => { if (!choice) { current = media && media.matches ? 'dark' : 'light'; paint(); } };
  if (media && typeof media.addEventListener === 'function') media.addEventListener('change', systemChanged);
  else if (media && typeof media.addListener === 'function') media.addListener(systemChanged);
  window.addEventListener('storage', event => {
    if (event.key !== key && event.key !== null) return;
    choice = valid(event.newValue) && event.key === key ? event.newValue : null;
    current = choice || (media && media.matches ? 'dark' : 'light');
    paint();
  });
  // Apply before the page's CSS/body paints; a preference never blocks business operations.
  paint();
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', ready, {once: true});
  else ready();
  window.HotelTheme = Object.freeze({set, current: () => current});
})();
