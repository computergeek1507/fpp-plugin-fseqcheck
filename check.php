<style>
#fseqcheck .fseqcheck-grid th, #fseqcheck .fseqcheck-grid td { vertical-align: middle; }
#fseqcheck .fseqcheck-grid td + td, #fseqcheck .fseqcheck-grid th + th { text-align: center; }
#fseqcheck .fseqcheck-wrap { overflow-wrap: anywhere; min-width: 10rem; }
</style>

<div id="fseqcheck" class="container-fluid">
  <h2>FSEQ Checker</h2>
  <p class="text-muted">Checks that every sequence in a playlist is on this player and each MultiSync remote, and has data for all of that system's output channels. Nothing is changed.</p>

  <div class="d-flex flex-wrap gap-2 align-items-center mb-3">
    <select id="fseqcheckList" class="form-select w-auto mw-100" aria-label="Playlist"></select>
    <button id="fseqcheckGo" class="buttons btn-success">Check</button>
    <button id="fseqcheckStop" class="buttons btn-danger d-none">Stop</button>
    <a id="fseqcheckCsv" class="buttons d-none" href="api/plugin/fpp-plugin-fseqcheck/results.csv">Download CSV</a>
  </div>

  <div id="fseqcheckSummary" class="fw-bold" role="status">No check yet.</div>
  <div class="progress my-2 d-none" id="fseqcheckProgress" style="height:.5rem"><div class="progress-bar" id="fseqcheckBar"></div></div>
  <ul id="fseqcheckNotes" class="text-muted small mb-3"></ul>
  <div id="fseqcheckOut"></div>
</div>

