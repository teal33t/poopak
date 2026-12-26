/* Poopak — 2026 UI behaviour (theme, navigation, flash, copy) */
(function () {
  'use strict';

  var root = document.documentElement;
  var THEME_KEY = 'poopak-theme';

  function getStoredTheme() {
    try { return localStorage.getItem(THEME_KEY); } catch (e) { return null; }
  }

  function setTheme(theme) {
    root.setAttribute('data-theme', theme);
    try { localStorage.setItem(THEME_KEY, theme); } catch (e) {}
  }

  var stored = getStoredTheme();
  if (stored === 'light' || stored === 'dark') root.setAttribute('data-theme', stored);

  function dismissFlash(flash) {
    if (!flash || flash.classList.contains('is-leaving')) return;
    flash.classList.add('is-leaving');
    setTimeout(function () {
      if (flash.parentNode) flash.parentNode.removeChild(flash);
    }, 220);
  }

  window.poopakToast = function (message, tone, options) {
    if (!message) return null;
    options = options || {};
    var stack = document.querySelector('.toast-stack');
    if (!stack) {
      stack = document.createElement('div');
      stack.className = 'toast-stack';
      stack.setAttribute('aria-live', 'polite');
      document.body.appendChild(stack);
    }
    var toast = document.createElement('div');
    toast.className = 'toast toast--' + (tone || 'info');
    toast.setAttribute('role', 'status');
    var msg = document.createElement('span');
    msg.className = 'toast__msg';
    msg.textContent = String(message);
    var close = document.createElement('button');
    close.type = 'button';
    close.className = 'toast__close';
    close.setAttribute('aria-label', 'Dismiss notification');
    close.textContent = '×';
    toast.appendChild(msg);
    toast.appendChild(close);
    stack.appendChild(toast);

    var timer = null;
    var duration = options.duration === undefined ? 6000 : Number(options.duration);
    function remove() {
      if (timer) clearTimeout(timer);
      toast.classList.add('is-leaving');
      setTimeout(function () {
        if (toast.parentNode) toast.parentNode.removeChild(toast);
      }, 220);
    }
    function arm() {
      if (duration > 0) timer = setTimeout(remove, duration);
    }
    close.addEventListener('click', remove);
    toast.addEventListener('mouseenter', function () { if (timer) clearTimeout(timer); });
    toast.addEventListener('mouseleave', arm);
    arm();
    return toast;
  };

  document.querySelectorAll('.flash-stack .flash').forEach(function (flash) {
    if (flash.classList.contains('flash--danger')) return;
    setTimeout(function () {
      if (document.body.contains(flash)) dismissFlash(flash);
    }, 7000);
  });

  document.addEventListener('click', function (event) {
    var themeButton = event.target.closest('[data-theme-toggle]');
    if (themeButton) {
      setTheme(root.getAttribute('data-theme') === 'dark' ? 'light' : 'dark');
      return;
    }

    var menuButton = event.target.closest('[data-menu-toggle]');
    if (menuButton) {
      var open = document.body.classList.toggle('menu-open');
      document.querySelectorAll('[data-menu-toggle]').forEach(function (el) {
        el.setAttribute('aria-expanded', open ? 'true' : 'false');
      });
      return;
    }

    if (event.target.closest('[data-menu-backdrop]')) {
      document.body.classList.remove('menu-open');
      return;
    }

    var flashClose = event.target.closest('[data-flash-close]');
    if (flashClose) {
      var flash = flashClose.closest('[data-flash]');
      if (flash) dismissFlash(flash);
      return;
    }

    var copyButton = event.target.closest('[data-copy]');
    if (copyButton) {
      var value = copyButton.getAttribute('data-copy');
      var done = function () {
        copyButton.classList.add('is-copied');
        var original = copyButton.getAttribute('aria-label');
        copyButton.setAttribute('aria-label', 'Copied');
        setTimeout(function () {
          copyButton.classList.remove('is-copied');
          if (original) copyButton.setAttribute('aria-label', original);
        }, 1400);
      };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(value).then(done).catch(function () {});
      }
      return;
    }

    var navLink = event.target.closest('.public-nav a, .side-nav a');
    if (navLink) document.body.classList.remove('menu-open');
  });

  document.addEventListener('keydown', function (event) {
    if (event.key === 'Escape') document.body.classList.remove('menu-open');
  });
})();
