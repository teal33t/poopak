/* Poopak — command palette (Ctrl/Cmd+K quick navigation) */
(function () {
  'use strict';

  var dataEl = document.getElementById('palette-data');
  if (!dataEl) return;
  var items = [];
  try {
    items = JSON.parse(dataEl.textContent || '[]');
  } catch (error) {
    return;
  }
  if (!Array.isArray(items) || !items.length) return;
  var iconsUrl = dataEl.getAttribute('data-icons-url') || '/static/icons.svg';

  var overlay = document.createElement('div');
  overlay.className = 'palette-overlay';
  overlay.hidden = true;
  overlay.innerHTML =
    '<div class="palette" role="dialog" aria-modal="true" aria-label="Command palette">' +
      '<div class="palette__search">' +
        '<svg class="icon" aria-hidden="true"><use href="' + iconsUrl + '#i-search"></use></svg>' +
        '<input class="palette__input" type="search" placeholder="Jump to a page…" aria-label="Filter pages" autocomplete="off" spellcheck="false">' +
        '<kbd>Esc</kbd>' +
      '</div>' +
      '<ul class="palette__list" role="listbox" aria-label="Pages"></ul>' +
      '<div class="palette__hint"><span><kbd>↑</kbd> <kbd>↓</kbd> navigate</span><span><kbd>Enter</kbd> open</span><span><kbd>Ctrl</kbd>/<kbd>⌘</kbd> + <kbd>K</kbd> toggle</span></div>' +
    '</div>';
  document.body.appendChild(overlay);

  var input = overlay.querySelector('.palette__input');
  var list = overlay.querySelector('.palette__list');
  var filtered = [];
  var activeIndex = 0;
  var opener = null;

  function iconSvg(name) {
    var svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('class', 'icon');
    svg.setAttribute('aria-hidden', 'true');
    var use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
    use.setAttribute('href', iconsUrl + '#i-' + (name || 'arrow-right'));
    svg.appendChild(use);
    return svg;
  }

  function render() {
    var query = (input.value || '').trim().toLowerCase();
    filtered = items.filter(function (item) {
      if (!query) return true;
      var haystack = [item.label, item.hint, item.group].join(' ').toLowerCase();
      return haystack.indexOf(query) !== -1;
    });
    if (activeIndex >= filtered.length) activeIndex = Math.max(0, filtered.length - 1);
    list.textContent = '';
    if (!filtered.length) {
      var empty = document.createElement('li');
      empty.className = 'palette__empty';
      empty.textContent = 'No matching pages';
      list.appendChild(empty);
      return;
    }
    filtered.forEach(function (item, index) {
      var li = document.createElement('li');
      li.className = 'palette__item';
      li.setAttribute('role', 'option');
      li.setAttribute('aria-selected', index === activeIndex ? 'true' : 'false');
      li.setAttribute('data-index', String(index));
      li.appendChild(iconSvg(item.icon));
      var label = document.createElement('span');
      label.className = 'palette__item-label';
      var strong = document.createElement('strong');
      strong.textContent = item.label;
      label.appendChild(strong);
      if (item.hint) {
        var hint = document.createElement('small');
        hint.textContent = ' · ' + item.hint;
        label.appendChild(hint);
      }
      li.appendChild(label);
      if (item.group) {
        var group = document.createElement('span');
        group.className = 'palette__item-group';
        group.textContent = item.group;
        li.appendChild(group);
      }
      li.addEventListener('click', function () { go(item.url); });
      li.addEventListener('mousemove', function () {
        if (activeIndex !== index) {
          activeIndex = index;
          syncSelection();
        }
      });
      list.appendChild(li);
    });
    syncSelection();
  }

  function syncSelection() {
    var nodes = list.querySelectorAll('.palette__item');
    nodes.forEach(function (node, index) {
      var selected = index === activeIndex;
      node.setAttribute('aria-selected', selected ? 'true' : 'false');
      if (selected) node.scrollIntoView({ block: 'nearest' });
    });
  }

  function open() {
    opener = document.activeElement;
    overlay.hidden = false;
    document.body.classList.add('palette-open');
    input.value = '';
    activeIndex = 0;
    render();
    input.focus();
  }

  function close() {
    if (overlay.hidden) return;
    overlay.hidden = true;
    document.body.classList.remove('palette-open');
    if (opener && typeof opener.focus === 'function') opener.focus();
  }

  function go(url) {
    if (!url) return;
    overlay.hidden = true;
    document.body.classList.remove('palette-open');
    window.location.href = url;
  }

  function move(delta) {
    if (!filtered.length) return;
    activeIndex = (activeIndex + delta + filtered.length) % filtered.length;
    syncSelection();
  }

  input.addEventListener('input', function () {
    activeIndex = 0;
    render();
  });

  input.addEventListener('keydown', function (event) {
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      move(1);
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      move(-1);
    } else if (event.key === 'Enter') {
      event.preventDefault();
      if (filtered[activeIndex]) go(filtered[activeIndex].url);
    } else if (event.key === 'Escape') {
      event.preventDefault();
      close();
    }
  });

  overlay.addEventListener('mousedown', function (event) {
    if (event.target === overlay) close();
  });

  document.addEventListener('keydown', function (event) {
    var key = (event.key || '').toLowerCase();
    if ((event.metaKey || event.ctrlKey) && key === 'k') {
      event.preventDefault();
      if (overlay.hidden) open(); else close();
    } else if (key === 'escape' && !overlay.hidden) {
      event.preventDefault();
      close();
    }
  });

  document.addEventListener('click', function (event) {
    var button = event.target.closest('[data-palette-open]');
    if (button) {
      event.preventDefault();
      open();
    }
  });
})();