<script>
(function () {
  var API = 'api/plugin/fpp-plugin-fseqcheck/';
  var ALL = '\u0000all';   // can't be a playlist's name
  var LOOK = {
    ok:      { badge: 'text-bg-success',   word: 'OK' },
    warn:    { badge: 'text-bg-warning',   word: 'Warning' },
    error:   { badge: 'text-bg-danger',    word: 'Problem' },
    unknown: { badge: 'text-bg-secondary', word: 'Not checked' }
  };
  var ORDER = { error: 0, unknown: 1, warn: 2 };
  var timer = null;

  function byId(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
    });
  }
  function toggle(id, on) { byId(id).classList.toggle('d-none', !on); }
  function badge(status) {
    var l = LOOK[status] || LOOK.unknown;
    return '<span class="badge ' + l.badge + '">' + l.word + '</span>';
  }
  function bare(name) { return name.replace(/\.fseq$/i, ''); }
  function plural(n, one, many) { return n + ' ' + (n === 1 ? one : many); }
  function table(cls, head, rows) {
    return '<div class="table-responsive mb-4"><table class="table table-sm table-striped ' + cls + '"><thead><tr>' +
      head + '</tr></thead><tbody>' + rows + '</tbody></table></div>';
  }

  function problems(st) {
    var list = [];
    st.sequences.forEach(function (q) {
      st.systems.forEach(function (s) {
        var r = s.results[q.name];
        // A system that was never reached says so once, under Systems.
        if (r && r.status !== 'ok' && !(r.status === 'unknown' && !s.ready)) list.push({ q: q, s: s, r: r });
      });
    });
    list.sort(function (a, b) { return ORDER[a.r.status] - ORDER[b.r.status]; });
    if (!list.length) return '';
    return '<h3>Problems</h3>' + table('', '<th>Result</th><th>System</th><th>Sequence</th>',
      list.map(function (p) {
        return '<tr><td>' + badge(p.r.status) + '</td><td>' + esc(p.s.name) + '</td><td class="fseqcheck-wrap">' +
          esc(bare(p.q.name)) + '<div class="small text-muted">' + esc(p.r.problem) + '</div></td></tr>';
      }).join(''));
  }

  function systems(st) {
    return '<h3>Systems</h3>' + table('', '<th>Result</th><th>System</th><th>Output channels</th><th>Notes</th>',
      st.systems.map(function (s) {
        var host = s.address.indexOf(':') >= 0 ? '[' + s.address + ']' : s.address;
        var url = s.role === 'player' ? 'index.php' : 'http://' + host + (s.port === 80 ? '' : ':' + s.port) + '/';
        return '<tr><td>' + badge(s.status) + '</td><td><a href="' + esc(url) + '" target="_blank">' + esc(s.name) +
          '</a><div class="small text-muted">' + (s.role === 'player' ? 'This player' : esc(s.address)) + '</div></td>' +
          '<td class="fseqcheck-wrap">' + esc(s.channels || '-') + '</td><td class="fseqcheck-wrap">' +
          s.notes.map(esc).join('<br>') + '</td></tr>';
      }).join(''));
  }

  function grid(st) {
    return '<h3>All sequences</h3>' + table('fseqcheck-grid',
      '<th>Sequence</th>' + st.systems.map(function (s) { return '<th>' + esc(s.name) + '</th>'; }).join(''),
      st.sequences.map(function (q) {
        var extra = q.unused_channels ? '<div class="small text-muted">Not output by any system: ' + esc(q.unused) + '</div>' : '';
        return '<tr><td class="fseqcheck-wrap">' + esc(bare(q.name)) + extra + '</td>' + st.systems.map(function (s) {
          var r = s.results[q.name];
          return '<td' + (r && r.problem ? ' title="' + esc(r.problem) + '"' : '') + '>' + (r ? badge(r.status) : '') + '</td>';
        }).join('') + '</tr>';
      }).join(''));
  }

  function summary(st) {
    if (st.state === 'idle') return 'No check yet.';
    if (st.state === 'failed') return 'The check could not run. ' + st.message;
    if (st.state === 'running') return 'Checking ' + st.title + '\u2026 ' + (st.total ? st.done + ' of ' + st.total : '');
    var c = st.counts, bits = [];
    if (c.error) bits.push(plural(c.error, 'problem', 'problems'));
    if (c.warn) bits.push(plural(c.warn, 'warning', 'warnings'));
    if (c.unknown) bits.push(c.unknown + ' not checked');
    var what = plural(st.sequences.length, 'sequence', 'sequences') + ' on ' + plural(st.systems.length, 'system', 'systems');
    return st.title + ': ' + (st.state === 'stopped' ? 'stopped early. ' : '') +
      (bits.length ? bits.join(', ') + ' across ' + what : (st.state === 'done' ? 'no problems. ' : '') + what + ' checked') +
      (st.finished ? ' (' + new Date(st.finished * 1000).toLocaleString() + ')' : '');
  }

  function show(st) {
    var running = st.state === 'running';
    toggle('fseqcheckGo', !running);
    toggle('fseqcheckStop', running);
    toggle('fseqcheckProgress', running);
    toggle('fseqcheckCsv', st.state === 'done');
    byId('fseqcheckBar').style.width = (st.total ? Math.round(100 * st.done / st.total) : 0) + '%';
    byId('fseqcheckSummary').textContent = summary(st);
    byId('fseqcheckNotes').innerHTML = (st.notes || []).map(function (n) { return '<li>' + esc(n) + '</li>'; }).join('');
    byId('fseqcheckOut').innerHTML = (st.systems || []).length ? problems(st) + systems(st) + grid(st) : '';
    clearTimeout(timer);
    if (running) timer = setTimeout(poll, 1000);
  }

  function failed(what) {
    return function (x) {
      var msg = what + ': ' + ((x.responseJSON && x.responseJSON.message) || x.statusText);
      if ($.jGrowl) $.jGrowl(msg, { themeState: 'danger' }); else byId('fseqcheckSummary').textContent = msg;
    };
  }

  function poll() {
    $.get(API + 'status').done(show).fail(function () { clearTimeout(timer); timer = setTimeout(poll, 5000); });
  }

  byId('fseqcheckGo').addEventListener('click', function () {
    var v = byId('fseqcheckList').value;
    $.ajax({ url: API + 'check', type: 'POST', contentType: 'application/json',
             data: JSON.stringify(v === ALL ? { all: true } : { playlist: v }) })
      .done(poll).fail(failed('Check failed'));
  });
  byId('fseqcheckStop').addEventListener('click', function () { $.post(API + 'stop').done(poll).fail(failed('Stop failed')); });

  $.get('api/playlists').done(function (names) {
    var sel = byId('fseqcheckList');
    names.forEach(function (n) { sel.add(new Option(n, n)); });
    sel.add(new Option('All playlists', ALL));
  }).fail(failed('Could not load playlists'));
  poll();
})();
</script>
