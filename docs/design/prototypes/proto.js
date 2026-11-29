/* Shared bits for the Review Sheet design prototypes: sample data, project colours, generated icons. */
(function () {
  function hash(s) { var h = 2166136261; for (var i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 16777619); } return h >>> 0; }
  function hsl(h, s, l) { return 'hsl(' + h + ' ' + s + '% ' + l + '%)'; }
  var HUES = { 'review-sheet': 30, 'core-context': 210, 'micro': 150, 'gym': 330 };
  function hue(project) { return HUES[project] != null ? HUES[project] : (hash(project) % 12) * 30; }
  function colour(project) { return hsl(hue(project), 50, 36); }
  function tint(project) { return hsl(hue(project), 45, 94); }
  function soft(project) { return hsl(hue(project), 40, 85); }

  /* A small symmetric pattern made from a name, so threads differ by shape as well as colour. */
  function icon(name, project, size) {
    var h = hash(name), cells = '', c = colour(project), n = 5, u = 100 / n;
    for (var y = 0; y < n; y++) for (var x = 0; x < 3; x++) {
      if ((h >> (y * 3 + x)) & 1) {
        cells += '<rect x="' + x * u + '" y="' + y * u + '" width="' + u + '" height="' + u + '"/>';
        if (x < 2) cells += '<rect x="' + (n - 1 - x) * u + '" y="' + y * u + '" width="' + u + '" height="' + u + '"/>';
      }
    }
    return '<svg class="icon" width="' + (size || 36) + '" height="' + (size || 36) + '" viewBox="-14 -14 128 128" aria-hidden="true">' +
      '<rect x="-14" y="-14" width="128" height="128" rx="30" fill="' + tint(project) + '"/><g fill="' + c + '">' + cells + '</g></svg>';
  }

  var data = {
    projects: [
      { id: 'review-sheet', name: 'Review Sheet' },
      { id: 'core-context', name: 'Core context' },
      { id: 'micro', name: 'Micro services' }
    ],
    threads: [
      { id: 't1', project: 'review-sheet', name: 'mobile-review-sheet', title: 'Stalls fixed, ready to prototype', state: 'waiting', cards: 4, minutes: 3, round: 17, since: '4 min ago' },
      { id: 't2', project: 'core-context', name: 'link-inbox-processing', title: 'First Instagram saves in Karakeep', state: 'working', round: 7, step: 'Copying save 31 of 144 into Karakeep',
        todos: [{ t: 'Read the saved list', s: 'done' }, { t: 'Copy three saves as a test', s: 'done' }, { t: 'Copy the other 144 overnight', s: 'doing' }, { t: 'Add photo posts', s: 'todo' }] },
      { id: 't3', project: 'micro', name: 'idea-validation-first-service', title: 'Which service to test first', state: 'waiting', cards: 6, minutes: 5, round: 3, since: '1 h ago' },
      { id: 't4', project: 'micro', name: 'packaging-first-service', title: 'Pricing page draft', state: 'idle', round: 2, step: 'Waiting for your note' },
      { id: 't5', project: 'review-sheet', name: 'demo-refresh', title: 'New demo video', state: 'paused', round: 4, since: 'paused 2 days ago' },
      { id: 't6', project: 'core-context', name: 'calendar-sync', title: 'Calendar sync', state: 'paused', round: 9, since: 'paused last week' }
    ]
  };
  data.project = function (id) { return data.projects.filter(function (p) { return p.id === id; })[0]; };

  window.proto = { colour: colour, tint: tint, soft: soft, icon: icon, data: data,
    esc: function (s) { var d = document.createElement('div'); d.textContent = s; return d.innerHTML; },
    /* Show the phone or Mac design by screen width, with a switch to look at the other. */
    layout: function () {
      var forced = new URLSearchParams(location.search).get('view');
      function apply() {
        var v = forced || (innerWidth >= 900 ? 'mac' : 'phone');
        document.documentElement.setAttribute('data-view', v);
        document.querySelectorAll('[data-switch]').forEach(function (b) { b.setAttribute('aria-pressed', b.getAttribute('data-switch') === v); });
      }
      document.addEventListener('click', function (e) {
        var b = e.target.closest('[data-switch]'); if (!b) return;
        forced = b.getAttribute('data-switch'); apply();
      });
      addEventListener('resize', apply); apply();
    }
  };
})();
