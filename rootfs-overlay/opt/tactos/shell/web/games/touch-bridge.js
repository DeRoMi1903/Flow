/* Flow — общий слой сенсорной адаптации игр.
 *
 * Проблема, которую это решает: каждая игра показывала экранные кнопки по
 * media-запросу (pointer: coarse). На виртуальной машине, на обычном
 * мониторе с мышью и в окне браузера указатель «точный», поэтому кнопок не
 * было НИКОГДА — играть с сенсора было нечем, хотя сами кнопки в вёрстке
 * есть. Здесь решаем по-другому: управление показываем, если экран сенсорный
 * ИЛИ его ширина говорит о планшете/маленьком экране, и всегда даём
 * возможность включить его вручную.
 *
 * Также: перетаскивание по игровому полю превращается в свайпы (тетрис),
 * а слишком мелкие элементы интерфейса увеличиваются до размера, по
 * которому можно попасть пальцем.
 */
(function () {
  'use strict';

  var MIN_TOUCH = 44;                  // минимальная сторона цели, px
  var w = window;

  function isSmallScreen() {
    return Math.min(w.innerWidth, w.innerHeight) <= 700;
  }
  function hasTouchPoints() {
    return (navigator.maxTouchPoints || 0) > 0;
  }

  // Режим запоминается: включил один раз — работает во всех играх.
  var saved = null;
  try { saved = w.localStorage.getItem('flow.touchmode'); } catch (e) {}

  var forced = saved === '1' ? true : saved === '0' ? false : null;
  var auto = hasTouchPoints() || isSmallScreen();
  var enabled = forced === null ? auto : forced;

  function apply() {
    document.documentElement.classList.toggle('touch-ui', enabled);
    // старые игры ищут именно этот класс у кнопочных блоков
    document.querySelectorAll('.touch').forEach(function (b) {
      if (enabled) b.classList.add('on');
      else b.classList.remove('on');
    });
    document.querySelectorAll('.touch button, .game-btn, button').forEach(function (b) {
      var r = b.getBoundingClientRect();
      if (r.width && r.height && (r.width < MIN_TOUCH || r.height < MIN_TOUCH) && enabled) {
        b.classList.add('tap-target');
      }
    });
  }

  // Переключатель, видимый в самой игре — не нужно лезть в настройки.
  function addToggle() {
    if (document.getElementById('touch-toggle')) return;
    var b = document.createElement('button');
    b.id = 'touch-toggle';
    b.type = 'button';
    b.textContent = enabled ? 'Сенсор: вкл' : 'Сенсор: выкл';
    b.title = 'Показать или скрыть экранные кнопки управления';
    b.addEventListener('click', function (e) {
      e.preventDefault();
      enabled = !enabled;
      try { w.localStorage.setItem('flow.touchmode', enabled ? '1' : '0'); } catch (e2) {}
      b.textContent = enabled ? 'Сенсор: вкл' : 'Сенсор: выкл';
      apply();
    });
    // не мешает игре: маленькая кнопка в углу
    b.style.cssText = [
      'position:fixed', 'right:10px', 'top:10px', 'z-index:9999',
      'padding:7px 11px', 'border-radius:9px', 'font:12px system-ui,sans-serif',
      'background:rgba(20,28,40,.72)', 'color:#e8eef8',
      'border:1px solid rgba(255,255,255,.22)', 'cursor:pointer',
      'backdrop-filter:blur(8px)', '-webkit-backdrop-filter:blur(8px)'
    ].join(';');
    document.body.appendChild(b);
  }

  // Свайпы по полю — для игр, где управление стрелками (тетрис).
  function bindSwipes() {
    var start = null;
    document.addEventListener('pointerdown', function (e) {
      if (e.pointerType === 'mouse' && !enabled) return;
      if (e.target.closest('button')) return;
      start = { x: e.clientX, y: e.clientY, t: Date.now() };
    }, { passive: true });

    document.addEventListener('pointerup', function (e) {
      if (!start) return;
      var dx = e.clientX - start.x, dy = e.clientY - start.y;
      var dist = Math.max(Math.abs(dx), Math.abs(dy));
      var dt = Date.now() - start.t;
      start = null;
      if (dist < 28 || dt > 700) return;
      var key;
      if (Math.abs(dx) > Math.abs(dy)) key = dx > 0 ? 'ArrowRight' : 'ArrowLeft';
      else key = dy > 0 ? 'ArrowDown' : 'ArrowUp';
      // короткий свайп вниз — жёсткое падение (пробел)
      if (key === 'ArrowDown' && dy > 90 && dt < 260) key = ' ';
      document.dispatchEvent(new KeyboardEvent('keydown', {
        key: key, code: key === ' ' ? 'Space' : key, bubbles: true, cancelable: true
      }));
    }, { passive: true });
  }

  function css() {
    var st = document.createElement('style');
    st.textContent = [
      '.touch-ui .tap-target{ min-width:' + MIN_TOUCH + 'px !important; min-height:' +
        MIN_TOUCH + 'px !important; }',
      '.touch-ui button{ touch-action:manipulation; -webkit-tap-highlight-color:transparent; }',
      // на маленьком экране шрифт не должен быть пылинкой
      '.touch-ui{ font-size: max(14px, 1em); }',
      'html.touch-ui, html.touch-ui body{ -webkit-user-select:none; user-select:none; }',
      // canvas-игры должны заполнять окно, а не висеть в углу
      'html.touch-ui canvas{ max-width:100%; max-height:100%; }'
    ].join('\n');
    document.head.appendChild(st);
  }

  function boot() {
    css();
    addToggle();
    apply();
    bindSwipes();
    w.addEventListener('resize', apply);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
