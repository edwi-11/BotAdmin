/* theme.js — modo claro / noche compartido por index.html (moderación) y stickers.html.
   Prioridad: elección guardada del usuario > esquema de color de Telegram > claro. */
(function () {
  var KEY = 'ceo_theme', root = document.documentElement;
  var tg = window.Telegram && window.Telegram.WebApp;
  var COLORS = { light: { header: '#2458D8', bg: '#F3F6FD' }, dark: { header: '#0E1220', bg: '#0E1220' } };

  function saved() { try { return localStorage.getItem(KEY); } catch (e) { return null; } }
  function current() {
    var s = saved();
    if (s === 'light' || s === 'dark') return s;
    return (tg && tg.colorScheme === 'dark') ? 'dark' : 'light';
  }
  function paintTg(mode) {
    if (!tg) return;
    try { tg.setHeaderColor(COLORS[mode].header); tg.setBackgroundColor(COLORS[mode].bg); } catch (e) {}
  }
  function apply(mode) {
    root.setAttribute('data-theme', mode);
    var b = document.getElementById('themeBtn');
    if (b) { b.textContent = mode === 'dark' ? '☀️' : '🌙'; b.setAttribute('aria-label', mode === 'dark' ? 'Modo claro' : 'Modo noche'); }
    paintTg(mode);
  }
  function set(mode) { try { localStorage.setItem(KEY, mode); } catch (e) {} apply(mode); }

  apply(current());   // aplica ya (evita parpadeo)

  function mount() {
    if (document.getElementById('themeBtn')) return;
    var b = document.createElement('button');
    b.id = 'themeBtn'; b.type = 'button';
    b.onclick = function () { set(root.getAttribute('data-theme') === 'dark' ? 'light' : 'dark'); };
    document.body.appendChild(b);
    apply(root.getAttribute('data-theme'));
  }
  if (document.body) mount(); else document.addEventListener('DOMContentLoaded', mount);

  // Si el usuario no eligió manualmente, seguir el tema de Telegram
  if (tg && tg.onEvent) tg.onEvent('themeChanged', function () { if (!saved()) apply(current()); });

  window.CEOTheme = { set: set, sync: function () { apply(current()); } };
})();
