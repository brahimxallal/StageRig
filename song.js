/* Songs: one clock, one chart, the Song tab and the read-only band chart. Nothing is analysed in the browser. */

// Where Live is now. The PC stamps every sample with its own clock. The fastest message of the last seconds shows
// how the two clocks differ, so a late message is placed at the right moment and never looks like a jump.
var Clock = (function() {
  var links = [], places = [], zero = 0, tempo = 120, still = 0, playing = false, heard = 0, every = 200, shown = 0;
  function keep(list, value, size) { list.push(value); if (list.length > size) list.shift(); return Math.max.apply(null, list); }
  function guess(now) { return playing ? (Math.min(now, heard + 3 * every) + zero) * tempo / 60000 : still; }
  return {
    // A clock event, or the state itself when there is no live stream. Only the event says when it was sent.
    sample: function(d) {
      var now = performance.now(), bpm = d.tempo || 120, beat = 60000 / bpm, stamped = typeof d.sent === 'number';
      var ahead = stamped ? keep(links, d.sent - now, 50) : 0;
      var place = d.song_time * beat - (stamped ? d.sent - (d.age || 0) : now);
      var was = guess(now), best = places.length ? Math.max.apply(null, places) : place;
      // Another tempo, a jump or a start begins again. A value that is only a little old does not.
      var fresh = !playing || !d.is_playing || bpm !== tempo || Math.abs(place - best) > Math.max(beat / 4, 150);
      if (fresh) places = [];
      var next = keep(places, place, 10) + ahead;
      zero = fresh || Math.abs(next - zero) > beat / 4 ? next : zero + (next - zero) * .3;
      every = stamped ? 200 : 1500;
      heard = now; tempo = bpm; playing = Boolean(d.is_playing); still = d.song_time;
      if (fresh || Math.abs(guess(now) - was) > .25) shown = guess(now);
    },
    // It never steps back by a hair.
    read: function() {
      var p = guess(performance.now());
      if (p > shown || shown - p > .25) shown = p;
      return shown;
    },
    silent: function() { return playing ? performance.now() - heard - 3 * every : 0; },
    playing: function() { return playing; },
    reset: function() { links = []; places = []; }  // A new connection, perhaps to a restarted PC.
  };
})();

var Song = (function() {
  // Chord names. The same rules as chords.py, checked against the same table.
  var FLAT = 'C Db D Eb E F Gb G Ab A Bb B'.split(' '), SIMPLE = 'C C# D Eb E F F# G Ab A Bb B'.split(' ');
  var NUM = '1 b2 2 b3 3 4 b5 5 b6 6 b7 7'.split(' '), LETTERS = 'CDEFGAB', MAJOR = [0, 2, 4, 5, 7, 9, 11];
  var STEPS = [0, 1, 1, 2, 2, 3, 3, 4, 5, 5, 6, 6], RAISED = [0, 0, 1, 1, 2, 3, 3, 4, 4, 5, 5, 6];
  var SUFFIX = {maj:'', min:'m', 7:'7', maj7:'maj7', min7:'m7', sus4:'sus4', sus2:'sus2', dim:'dim', dim7:'dim7', hdim7:'m7b5',
    aug:'aug', maj6:'6', min6:'m6', 9:'9', maj9:'maj9', min9:'m9', minmaj7:'mMaj7'};
  var TYPES = ['maj', 'min', '7', 'maj7', 'min7', 'sus4', 'sus2', 'dim', 'dim7', 'hdim7', 'aug', 'maj6', 'min6', '9', 'maj9', 'min9', 'minmaj7'];
  var PLAIN = {maj7:'', maj9:'', min9:'m7', 9:'7'};  // Clean leaves out what a player adds on his own.

  function mod(n) { return (n % 12 + 12) % 12; }
  function sign(step, height) {
    var off = mod(height - MAJOR[step] + 6) - 6;
    if (Math.abs(off) > 1 || (off === -1 && (step === 0 || step === 3)) || (off === 1 && (step === 2 || step === 6))) return null;
    return off > 0 ? '#' : off < 0 ? 'b' : '';
  }
  function note(letter, pitch) { var s = sign(letter, pitch); return s === null ? SIMPLE[mod(pitch)] : LETTERS[letter] + s; }
  function number(step, height) { var s = sign(step, height); return s === null ? NUM[mod(height)] : s + (step + 1); }
  // The major key with the same signature: its first note and the letter of that note.
  function home(tonic, mode) {
    var first = mod(tonic + (mode === 'minor' ? 3 : 0));
    return {first:first, letter:LETTERS.indexOf(FLAT[first][0])};
  }
  function degree(pitch, tonic, mode) { var h = home(tonic, mode); return note((h.letter + STEPS[mod(pitch - h.first)]) % 7, pitch); }
  function keyName(tonic, mode) { return degree(tonic, tonic, mode) + (mode === 'minor' ? 'm' : ''); }
  // Root -1 is a rest and -2 a chord nobody could make out.
  function chordName(root, bass, quality, tonic, mode, style) {
    if (root < 0) return root === -1 ? '–' : '?';
    var h = home(tonic, mode), dim = quality.indexOf('dim') >= 0, step = (dim ? RAISED : STEPS)[mod(root - h.first)];
    var up = mod(bass - root), third = (up === 6 && dim) || (up === 8 && quality === 'aug') ? 4 : STEPS[up], name, low;
    if (style === 'Nashville') {
      step = (step + (mode === 'minor' ? 2 : 0)) % 7;
      name = number(step, root - tonic);
      low = number((step + third) % 7, bass - tonic);
    } else {
      name = note((h.letter + step) % 7, root);
      low = note((LETTERS.indexOf(name[0]) + third) % 7, bass);
    }
    name += style === 'Clean' && quality in PLAIN ? PLAIN[quality] : SUFFIX[quality];
    return bass === root ? name : name + '/' + low;
  }

  var STYLES = ['Pro', 'Clean', 'Nashville'], INSTRUMENTS = [['Concert', 0], ['Bb', 2], ['Eb', 9], ['F', 7]];
  var STEMS = ['Vocals', 'Guitar', 'Keys', 'Bass', 'Drums'];
  var PHASES = {tools:'Getting Studio ready', choose:'Choose a version', finding:'Finding recording', downloading:'Downloading',
    separating:'Separating instruments', beat:'Finding downbeat', bars:'Aligning bars', paused:'Waiting for Live to stop',
    checking:'Checking the recording', copying:'Copying', prepared:'Prepared', loading:'Loading in Live', failed:''};
  var ROWS = {offline:'Offline', working:'Preparing', missing:'Not prepared', damaged:'File damaged', check:'Check edits'};
  var FIXES = {prepare:'Prepare', repair:'Repair', choose:'Choose', check:'Check'};
  var OFFERS = {full_mix:'Use full mix', enable:'Enable Studio', online:'Turn on online search', repair:'Repair Studio', space:'Try again', retry:'Try again'};

  var root = null, band = false, linked = true, now = {seq:0, active:null, next:null, live:null, studio:null}, library = null;
  var chart = null, charts = {}, view = 'list', follow = true, editing = false, edit = null, panel = '', asked = null, askTimer = null;
  var hits = null, ideas = [], typed = '', ideaTimer = null, places = null, pc = null, charts_only = false, wrong = false;
  var drawn = {}, want = 0, touched = 0, pressed = 0, said = '';
  var picked = '', naming = false, saving = 0, turned = 0, asking = false, news = null;  // Setlists, see below.
  var mine = {style:'Pro', instrument:0, capo:{}, match:false};
  try { Object.assign(mine, JSON.parse(localStorage.getItem('stagerig_reading') || '{}')); } catch (e) {}

  function id(name) { return document.getElementById(name); }
  function esc(s) { return String(s === null || s === undefined ? '' : s).replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;'); }
  function setText(name, value) { if (drawn[name] !== value) { drawn[name] = value; id(name).textContent = value; } }
  function time(s) { return s ? Math.floor(s / 60) + ':' + ('0' + Math.round(s % 60)).slice(-2) : ''; }
  function studio() { return now.studio || {}; }
  function plays() { return Clock.playing(); }

  // --- What this player reads: concert, plus his instrument, minus his capo and the keyboards' transpose. ---
  function capo() { return chart && mine.capo[chart.rendition] || 0; }
  function transpose() { return !band && mine.match && app.state.transpose || 0; }
  function shift() { return INSTRUMENTS[mine.instrument][1] - capo() - transpose(); }
  function readKey(by) { return keyName(mod(chart.tonic + by), chart.mode); }
  function pitchName(p) { return degree(mod(p + shift()), mod(chart.tonic + shift()), chart.mode); }
  function label(c) {
    if (!c) return '–';
    var by = mine.style === 'Nashville' ? 0 : shift();
    return chordName(c[2] < 0 ? c[2] : mod(c[2] + by), c[3] < 0 ? c[3] : mod(c[3] + by), c[4], mod(chart.tonic + by), chart.mode, mine.style);
  }
  function unsure(c) { return Boolean(c && c[5] & 5); }

  // --- Which chart is on the screen ---
  function shown() {
    var next = now.next;
    if (next && next.show && next.rev && (!plays() || !now.active)) return next;
    return now.active;
  }
  function fetchChart(rendition, rev) {
    var name = rendition + ' ' + rev;
    if (charts[name] !== undefined) return;
    charts[name] = null;  // Asked for.
    request((band ? '/api/band/chart' : '/api/songs/chart') + '?r=' + rendition + '&rev=' + rev).then(function(c) {
      if (!c || !c.chords) { delete charts[name]; return; }
      charts[name] = c;
      var all = Object.keys(charts);
      if (all.length > 4) delete charts[all[0]];
      pick();
    }).catch(function() { delete charts[name]; });
  }
  function pick() {
    var song = shown();
    if (!song) {
      // Live reports trouble: the last chart stays, with the sentence. Otherwise there is no song.
      if (chart && now.live && now.live.text) return paint();
      chart = null;
      if (view === 'chart' || band) go(band ? 'chart' : 'list');
      return;
    }
    if (song.coming) fetchChart(song.rendition, song.coming.rev);
    var name = song.rendition + ' ' + song.rev, c = charts[name];
    if (c) return use(c);
    fetchChart(song.rendition, song.rev);
  }
  function use(c) {
    if (chart === c) return paint();
    var fresh = !chart || chart.rendition !== c.rendition;
    chart = c;
    // A song that another phone loads never pulls the setlist away from the finger that edits it.
    if (fresh) { follow = true; asked = null; editing = false; panel = ''; return go(onSets(view) ? view : 'chart'); }
    if (root) build();
  }
  function onSets(where) { return where === 'edit' || where === 'sets'; }
  function go(where) {
    var turn = root && where !== view && (onSets(where) || onSets(view));
    view = where;
    if (!root) return;
    if (turn) { turned = performance.now(); picked = ''; naming = false; empty(); }
    if (!band) {
      id('songList').hidden = view === 'chart' && Boolean(chart);
      id('songForm').hidden = view !== 'list' && view !== 'chart' && !onSets(view);  // The other sheets have only their own buttons.
      field();
    }
    id('songChart').hidden = view !== 'chart' || !chart;
    if (id('songChart').hidden) list(); else build();
    if (turn) id('lists').scrollTop = 0;
    dock();
  }
  // The bottom row and the take bar belong to the page. They follow what the Song tab shows.
  function dock() { nextLine(); if (!band) updateTake(); }

  // --- The chart ---
  // Where each bar starts. In free timing the PC sends the bar lines.
  function barLines() {
    if (chart.lock === false && chart.map) return chart.map.map(function(row) { return row[0]; });
    var out = [];
    for (var b = chart.start; b < chart.end - .01; b += chart.bar) out.push(b);
    return out;
  }
  function barAt(beat) { var i = 0; while (i + 1 < drawn.lines.length && drawn.lines[i + 1] <= beat + .001) i++; return i; }
  function barNumber(i) { return i + 1 + Math.round(chart.start / chart.bar); }
  function chordsIn(from, to) { return chart.chords.filter(function(c) { return c[0] < to - .01 && c[1] > from + .01; }); }
  function chordHtml(c) { return '<span class="ch' + (unsure(c) ? ' maybe' : '') + '">' + esc(label(c)).replace('/', '<wbr>/') + '</span>'; }
  function build() {
    if (!chart || !root || id('songChart').hidden) return;
    drawn = {lines:barLines(), by:shift()};
    id('beats').innerHTML = new Array(chart.pulse + 1).join('<i></i>');
    setText('songTitle', chart.title);
    setText('songBpm', (Math.round(chart.bpm * 10) / 10) + ' BPM');
    setText('songKey', readKey(0));
    id('songFree').hidden = chart.lock !== false;
    var html = editing ? '<p class="note hint">Tap a bar to change its chord. Dotted chords are uncertain.</p>' : '';
    var tag = band ? 'div' : 'button';
    chart.sections.forEach(function(s) {
      html += '<h3>' + esc(s[2]) + '</h3>';
      drawn.lines.forEach(function(from, i) {
        if (from < s[0] - .01 || from >= s[1] - .01) return;
        var to = i + 1 < drawn.lines.length ? drawn.lines[i + 1] : chart.end;
        html += '<' + tag + ' class="bar" data-beat="' + from + '" id="bar' + i + '"><small>' + barNumber(i) + '</small><span class="in">' +
          chordsIn(from, to).map(chordHtml).join(' ') + '</span></' + tag + '>';
      });
    });
    id('map').innerHTML = html;
    drawPanel();
    tools();
    fit();
    paint();
  }
  // The widest chord of this song sets one size for all, so nothing moves when a chord changes.
  function fit() {
    if (!chart || !root || id('songChart').hidden) return;
    var hero = id('hero'), map = id('map'), page = id('songChart'), seen = {}, parts = {};
    chart.chords.forEach(function(c) { var l = label(c); seen[l] = 1; l.split(/(?=\/)/).forEach(function(p) { parts[p] = 1; }); });
    function widest(set, box) { box.innerHTML = Object.keys(set).map(function(l) { return '<span>' + esc(l) + '</span>'; }).join('<br>'); return box.offsetWidth / 100; }
    page.classList.remove('flow', 'big');
    var whole = widest(seen, id('probe')), larger = widest(seen, id('mapProbe')) / whole, piece = widest(parts, id('mapProbe'));
    var wide = hero.clientWidth, high = root.clientHeight, pad = 28;
    var side = matchMedia('(max-height:480px) and (min-width:520px)').matches;
    var top = Math.min(band ? 160 : 96, high * (side ? .3 : .15)), room = wide * .65 - pad;
    // Side by side only while the chord keeps 44 pixels, and not with a large text setting on a phone.
    var big = larger > 1.4, stack = room / whole < 44 || (big && wide < 480);
    hero.classList.toggle('stack', stack);
    page.classList.toggle('big', big);
    var shell = document.querySelector('.shell');
    if (shell) shell.classList.toggle('big-text', big);
    if (stack) room = wide - pad;
    var size = Math.max(44, Math.min(top, room / whole)), chord = id('nowChord');
    if (size * whole > wide - pad) size = (wide - pad) / whole;  // Never cut off.
    chord.style.fontSize = size + 'px';
    chord.style.minHeight = chord.style.lineHeight = Math.round(size * 1.1) + 'px';
    id('nextChord').style.fontSize = Math.max(20, Math.min(size * .55, (stack ? wide - pad : wide * .35 - pad) / whole)) + 'px';
    var font = map.clientWidth > 700 ? 20 : 16, cols = 4;
    while (piece * font > map.clientWidth / cols - 14) {
      if (font > 13) font--; else if (cols > 1) { cols /= 2; font = 16; } else break;
    }
    map.style.fontSize = font + 'px';
    map.className = 'map' + (cols === 2 ? ' two' : cols === 1 ? ' one' : '') + (editing ? ' editing' : '');
    // No room for two rows of bars under the chord: the whole chart scrolls and the chord stays on top.
    page.classList.toggle('flow', (panel ? id('panel') : map).clientHeight < 110 && !side);
    drawn.probe = piece;
    drawn.bar = null;
  }
  function first(rows, t) { for (var i = 0; i < rows.length; i++) if (rows[i][1] > t + .001) return i; return rows.length; }
  function trouble() {
    if (!linked || app.linkDown) return 'Reconnecting to StageRig…';
    return !app.state.connected || Clock.silent() > 900 ? 'Waiting for Live' : '';
  }
  function stateText(live) {
    var lost = trouble();
    if (lost) return lost;
    if (!live) return PHASES[now.next.phase] || '';
    if (!now.active) return '';
    if (now.active.by_hand) return 'Placed by hand';
    if (now.active.why) return {muted:'Muted in Live', soloed:'Another track is soloed', routed:'Plays to another output'}[now.active.why] || '';
    var take = band ? '' : takePhase();
    return take === 'recording' ? 'Recording' : take === 'countIn' ? 'Count-in' : plays() ? 'Playing' : 'Ready in Live';
  }
  function paint() {
    if (!root || !chart || document.hidden || id('songChart').hidden) return;
    var live = shown() !== now.next || !now.next, t = live ? Clock.read() : 0;
    var coming = live && now.active && now.active.coming;
    if (coming && t >= coming.beat) {
      var better = charts[chart.rendition + ' ' + coming.rev];
      if (better && better !== chart) { now.active.rev = coming.rev; now.active.coming = null; return use(better); }
    }
    var i = first(chart.chords, t), current = chart.chords[i] && chart.chords[i][0] <= t + .001 ? chart.chords[i] : null;
    var next = chart.chords[current ? i + 1 : i], part = chart.sections[first(chart.sections, t)];
    var after = chart.sections[first(chart.sections, t) + 1], m = barAt(t);
    var countIn = !band && takePhase() === 'countIn';
    var counting = countIn || t < chart.start, over = t >= chart.end, pulse = chart.bar / chart.pulse;
    var left = 0;
    if (counting) {
      // While a take counts in, this is the only number on the screen: beats until the first chord.
      var before = countIn ? Math.max(0, (app.countEnd - Date.now()) / 1000 * app.state.tempo / 60) : 0;
      left = Math.ceil(before + Math.max(0, chart.start - t) / pulse - .05);
    }
    var big = counting ? left > 0 ? String(left) : label(current) : over ? '–' : label(current);
    setText('nowChord', big);
    var quiet = counting && !plays() && !countIn, dotted = !counting && !over && unsure(current);
    var style = (quiet ? 'quiet' : '') + (dotted ? ' maybe' : '');
    if (drawn.style !== style) { drawn.style = style; id('nowChord').className = style; }
    setText('where', counting ? 'Count-in' : over ? 'End' : (part ? part[2] + ' / ' : '') + 'Bar ' + barNumber(m));
    setText('nextChord', next ? label(next) : '–');
    var maybe = unsure(next);
    if (drawn.maybe !== maybe) { drawn.maybe = maybe; id('nextChord').className = maybe ? 'maybe' : ''; }
    var bars = after ? Math.ceil((after[0] - t) / chart.bar - .001) : 0;
    setText('nextPart', counting && chart.sections[0] ? chart.sections[0][2] : after ? after[2] + ' in ' + bars + (bars === 1 ? ' bar' : ' bars') : '');
    var soon = Boolean(next && plays() && live && next[0] - t <= 1.5 * pulse);
    if (drawn.soon !== soon) { drawn.soon = soon; id('nextBox').classList.toggle('soon', soon); }
    var state = stateText(live), lost = Boolean(trouble());
    setText('songState', state);
    if (drawn.lost !== lost) { drawn.lost = lost; id('title').classList.toggle('trouble', lost); }
    if (part && drawn.section !== part[2] && plays()) { drawn.section = part[2]; say(part[2]); }
    var into = t < chart.start ? ((t - chart.start) % chart.bar + chart.bar) % chart.bar : t - drawn.lines[m];  // Lit in the count-in too.
    var beat = plays() && live ? Math.floor(into / pulse + .0001) % chart.pulse : -1;
    if (drawn.beat !== beat) {
      drawn.beat = beat;
      for (var k = 0; k < id('beats').children.length; k++) id('beats').children[k].className = k === beat ? 'lit' : '';
    }
    var at = t < chart.start ? -1 : m;
    if (drawn.bar !== at) {
      var old = id('bar' + drawn.bar), cell = id('bar' + at);
      if (old) { old.classList.remove('at'); old.removeAttribute('aria-current'); }
      if (cell) { cell.classList.add('at'); cell.setAttribute('aria-current', 'true'); }
      drawn.bar = at;
      if (drawn.probe && Math.abs(id('mapProbe').offsetWidth / 100 - drawn.probe) > .02) { fit(); drawn.bar = at; }  // The phone's text size changed.
      if (follow) center(cell);
    }
  }
  function center(cell) {
    var box = id('map');
    if (id('songChart').classList.contains('flow')) {
      box = id('songChart');
      if (cell) box.scrollTop = id('map').offsetTop + cell.offsetTop - id('hero').offsetHeight;
    } else if (cell) {
      var head = cell.previousElementSibling, top = cell.offsetTop;
      while (head && head.offsetTop === cell.offsetTop) head = head.previousElementSibling;
      box.scrollTop = head && head.tagName === 'H3' ? head.offsetTop : top;
    } else if (!plays()) box.scrollTop = 0;
    want = box.scrollTop;
  }
  function setFollow(on) {
    if (follow === on) return;
    follow = on;
    tools();
    if (on) center(id('bar' + drawn.bar));
  }
  function notice() {
    var box = id('liveText'), live = now.live || {}, next = now.next;
    var text = live.text || (next && next.source === 'player' && next.button && next.text) || '';
    var html = text ? '<span>' + esc(text) + '</span>' + (live.check ? '<button data-act="check">Check again</button>' : '') : '';
    box.hidden = !html;
    if (drawn.notice !== html) { drawn.notice = html; box.innerHTML = html; fit(); }
  }
  function tools() {
    if (!root || !chart) return;
    var by = shift();
    var html = '<button id="tFollow" data-act="follow" class="' + (follow ? 'quiet' : 'call') + '" aria-pressed="' + follow + '">Follow</button>' +
      '<button id="tStyle" data-act="style" aria-label="Chord names: ' + mine.style + '. Tap to change."><small>Chords</small>' + mine.style + '</button>' +
      '<button id="tShift" data-act="reading" aria-expanded="' + (panel === 'reading') + '"><small>' + (band ? 'My view' : 'Shift') + '</small>' +
      (by ? 'Play in ' + readKey(by) : band ? 'Concert' : '0') + '</button>';
    if (!band) html += '<button id="tEdit" data-act="editing" aria-pressed="' + editing + '">' + (editing ? 'Done' : 'Edit') + '</button>' +
      '<button id="tSound" data-act="sound" aria-expanded="' + (panel === 'sound') + '">Sound &amp; export</button>';
    put('tools', html);
    id('map').hidden = Boolean(panel);
    id('panel').hidden = !panel;
    id('songChart').classList.toggle('open', Boolean(panel) && !plays());
  }
  // Replaces the content only when it changed, and keeps the scroll position and the focused control.
  function put(name, html) {
    if (drawn[name + 'Html'] === html) return;
    drawn[name + 'Html'] = html;
    var box = id(name), top = box.scrollTop, had = document.activeElement;
    var key = had && box.contains(had) ? JSON.stringify(had.dataset) : null;
    box.innerHTML = html;
    box.scrollTop = top;
    if (key) Array.prototype.some.call(box.querySelectorAll('button'), function(b) {
      if (JSON.stringify(b.dataset) !== key) return false;
      b.focus({preventScroll:true});
      return true;
    });
  }
  function save() { try { localStorage.setItem('stagerig_reading', JSON.stringify(mine)); } catch (e) {} build(); }
  function open(name) { panel = panel === name ? '' : name; edit = null; drawPanel(); tools(); fit(); paint(); }

  // --- The panels: my view, sound and export, one chord, the key ---
  function choice(name, on, data, off) { return '<button ' + data + ' aria-pressed="' + on + '"' + (off ? ' disabled' : '') + '>' + name + '</button>'; }
  function group(title, columns, buttons) { return (title ? '<h3>' + title + '</h3>' : '') + '<div class="acts ' + columns + '">' + buttons + '</div>'; }
  function stepper(title, value, act) {
    return group(title, '', '<button data-act="' + act + '" data-step="-1" aria-label="Lower">−</button><output class="num">' + value +
      '</output><button data-act="' + act + '" data-step="1" aria-label="Higher">+</button>');
  }
  function drawPanel() {
    if (!root || !chart) return;
    var html = '', k;
    if (panel === 'reading') {
      html = group('Instrument', 'four', INSTRUMENTS.map(function(n, i) { return choice(n[0], i === mine.instrument, 'data-act="instrument" data-value="' + i + '"'); }).join('')) +
        stepper(band ? 'Capo for this song' : 'Shift or capo for this song', capo(), 'capo') +
        '<p class="note">Sounds in ' + readKey(0) + '. You read ' + readKey(shift()) + '.</p>';
      if (!band) html += group('', 'one', choice('Match my keyboards', mine.match, 'data-act="match"'));
    } else if (panel === 'edit') {
      var made = [0, 0, edit.root, edit.bass, edit.quality, 0], pulse = chart.bar / chart.pulse;
      html = '<div class="pick-head"><span><small>Bar ' + barNumber(barAt(edit.bar)) + ', beat ' + (Math.round((edit.from - edit.bar) / pulse) + 1) +
        '</small><b>' + esc(label(made)) + '</b></span><button data-act="cancelEdit">Cancel</button><button data-act="saveEdit" class="primary">Save</button></div>';
      var beats = '', roots = '', basses = '';
      for (k = 0; k < chart.pulse; k++) beats += choice(k + 1, Math.abs(edit.from - edit.bar - k * pulse) < .01, 'data-act="from" data-value="' + (edit.bar + k * pulse) + '"');
      for (k = 0; k < 12; k++) {
        roots += choice(pitchName(k), edit.root === k, 'data-act="root" data-value="' + k + '"');
        basses += choice(pitchName(k), edit.bass === k, 'data-act="bass" data-value="' + k + '"');
      }
      html += group('Starts on beat', 'four', beats) + group('Chord', 'six', roots) +
        group('', 'five', TYPES.map(function(q) { return choice(SUFFIX[q] || 'major', edit.quality === q, 'data-act="quality" data-value="' + q + '"'); }).join('')) +
        group('Bass note', 'six', basses) +
        group('', 'two', '<button data-act="root" data-value="-1">No chord</button><button data-act="undo">Undo my edits here</button>');
    } else if (panel === 'key') {
      ['major', 'minor'].forEach(function(mode) {
        var keys = '';
        for (var p = 0; p < 12; p++) keys += choice(keyName(p, mode), chart.tonic === p && chart.mode === mode, 'data-act="key" data-value="' + p + '" data-mode="' + mode + '"');
        html += group(mode === 'major' ? 'Sounding key, major' : 'Minor', 'six', keys);
      });
      html += group('', 'two', '<button data-act="key">Use the detected key</button><button data-act="sound">Back</button>');
    } else if (panel === 'sound') {
      var active = now.active && now.active.rendition === chart.rendition ? now.active : null;
      var muted = chart.mute || [], meter = chart.meter.join('/'), factor = chart.factor || 1;
      if (studio().stems !== false) html += group('Mute in the track', 'five', STEMS.map(function(n) {
        return choice(n, muted.indexOf(n.toLowerCase()) >= 0, 'data-act="mute" data-value="' + n.toLowerCase() + '"');
      }).join(''));
      html += stepper('Pitch of the track', (chart.shift > 0 ? '+' : '') + (chart.shift || 0), 'pitch') +
        group('Tempo', 'three', choice('Half', false, 'data-act="factor" data-value="0.5"', factor <= .5) +
          choice('Double', false, 'data-act="factor" data-value="2"', factor >= 2) +
          choice('Steady tempo', chart.lock !== false, 'data-act="lock"')) +
        group('First beat', 'two', '<button data-act="move" data-value="-1">Earlier</button><button data-act="move" data-value="1">Later</button>') +
        group('Beats in a bar', 'three', ['3/4', '4/4', '6/8'].map(function(v) { return choice(v, meter === v, 'data-act="meter" data-value="' + v + '"'); }).join('')) +
        group('', 'two', '<button data-act="keyPanel">Key: ' + readKey(0) + '</button>' +
          (chart.tier === 'fast' ? '<button data-act="refine">Refine to Pro chords</button>' : '<button data-act="recording">Recording options</button>') +
          (chart.tier === 'fast' ? '<button data-act="recording">Recording options</button>' : '') +
          choice('Metronome', Boolean(app.state.metronome), 'data-act="metronome"') +
          (active ? choice('Follow Live’s tempo', Boolean(active.follows), 'data-act="followTempo"') + '<button data-act="close">Close song</button>' : ''));
      var file = '/api/songs/file?r=' + chart.rendition + '&as=';
      html += '<h3>Export</h3><div class="acts"><a href="' + file + 'wav" download>Audio (WAV)</a><a href="' + file + 'chordpro" download>Chords (ChordPro)</a>' +
        '<a href="' + file + 'text" download>Chords (text)</a></div>';
      if (library && library.local) html += group('', 'one', '<button data-act="reveal">Reveal WAV</button>');
    }
    put('panel', html);
  }
  function pickBar(beat) {
    var c = chart.chords[first(chart.chords, beat)] || [0, 0, chart.tonic, chart.tonic, 'maj', 0];
    var tone = c[2] < 0 ? chart.tonic : c[2];
    edit = {bar:beat, from:beat, root:tone, bass:c[3] < 0 ? tone : c[3], quality:c[4]};
    panel = 'edit'; drawPanel(); tools(); fit(); id('panel').scrollTop = 0;
  }
  function closeEdit() { panel = ''; edit = null; tools(); fit(); paint(); }

  // --- Commands ---
  // twice: ask once more if no answer came. Only for a body with a tap, which the PC does not carry out again.
  function send(url, body, twice) {
    return request(url, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)}).then(function(r) {
      if (!r.ok) { notify(r.error || 'That didn’t work. Try again.'); return null; }
      if (r.home) keep(r.home);
      if (r.places) places = r.places;
      if (r.chart) charts[r.chart.rendition + ' ' + r.chart.rev] = r.chart;
      if (r.song) onNow(r.song); else list();
      return r;
    }).catch(function() {
      if (twice) return send(url, body);
      notify('Connection lost. Check the pairing window.');
      return null;
    });
  }
  function post(body) { return send('/api/songs', body); }
  function tapId() { return Math.random().toString(36).slice(2); }
  function empty() {
    typed = ''; hits = null; ideas = [];
    clearTimeout(ideaTimer);
    if (!band) id('songInput').value = '';
  }
  function load(what) {
    empty(); wrong = false;
    id('songInput').blur();
    if (plays() && now.active) go('chart'); else go('list');
    id('lists').scrollTop = 0;  // What happens to this song is at the top.
    what.do = 'load'; what.tap = tapId();
    post(what);
  }
  function change(wanted) { post({do:'change', rendition:chart.rendition, want:wanted, tap:tapId()}); }
  function correct(body) {
    body.rendition = chart.rendition; body.rev = chart.rev;
    return post(body).then(function(r) { if (r) { if (r.rev) fetchChart(chart.rendition, r.rev); pick(); } return r; });
  }
  function activate() {
    var next = now.next;
    if (next.source === 'setlist') return post({do:'load', item:next.item, tap:tapId()});
    post({do:'activate', id:next.id, agree:next.code});
  }
  function tapBar(beat) {
    if (!linked || !now.active || shown() !== now.active) return;
    var take = takePhase();
    if (take === 'recording' || take === 'countIn') return notify('Stop recording first.');
    var cell = id('bar' + barAt(beat));
    if (plays() && asked !== beat) {
      ask();
      asked = beat; cell.classList.add('asked');
      cell.dataset.was = cell.lastElementChild.innerHTML;
      cell.lastElementChild.textContent = 'Jump?';
      clearTimeout(askTimer); askTimer = setTimeout(ask, 2500);
      return;
    }
    ask();
    setFollow(true);
    post({do:'jump', rendition:chart.rendition, beat:beat});
  }
  // Takes the question "Jump?" back.
  function ask() {
    asked = null;
    var old = root && root.querySelector('.asked');
    if (old) { old.classList.remove('asked'); old.lastElementChild.innerHTML = old.dataset.was; }
  }
  var ACTS = {
    follow: function() { setFollow(true); },
    style: function() { mine.style = STYLES[(STYLES.indexOf(mine.style) + 1) % 3]; save(); },
    reading: function() { open('reading'); },
    sound: function() { open('sound'); },
    keyPanel: function() { open('key'); },
    editing: function() { editing = !editing; panel = ''; build(); },
    instrument: function(v) { mine.instrument = Number(v); save(); },
    match: function() { mine.match = !mine.match; save(); },
    capo: function(v, b) {
      var n = Math.max(-11, Math.min(11, capo() + Number(b.dataset.step)));
      if (n) mine.capo[chart.rendition] = n; else delete mine.capo[chart.rendition];
      save();
    },
    from: function(v) { edit.from = Number(v); drawPanel(); },
    root: function(v) { if (edit.bass === edit.root) edit.bass = Number(v); edit.root = Number(v); drawPanel(); },
    bass: function(v) { edit.bass = Number(v); drawPanel(); },
    quality: function(v) { edit.quality = v; drawPanel(); },
    cancelEdit: closeEdit,
    // The picker stays open until the PC has taken the chord.
    saveEdit: function() {
      correct({do:'edit', beat:edit.from, root:edit.root, bass:edit.root < 0 ? -1 : edit.bass, quality:edit.quality}).then(function(r) { if (r) closeEdit(); });
    },
    undo: function() { correct({do:'undo', beat:edit.from}).then(function(r) { if (r) closeEdit(); }); },
    key: function(v, b) {
      correct({do:'key', tonic:v === undefined ? null : Number(v), mode:b.dataset.mode || chart.mode});
      open('key');
    },
    mute: function(v) {
      var muted = (chart.mute || []).slice(), i = muted.indexOf(v);
      if (i < 0) muted.push(v); else muted.splice(i, 1);
      change({mute:muted.sort()});
    },
    pitch: function(v, b) { change({pitch:Math.max(-12, Math.min(12, (chart.shift || 0) + Number(b.dataset.step)))}); },
    factor: function(v) { change({factor:Math.max(.5, Math.min(2, (chart.factor || 1) * Number(v)))}); },
    lock: function() { change({lock:chart.lock === false}); },
    move: function(v) { change({move:Number(v)}); },
    meter: function(v) { change({meter:v.split('/').map(Number)}); },
    refine: function() { post({do:'refine', rendition:chart.rendition}); },
    recording: function() { app.recordOpen = !app.recordOpen; updateTake(); },
    metronome: function() { perform({type:'metronome', on:!app.state.metronome}).then(function() { setTimeout(drawPanel, 300); }); },
    followTempo: function() { post({do:'follow', on:!now.active.follows}).then(drawPanel); },
    close: function() { panel = ''; post({do:'close'}); },
    reveal: function(v) { send('/api/songs/pc', {do:'reveal', rendition:v || chart.rendition}); },
    // The list and its sheets
    back: function() { go('list'); },
    show: function() { go('chart'); },
    load: function(v) { load({item:v}); },
    idea: function(v) { load({text:v}); },
    wrong: function() { wrong = !wrong; list(); },
    choice: function(v) { load({text:now.next.title, choice:v}); },
    cancel: function() { post({do:'cancel', id:now.next.id}); },
    activate: activate,
    offer: function(v) {
      if (v === 'enable' || v === 'repair') return send('/api/songs/pc', {do:v});
      if (v === 'online') return send('/api/songs/pc', {do:'online', on:true});
      post({do:v === 'full_mix' ? 'full_mix' : 'retry', id:now.next.id});
    },
    check: function() { post({do:'check'}); },
    stopStage: function() { post({do:'stop_stage'}); },
    stopWork: function() { post({do:'stop_work'}); },
    prepare: function() { post({do:'prepare', set:library.set.id}); },
    stage: function() { post({do:'stage', set:library.set.id}); },
    take: function() { places = null; charts_only = false; go('take'); post({do:'take', set:library.set.id}).then(function(r) { if (r && !r.places) go('list'); }); },
    openSet: function() { places = null; go('open'); post({do:'open'}).then(function(r) { if (r && !r.places) go('list'); }); },
    chartsOnly: function(v) { charts_only = Boolean(v); list(); },
    place: function(v) { go('list'); post({do:'take', set:library.set.id, place:v, charts:charts_only}); },
    found: function(v) { go('list'); post({do:'open', found:v}); },
    // Setlists
    sets: function() { go('sets'); },
    editSet: function() { go(view === 'edit' ? 'list' : 'edit'); },
    openList: function(v) {
      if (v === library.set.id) return go('list');
      changeSet('open', {set:v}).then(function(r) { if (r && view === 'sets') go('list'); });
    },
    pickSong: function(v) {
      if (saving) return;
      if (naming) ACTS.keepName();
      picked = picked === v ? '' : v;
      list();
    },
    putSong: function(v) { changeSet('move', {item:picked, to:Number(v)}); },
    outSong: function() { changeSet('remove', {item:picked}); },
    addSong: function(v) {
      var song = (hits || library.recent).filter(function(s) { return s.id === v; })[0];
      if (hits) id('songInput').focus();
      if (song) changeSet('add', {item:v, text:song.title, artist:song.artist});
    },
    addIdea: function(v) { id('songInput').focus(); changeSet('add', {text:v}); },
    undoSet: function() { changeSet('undo', {no:library.undo.no}); },
    nameSet: function() {
      naming = true; picked = '';
      empty(); field(); list();
      var input = id('songInput');
      input.value = library.set.name;
      input.focus(); input.select();
    },
    keepName: function() { naming = false; empty(); field(); list(); },
    deleteSet: function() { changeSet('delete').then(function(r) { if (r && view === 'edit') go('sets'); }); },
    pcPanel: function() { pc = null; go('pc'); loadPc(); },
    pc: function(v) {
      var i = v.indexOf(':'), what = i < 0 ? v : v.slice(0, i), body = {do:what};
      if (what === 'online') body.on = !pc.studio.online;
      if (what === 'remove') { body.rendition = v.slice(i + 1); body.wav = true; }
      send('/api/songs/pc', body).then(loadPc);
    }
  };
  function loadPc() { request('/api/songs/pc').then(function(p) { pc = p; list(); }).catch(function() {}); }

  // --- The list, and the sheets that replace it ---
  function button(act, name, value, cls) {
    return '<button data-act="' + act + '"' + (value === undefined ? '' : ' data-value="' + esc(value) + '"') + (cls ? ' class="' + cls + '"' : '') + '>' + name + '</button>';
  }
  function row(s, nr) {
    var meta = [s.key, s.bpm ? Math.round(s.bpm) : ''].filter(Boolean).join('  '), on = now.active && now.active.title === s.title;
    var next = now.next && now.next.source === 'player' && now.next.title === s.title ? now.next : null;
    var state = next ? PHASES[next.phase] || 'Failed' : on ? 'Ready in Live' : ROWS[s.state] || '';
    var fix = s.fix && !next ? button('load', FIXES[s.fix] || 'Prepare', s.id, 'fix') : '';
    return '<div class="row' + (on ? ' on' : '') + '"><button class="pick" data-act="load" data-value="' + esc(s.id) + '"><span class="nr num">' + nr + '</span><b>' +
      esc(s.title) + '</b><small><span class="num">' + esc(meta) + '</span>' + (meta ? '  ' : '') + '<span class="state' + (state === 'Offline' ? ' calm' : '') + '">' +
      state + '</span>' + (s.why ? ' ' + esc(s.why) : '') + '</small></button>' + fix + '</div>';
  }
  function line(text, buttons, cls) { return '<div class="line' + (cls ? ' ' + cls : '') + '"><span>' + text + '</span>' + (buttons || '') + '</div>'; }
  // What happens to the song the player asked for.
  function pending(next) {
    var html = line('<b>' + esc(next.title) + '</b>' + (next.artist || next.seconds ? '<br><small>' + esc([next.artist, time(next.seconds)].filter(Boolean).join(', ')) + '</small>' : ''),
      next.choices.length && next.phase !== 'choose' ? '<button data-act="wrong" aria-expanded="' + wrong + '">Wrong version?</button>' : '');
    if (wrong || next.phase === 'choose') html += next.choices.map(function(c) {
      return '<div class="row"><button class="pick" data-act="choice" data-value="' + esc(c.id) + '"><span class="nr"></span><b>' + esc(c.title) + '</b><small>' +
        esc(c.artist) + '  <span class="num">' + time(c.seconds) + '</span></small></button></div>';
    }).join('');
    var buttons = '';
    if (next.button) buttons += button('activate', esc(next.button), undefined, 'primary');
    var offer = OFFERS[next.offer], onPc = next.offer === 'enable' || next.offer === 'repair' || next.offer === 'online';
    if (offer && (!onPc || library && library.local)) buttons += button('offer', offer, next.offer);
    if (next.can_cancel) buttons += button('cancel', next.phase === 'failed' ? 'Close' : 'Cancel');
    var status = next.text || PHASES[next.phase] || '';
    return html + line(esc(status) + (next.percent ? ' <span class="num">' + next.percent + '%</span>' : ''), buttons, next.phase === 'failed' ? 'bad' : '');
  }

  // --- Setlists: open another one, make one, and change the open one ---
  // No tap here loads a song. One tap on a song only picks it, so a slip changes nothing, and Undo takes back the rest.
  function changeSet(op, more) {
    if (saving) return Promise.resolve(null);  // One change at a time. What the page shows is what the PC has.
    var typing = id('songInput').value;
    saving = performance.now();
    setTimeout(list, 400);
    return send('/api/songs', Object.assign({do:'set', op:op, set:library.set.id, tap:tapId()}, more), true).then(function(r) {
      var missed = news;
      saving = 0; news = null;
      if (!r) { refresh(); list(); return r; }
      picked = '';
      if (id('songInput').value === typing) empty();  // Not what was typed since.
      if (library.undo) say(library.undo.text);
      if (missed) refresh(missed);
      list();
      return r;
    });
  }
  // The field on top finds a song, adds one or takes a name. The keyboard may stay open from one to the next.
  function field() {
    var way = naming ? ['Setlist name', 'Save'] : view === 'sets' ? ['Name of a new setlist', 'Create'] : view === 'edit' ? ['Song to add', 'Add'] :
      ['Title or link', plays() ? 'Prepare next' : 'Load'];
    id('songInput').placeholder = way[0];
    id('songInput').setAttribute('aria-label', view === 'list' || view === 'chart' ? 'Song title or link' : way[0]);
    id('songLoad').textContent = way[1];
  }
  function submit(text) {
    if (!text) return;
    if (naming) id('songInput').blur(); else if (onSets(view)) id('songInput').focus();  // The keyboard stays for the next title.
    if (view === 'sets') return changeSet('new', {name:text}).then(function(r) { if (r && view === 'sets') go('edit'); });
    if (naming) return changeSet('name', {name:text}).then(function(r) { if (r && naming) ACTS.keepName(); });
    if (view === 'edit') return changeSet('add', {text:text});
    load({text:text});
  }
  function two(n) { return n < 10 ? '0' + n : String(n); }
  // Always on top: where you are, Undo, and one line that keeps its height, so no row moves under the finger.
  function sheetTop(head, buttons, bold, hint, act) {
    // Among the setlists only a deleted one comes back. Nobody would see a song move there.
    var late = saving && performance.now() - saving > 350, undo = view === 'edit' || library.undo && library.undo.deleted ? library.undo : null;
    var lead = late ? 'Saving…' : bold ? '<b>' + esc(bold) + '</b>' : undo ? esc(undo.text) : '';
    return '<div class="top"><div class="head">' + head + (undo ? button('undoSet', 'Undo') : '') + buttons + '</div><div class="guide"><span>' +
      (lead ? '<span>' + lead + '</span>' : '') + '<small>' + hint + '</small></span>' + (act || '') + '</div></div>';
  }
  function pickRow(s, nr, act, cls, cell) {
    var meta = [s.key, s.bpm ? Math.round(s.bpm) : ''].filter(Boolean).join('  ');
    return '<div class="row ' + cls + '"><button class="pick" data-act="' + act + '" data-value="' + esc(s.id) + '"' + (act === 'pickSong' ? ' aria-pressed="' + (s.id === picked) + '"' : '') +
      '><span class="nr num">' + nr + '</span><b>' + esc(s.title) + '</b><small><span class="num">' + esc(meta) + '</span>' + (meta && s.artist ? '  ' : '') + esc(s.artist) + '</small></button>' + cell + '</div>';
  }
  function addRow(s) { return pickRow(s, '', 'addSong', '', button('addSong', 'Add', s.id, 'fix')); }
  function editSheet() {
    var set = library.set, song = set.songs.filter(function(s) { return s.id === picked; })[0];
    if (!song) picked = '';  // The other phone took it out.
    var top = '<b>' + esc(set.name) + '</b>', done = button('editSet', 'Done');
    if (naming) return sheetTop(top, done, '', 'Type the new name.', button('keepName', 'Cancel')) + editRows(set, song);
    if (!hits) return sheetTop(top, done, song && song.title, song ? 'Tap Put here at its new place.' : set.total ? 'Tap a song to move it or take it out.' : 'Type a title to add a song.',
      song ? button('outSong', 'Take out') : '') + editRows(set, song);
    return sheetTop(top, done, '', 'Tap a song to add it.') + results('addIdea', hits.map(addRow).join('') ||
      '<p class="note">Not in your saved songs. Tap Add to put the title in the setlist.</p>');
  }
  function editRows(set, song) {
    return set.songs.map(function(s, i) {
      return pickRow(s, two(i + 1), 'pickSong', 'edit', song && s !== song ?
        '<button class="put" data-act="putSong" data-value="' + i + '" aria-label="Put here: ' + esc(song.title) + ' becomes ' + two(i + 1) + '">Put here</button>' : '');
    }).join('') + (library.recent.length ? '<div class="head"><b>Recent</b></div>' + library.recent.map(addRow).join('') : '') +
      '<div class="head"><b>This setlist</b></div>' + group('', 'two', button('nameSet', 'Rename') + button('deleteSet', 'Delete setlist'));
  }
  function setsSheet() {
    return sheetTop(button('back', 'Back') + '<b>Setlists</b>', '', '', 'Tap a setlist to open it.') + library.sets.slice().reverse().map(function(s) {
      var on = s.id === library.set.id;
      return '<div class="row' + (on ? ' on' : '') + '"><button class="pick plain" data-act="openList" data-value="' + esc(s.id) + '"><b>' + esc(s.name) + '</b><small>' +
        '<span class="num">' + s.total + '</span> ' + (s.total === 1 ? 'song' : 'songs') + (on ? '  <span class="state">Open now</span>' : '') + '</small></button></div>';
    }).join('') + group('', 'one', button('openSet', 'Open setlist from a drive'));
  }
  // What fits the typed text: saved songs, then ideas from the internet.
  function results(act, saved) {
    return saved + (ideas.length ? '<h3>Online. Searches go to YouTube.</h3>' + ideas.map(function(text) {
      return '<div class="row"><button class="pick plain" data-act="' + act + '" data-value="' + esc(text) + '"><b>' + esc(text) + '</b></button></div>';
    }).join('') : '');
  }

  function sheetHead(title) { return '<div class="head sheet">' + button('back', 'Back') + '<b>' + title + '</b></div>'; }
  function takeSheet() {
    var p = places, html = sheetHead('Take setlist');
    if (!p) return html + '<p class="note">Looking for drives on the PC…</p>';
    html += p.missing.length ? '<p class="note bad">Stays behind: ' + p.missing.map(function(m) { return esc(m.title) + ' (' + esc(m.why) + ')'; }).join(', ') + '</p>' :
      '<p class="note">All ' + p.total + ' songs are ready to take.</p>';
    html += group('What to take', 'two', choice('Songs and charts<small>' + p.size + ' MB</small>', !charts_only, 'data-act="chartsOnly" data-value=""') +
      choice('Charts only<small>' + p.small + ' MB</small>', charts_only, 'data-act="chartsOnly" data-value="1"')) + '<h3>Where to put it, on the PC</h3>';
    var need = charts_only ? p.small : p.size;
    return html + p.drives.map(function(d) {
      var full = d.free < need;
      return '<div class="row"><button class="pick plain" data-act="place" data-value="' + esc(d.id) + '"' + (full ? ' disabled' : '') + '><b>' + esc(d.name) + '</b><small>' +
        (full ? 'Not enough space' : (d.free / 1000).toFixed(1) + ' GB free') + '</small></button></div>';
    }).join('');
  }
  function found(f, lead) {
    return '<div class="row"><button class="pick plain" data-act="found" data-value="' + esc(f.id) + '"><b>' + lead + esc(f.name) + '</b><small>' + f.offline +
      ' of ' + f.total + ' songs, ' + esc(f.where) + '</small></button></div>';
  }
  function openSheet() {
    var html = sheetHead('Open setlist');
    if (!places) return html + '<p class="note">Looking for drives on the PC…</p>';
    return html + (places.found.map(function(f) { return found(f, ''); }).join('') || '<p class="note">No setlist found. Plug the USB drive into the PC.</p>');
  }
  // Only on the PC itself: the add-on, online search and the songs on disk.
  function pcSheet() {
    var html = sheetHead('This PC');
    if (!pc) return html + '<p class="note">Looking…</p>';
    var s = pc.studio, names = {none:'Studio needs Windows', off:'Studio is off', installing:'Installing Studio', ready:'Studio is ready', broken:'Studio needs a repair'};
    html += '<p class="note">' + names[s.state] + (s.provider && s.state === 'ready' ? ', ' + esc(s.provider) : '') + (pc.message ? '. ' + esc(pc.message) : '') + '</p>';
    if (pc.work) html += line(esc(pc.work.what) + (pc.work.percent ? ' <span class="num">' + pc.work.percent + '%</span>' : ''), button('pc', 'Stop', 'stop'));
    var actions = '';
    if (s.state === 'off') actions += button('pc', 'Enable Studio' + (s.size ? '<small>' + s.size + ' MB</small>' : ''), 'enable');
    if (s.state === 'ready' || s.state === 'broken') actions += button('pc', 'Repair Studio', 'repair') + button('pc', 'Re-check GPU', 'recheck_gpu');
    actions += choice('Online search', s.online, 'data-act="pc" data-value="online"');
    html += group('', 'two', actions) + '<p class="note">With online search on, searches go to YouTube.</p>';
    html += line('<span class="num">' + pc.space.free + '</span> MB free', button('pc', 'Free space', 'free_space'));
    return html + '<h3>Saved songs</h3>' + pc.songs.map(function(song) {
      var version = song.rendition || song.id;
      return line(esc(song.title), button('reveal', 'Reveal WAV', version) + button('pc', 'Remove', 'remove:' + version));
    }).join('');
  }
  function list() {
    if (!root || band || id('songList').hidden) return;
    if (view === 'take') return put('lists', takeSheet());
    if (view === 'open') return put('lists', openSheet());
    if (view === 'pc') return put('lists', pcSheet());
    if (onSets(view)) return library && put('lists', view === 'edit' ? editSheet() : setsSheet());
    var html = '', next = now.next && now.next.source === 'player' ? now.next : null, live = now.live || {};
    if (live.text) html += line(esc(live.text), live.check ? button('check', 'Check again') : '', 'bad');
    if (live.prepare) html += line(esc(live.prepare.text || 'Preparing in Live') + ' <span class="num">' + live.prepare.done + ' of ' + live.prepare.of + '</span>',
      live.prepare.running ? button('stopStage', 'Stop') : '');
    if (now.active) html += line('Now: <b>' + esc(now.active.title) + '</b>', button('show', 'Show chart'), 'now');
    if (next) html += pending(next);
    if (hits) {
      html += results('idea', hits.map(function(s) { return row(s, ''); }).join('') || '<p class="note">Not in your saved songs. Tap Load to find it.</p>');
    } else if (library) html += setlist();
    put('lists', html);
  }
  function setlist() {
    var set = library.set, html = library.trouble ? '<p class="note bad">' + esc(library.trouble) + '</p>' : '';
    if (!set.total && library.found.length === 1) html += found(library.found[0], 'Open ');
    html += '<div class="head set"><button class="name" data-act="sets" aria-label="' + esc(set.name) + ', change setlist"><b>' + esc(set.name) + '</b></button><span>' + (set.total ? '<span class="num">' + set.offline + ' of ' + set.total + '</span> offline' : '') + '</span>' + button('editSet', 'Edit') + '</div>';
    if (set.missing.length) html += '<p class="note">Not ready: ' + esc(set.missing.join(', ')) + '</p>';
    var work = set.work;
    if (work) html += line(esc(work.text || (work.kind === 'prepare' ? 'Preparing ' : 'Copying ') + work.title) +
      (work.state === 'running' ? ' <span class="num">' + work.done + ' of ' + work.total + '</span>' : ''),
      work.state === 'running' || work.state === 'waiting' ? button('stopWork', 'Stop') : work.state === 'failed' && work.kind === 'open' ? button('openSet', 'Open setlist') : '', work.state === 'failed' ? 'bad' : '');
    html += set.songs.map(function(s, i) { return row(s, two(i + 1)); }).join('');
    if (set.total) html += group('', 'two', (set.missing.length ? button('prepare', 'Prepare setlist') : button('stage', 'Prepare in Live')) + button('take', 'Take setlist'));
    else html += '<p class="note">The setlist is empty.</p>' + group('', 'two', button('editSet', 'Add songs') + button('openSet', 'Open setlist from a drive'));
    if (library.recent.length) html += '<div class="head"><b>Recent</b></div>' + library.recent.map(function(s) { return row(s, ''); }).join('');
    if (library.local) html += group('', 'one', button('pcPanel', 'This PC'));
    return html;
  }
  // The next song, in the bottom row beside Play and Record.
  function nextLine() {
    var box = !band && root && id('nextLine'), next = now.next;
    if (!box) return;
    var html = '<button class="open" data-act="back"><small>Next</small><b>Choose a song</b></button>';
    if (next && !(next.show && next.phase === 'loading')) {
      var meta = [next.key, next.bpm ? Math.round(next.bpm) + ' BPM' : ''].filter(Boolean).join('  ');
      var state = next.phase === 'prepared' && next.button ? '' : (PHASES[next.phase] || (next.phase === 'failed' ? 'Failed' : '')) + (next.percent ? ' ' + next.percent + '%' : '');
      html = '<button class="open" data-act="back"><small>Next  <span class="num">' + esc(meta) + '</span>' + (meta && state ? '  ' : '') + esc(state) + '</small><b>' +
        esc(next.title) + '</b></button>' + (next.button ? button('activate', esc(next.button), undefined, 'act primary') :
          next.can_cancel && next.phase !== 'prepared' ? button('cancel', next.phase === 'failed' ? 'Close' : 'Cancel', undefined, 'act') : '');
    }
    if (box.innerHTML !== html) box.innerHTML = html;
  }

  // --- Typing: saved songs on every key, ideas from the internet after a pause ---
  function search(text) {
    typed = text; ideas = [];
    clearTimeout(ideaTimer);
    if (!text || naming || view === 'sets') { hits = null; return list(); }
    picked = '';
    request('/api/songs/find?q=' + encodeURIComponent(text)).then(function(r) { if (text === typed) { hits = r.items; list(); } }).catch(function() {});
    // With online search off, no part of the title leaves the PC.
    if (!studio().online || text.length < 3 || /:\/\//.test(text)) return;
    ideaTimer = setTimeout(function() {
      request('/api/songs/online?q=' + encodeURIComponent(text), {}, 8000).then(function(r) { if (text === typed) { ideas = r.items; list(); } }).catch(function() {});
    }, 250);
  }

  // --- What the stream and the pages call ---
  function say(text) { if (text && said !== text && id('say')) { said = text; id('say').textContent = text; } }
  function onNow(d) {
    if (now.seq && d.seq < now.seq) return;
    var again = d.next && d.next.text_no && now.next && now.next.id === d.next.id && d.next.text_no > now.next.text_no;
    now = d;
    if (again) said = '';
    if (d.next && d.next.source === 'player') say(d.next.text || PHASES[d.next.phase]);
    pick(); list(); nextLine(); if (!band && root && chart) { notice(); drawPanel(); }
    if (band && root && chart) notice();
  }
  function mount(ws, readonly) {
    band = Boolean(readonly);
    ws.innerHTML = '<div class="song' + (band ? ' band' : '') + '" id="song">' + (band ? '' :
      '<section id="songList" class="lists-view"><form id="songForm" class="find"><input id="songInput" aria-label="Song title or link" placeholder="Title or link" maxlength="200" autocomplete="off" autocapitalize="off" spellcheck="false" enterkeyhint="go">' +
      '<button id="songLoad" class="primary">Load</button></form><div id="lists" class="lists"></div></section>') +
      '<section id="songChart" class="chart" hidden><div class="title" id="title">' + (band ? '' : '<button id="songBack" data-act="back">Songs</button>') +
      '<b id="songTitle"></b><span class="meta"><span class="num" id="songBpm"></span><span id="songKey"></span><span id="songFree">Free timing</span><span class="state" id="songState"></span></span>' +
      (band ? '' : '<button id="songStart" aria-label="Bar 1, back to the start of the song">Bar 1</button>') + '</div>' +
      '<div class="over"><div class="line bad" id="liveText" hidden></div><div class="beats" id="beats" aria-hidden="true"></div></div>' +
      '<div class="hero" id="hero"><div><span id="where"></span><strong id="nowChord"></strong></div><div id="nextBox"><span>Up next</span><strong id="nextChord"></strong><span id="nextPart"></span></div></div>' +
      '<div class="map" id="map"></div><div class="panel" id="panel" hidden></div><div class="tools" id="tools"></div>' +
      '<div class="probes" aria-hidden="true"><div id="probe" class="probe own"></div><div id="mapProbe" class="probe"></div></div></section>' +
      '<span id="say" class="say" role="status"></span></div>';
    root = id('song'); drawn = {};
    root.onclick = function(e) {
      var b = e.target.closest('button'), act = b && b.dataset.act;
      // The second tap of a double tap must not hit a row of the page that just appeared.
      if (performance.now() - turned < 400 && e.target.closest('#lists .row')) return;
      if (act && ACTS[act]) return ACTS[act](b.dataset.value, b);
      var cell = e.target.closest('.bar');
      if (!cell || band || (e.detail && performance.now() - pressed > 500)) return;  // A long press never jumps.
      if (editing) return pickBar(Number(cell.dataset.beat));
      tapBar(Number(cell.dataset.beat));
    };
    // Following stops only when the player himself scrolls.
    var map = id('map');
    map.ontouchmove = map.onwheel = map.onkeydown = function() { touched = performance.now(); };
    map.onpointerdown = function() { pressed = touched = performance.now(); };
    map.onscroll = id('songChart').onscroll = function() { if (performance.now() - touched < 1000 && Math.abs(this.scrollTop - want) > 2) setFollow(false); };
    if (!band) {
      id('songStart').onclick = function() { setFollow(true); takeCommand('toStart'); };
      id('songForm').onsubmit = function(e) { e.preventDefault(); submit(id('songInput').value.trim()); };
      id('songInput').oninput = function() { search(this.value.trim()); };
      refresh();
    }
    if (document.fonts && document.fonts.load) document.fonts.load('700 20px "Space Grotesk"').then(function() { fit(); paint(); });
    empty(); picked = ''; naming = false;
    view = band || now.active ? 'chart' : 'list';
    pick(); go(view); transport();
    if (chart) notice();
  }
  // Answers can overtake each other. Only a restarted PC counts from the beginning again.
  function known(rev) { return Boolean(library && library.run === app.state.run && library.rev >= rev); }
  function keep(home) {
    if (known(home.rev + 1)) return;
    home.run = app.state.run;
    library = home;
  }
  // told: what the PC says it has. One request at a time, and a lost one is repeated, so every phone ends up with
  // the same setlist. Nothing is asked when the answer to a tap brought it already.
  function refresh(told) {
    if (!root || band || told && known(told.rev)) return;
    if (asking || saving) { news = told || {rev:Infinity}; return; }
    asking = true;
    request('/api/songs').then(function(h) { if (h && h.set) { keep(h); list(); drawPanel(); } return true; }).catch(function() { return false; }).then(function(ok) {
      var missed = news;
      asking = false; news = null;
      if (!ok) setTimeout(function() { if (root.isConnected) refresh(); }, 2000);
      else if (missed) refresh(missed);
    });
  }
  function transport() {
    if (!root) return;
    if (!band) field();
    if (chart && drawn.by !== undefined && drawn.by !== shift()) build(); else tools();
    pick();
  }
  window.addEventListener('resize', function() { fit(); paint(); });
  setInterval(function() { if (root && root.isConnected) paint(); }, 50);

  return {
    mount: mount, now: onNow, library: refresh, transport: transport, name: chordName,
    link: function(ok) { linked = ok; if (root) { ask(); paint(); } },
    // True while the chart is on the screen: the bottom row changes with it.
    onChart: function() { return Boolean(root && root.isConnected && chart && view === 'chart'); }
  };
})();
