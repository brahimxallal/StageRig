/* Songs: one clock, one chart, the Songs tab and the read-only band chart. Nothing is analysed in the browser. */
// Without an answer the page can't know why, so it says what has to be true. On the PC itself there is no network in between.
var GONE = /^(127\.0\.0\.1|localhost)$/.test(location.hostname) ? 'Third Hand doesn’t answer. Open it on this PC.' :
  'The PC doesn’t answer. Third Hand has to be open there, and this phone in the same network.';
// A tap got no answer. If the PC sent anything since then, it is there and only slow, and the tap may still count.
function unanswered(tapped) {
  return !app.linkDown && app.lastEventMs > tapped ? 'The PC is busy. Your tap may still count, so look before you tap again.' : GONE;
}

// The sentence of a refusal. An older Third Hand sends it as a plain text.
function errorText(data, fallback) {
  var error = data && data.error || '';
  return error.message || typeof error === 'string' && error || fallback || 'That didn’t work. Try again.';
}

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
  function degree(pitch, tonic, mode) { var h = home(tonic, mode); return pretty(note((h.letter + STEPS[mod(pitch - h.first)]) % 7, pitch)); }
  function keyName(tonic, mode) { return degree(tonic, tonic, mode) + (mode === 'minor' ? 'm' : ''); }
  // The signs of music, for the screen only. Names in files and in the library keep plain letters.
  function pretty(name) { return name.replace('m7b5', 'ø7').replace('dim', '°').replace(/b/g, '♭').replace(/#/g, '♯'); }
  // A root below 0 is a bar without a chord.
  function chordName(root, bass, quality, tonic, mode, style) {
    if (root < 0) return '—';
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

  var STYLES = ['Pro', 'Clean', 'Nashville'], INSTRUMENTS = [['Concert', 0], ['B♭', 2], ['E♭', 9], ['F', 7]];
  var STEMS = ['Vocals', 'Guitar', 'Keys', 'Bass', 'Drums'];
  var PHASES = {tools:'Getting the download tools', finding:'Finding it', downloading:'Downloading', separating:'Separating the instruments',
    decoding:'Decoding audio', beat:'Finding the beat', bars:'Lining up the bars', rendering:'Preparing the WAV',
    chords:'Finding chords', sections:'Finding sections', saving:'Saving the song', paused:'Waiting for Live to stop', waiting:'Waiting', checking:'Checking the recording',
    copying:'Copying', prepared:'Ready', loading:'Opening in Live', failed:'',
    searching:'Searching', downloaded:'Downloaded', analyzing:'Analyzing chords and beats'};
  var ROWS = {waiting:'Waiting its turn', working:'Copying', missing:'Not downloaded', damaged:'The file is damaged'};
  var OFFERS = {full_mix:'Use the full mix', online:'Turn on online search', space:'Try again', retry:'Try again'};

  var root = null, band = false, linked = true, now = {seq:0, active:null, next:null, live:null, studio:null, jobs:[]}, library = null;
  // panel: what is open beside the chart: reading, edit, key, sound or balance.
  var chart = null, charts = {}, view = 'list', follow = true, editing = false, edit = null, panel = '', asked = null, askedAt = 0, askTimer = null;
  var wave = false, partKey = '', part = null;  // Only these beats of a song get recorded: {song, start, end, name}. The wave shows them.
  var edgeSide = 'to';  // The handle of the timeline that the player touched last.
  var hits = null, ideas = [], typed = '', ideaTimer = null, places = null, pc = null, charts_only = false;
  var drawn = {}, want = 0, touched = 0, pressed = 0, said = '';
  var picked = '', naming = false, saving = 0, turned = -400, asking = false, news = null;  // Lists, see below.
  var viewing = null, opening = false, jump = false;  // Another chart than the one of Live's song, see shown.
  var opened = '', others = null, back = 0, after = null;  // The open row, what else was found for it, a row just taken out, Record.
  var wish = null, hurry = null;  // A change that is being made, and a tempo that waits until the recording follows Live.
  var aim = null;  // The tempo that was asked for last. Live tells it a moment later.
  var unsent = '', previewed = 0;  // A title that did not reach the PC, and when a part was started.
  var sure = '', sureAt = 0, sureTimer = null;  // The song whose Play was asked about.
  var takes = null;  // What Live says about a song that shall be deleted, and what the next tap agrees to.
  var awaited = [], result = '';  // The songs that are on their way, and how they went, for the tab.
  var mine = {style:'Pro', instrument:0, capo:{}, match:false};
  try { Object.assign(mine, JSON.parse(localStorage.getItem('stagerig_reading') || '{}')); } catch (e) {}

  function id(name) { return document.getElementById(name); }
  function esc(s) { return String(s === null || s === undefined ? '' : s).replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;'); }
  function setText(name, value) { if (drawn[name] !== value) { drawn[name] = value; id(name).textContent = value; } }
  function time(s) { return s ? Math.floor(s / 60) + ':' + ('0' + Math.round(s % 60)).slice(-2) : ''; }
  function studio() { return now.studio || {}; }
  // What the PC does for a song now: a download belongs to a row, and the look for chords to a version. The band is not told.
  function jobOf(item, rendition) {
    return (now.jobs || []).filter(function(j) { return j.kind === 'analysis' ? j.rendition === rendition : j.item === item; })[0];
  }
  function plays() { return Clock.playing(); }

  // --- What this player reads: concert, plus his instrument, minus his capo and the keyboards' transpose. ---
  // The capo and the part belong to the recording: muted, moved or at another tempo it is still the same song.
  function owner(c) { return c.recording || c.rendition; }
  function capo() { return chart && (mine.capo[owner(chart)] || mine.capo[chart.rendition]) || 0; }
  function transpose() { return !band && mine.match && app.state.transpose || 0; }
  function shift() { return INSTRUMENTS[mine.instrument][1] - capo() - transpose(); }
  function readKey(by) { return keyName(mod(chart.tonic + by), chart.mode); }
  function pitchName(p) { return degree(mod(p + shift()), mod(chart.tonic + shift()), chart.mode); }
  function label(c) {
    if (!c) return '—';
    var by = mine.style === 'Nashville' ? 0 : shift();
    return pretty(chordName(c[2] < 0 ? c[2] : mod(c[2] + by), c[3] < 0 ? c[3] : mod(c[3] + by), c[4], mod(chart.tonic + by), chart.mode, mine.style));
  }
  function unsure(c) { return Boolean(c && c[5] & 5); }

  // --- Which chart is on the screen ---
  // Live's song, one that is about to come, or any other song that the player opens to read it (viewing).
  function shown() {
    var next = now.next;
    if (viewing) return viewing;
    if (next && next.show && next.rev && (!plays() || !now.active)) return next;
    return now.active;
  }
  function fetchChart(rendition, rev) {
    var name = rendition + ' ' + rev;
    if (charts[name] !== undefined) return;
    charts[name] = null;  // Asked for.
    request((band ? '/api/band/chart' : '/api/songs/chart') + '?r=' + rendition + '&rev=' + rev).then(function(c) {
      if (!c || !c.chords) { delete charts[name]; return; }
      charts[name] = charts[rendition + ' ' + c.rev] = c;
      if (viewing && viewing.rendition === rendition) viewing.rev = c.rev;
      var all = Object.keys(charts);
      if (all.length > 8) delete charts[all[0]];
      pick();
      if (!band && !c.peaks) request('/api/songs/peaks?r=' + encodeURIComponent(rendition)).then(function(peaks) {
        if (!Array.isArray(peaks) || !peaks.length) return;
        c.peaks = peaks;
        if (c === chart && root && root.isConnected && view === 'chart' && !app.dragging && !drawn.scrubbing) timeline();
      }).catch(function() {});  // The grid still works without a WAV.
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
    var fresh = !chart || chart.rendition !== c.rendition, open = band || opening || jump && calm();
    if (chart === c && !open) return paint();
    // Another version of the song on the screen: its settings stay open.
    var same = fresh && view === 'chart' && !opening && chart && c.recording && chart.recording === c.recording;
    chart = c; opening = false;
    var grid = JSON.stringify([c.start,c.end,c.bar,c.map]);
    if (!band && (fresh || partKey !== grid)) {
      partKey = grid;
      part = null;
      try {
        var saved = JSON.parse(localStorage.getItem('passage/' + owner(c)));
        if (saved && saved.grid === grid && saved.part && saved.part.start >= 0 && saved.part.start < saved.part.end &&
            saved.part.end <= c.end) part = Object.assign({}, saved.part, {song:c.rendition});
      } catch (e) {}
      wave = Boolean(part);
    }
    if (root) jump = false;  // Else it opens as soon as the player comes back to the tab.
    if (fresh) {
      follow = true; asked = null; editing = false; others = null;
      if (!same && sheet()) panel = '';
    }
    if (open || fresh && view === 'chart') return go('chart');
    if (root) build();
  }
  // A song that opens in Live shows its chart, but never while a finger types or changes the list.
  function calm() { return (view === 'list' || view === 'chart') && !typed && document.activeElement !== (root && id('songInput')); }
  function onSets(where) { return where === 'edit' || where === 'sets'; }
  function go(where) {
    var turn = root && where !== view && (onSets(where) || onSets(view));
    var moved = root && !band && where !== view && root.contains(document.activeElement) && document.activeElement !== id('songInput') ? view : '';
    view = where;
    if (view !== 'chart' && panel === 'balance') panel = '';
    if (!root) return;
    if (turn) { turned = performance.now(); picked = ''; naming = false; empty(); }
    if (!band) {
      id('songList').hidden = view === 'chart' && Boolean(chart);
      id('songForm').hidden = view !== 'list' && view !== 'chart' && view !== 'sets' && !naming;  // The other sheets have only their own buttons.
      id('songMenu').hidden = view === 'sets' || naming;
      field();
    }
    id('songChart').hidden = view !== 'chart' || !chart;
    if (id('songChart').hidden) list(); else build();
    if (turn) id('lists').scrollTop = 0;
    dock();
    // A keyboard goes on at the way back, or at the song it comes from.
    if (moved) {
      var line = moved === 'chart' && chart && rowOf(chart.rendition);
      var next = view === 'chart' ? id('songBack') : line && root.querySelector('[data-act=row][data-value="' + line.id + '"]') || id('songMenu');
      land(next.offsetParent ? next : root.querySelector('#lists button'));
    }
    giveBack();
  }
  // The bottom row and the take bar belong to the page. They follow what the Songs tab shows.
  function dock() { nextLine(); if (!band) updateTake(); }

  // --- A song that can play before its chords are there ---
  function bare() { return Boolean(chart.draft && !chart.chords.length); }
  function soFar(s) { return s.joining ? 'Adding to Live' : plays() ? 'Chords come when Live stops' : s.live ? 'Synced to Live' : 'Downloaded'; }
  // What stands in the place of the chords: above them, big, and where the bars come.
  function meanwhile() {
    if (band) return ['No chords yet', '—', ''];
    var s = rowOf(chart.rendition) || {}, job = jobOf('', chart.rendition);
    return [job ? PHASES[job.stage] : s.why ? 'No chords' : soFar(s), job ? job.percent + '%' : '—',
      s.why ? line(esc(s.why), OFFERS[s.offer] ? button('refine', OFFERS[s.offer], chart.rendition) : '', 'bad') :
        '<p class="note hint">' + (plays() && !viewing ? '' : 'You can play it now. ') + 'Its chords come here by themselves.</p>'];
  }

  // --- The chart ---
  // Where each bar starts. In free timing the PC sends the bar lines.
  function barLines() {
    if (chart.lock === false && chart.map) return chart.map.map(function(row) { return row[0]; });
    var out = [];
    for (var b = chart.start; b < chart.end - .01; b += chart.bar) out.push(b);
    return out;
  }
  function barAt(beat, lines) { var i = 0; lines = lines || drawn.lines; while (i + 1 < lines.length && lines[i + 1] <= beat + .001) i++; return i; }
  function barNumber(i) { return i + 1 + Math.round(chart.start / chart.bar); }
  function chordsIn(from, to) { return chart.chords.filter(function(c) { return c[0] < to - .01 && c[1] > from + .01; }); }
  // A name on the page. A screen reader would call its signs "o with a stroke" and "degrees" and skip a dash, so it gets words.
  function nameHtml(name) {
    var words = name.replace('—', 'No chord').replace('ø', ' half dim ').replace('°', ' dim '), text = esc(name).replace('/', '<wbr>/');
    return words === name ? text : '<span role="img" aria-label="' + esc(words) + '">' + text + '</span>';
  }
  function chordHtml(c) { return '<span class="ch' + (unsure(c) ? ' maybe' : '') + '">' + nameHtml(label(c)) + '</span>'; }
  function build() {
    if (!chart || !root || id('songChart').hidden) return;
    drawn = {lines:barLines(), by:shift(), place:drawn.place};
    id('beats').innerHTML = new Array(chart.pulse + 1).join('<i></i>');
    setText('songTitle', chart.title);
    setText('songKind', recording(chart));
    id('songKind').hidden = !chart.kind;
    setText('songBpm', (Math.round(chart.bpm * 10) / 10) + ' BPM');
    setText('songKey', readKey(0));
    // Without chords nobody knows its tempo and its key yet.
    id('songChart').classList.toggle('bare', bare());
    id('songBpm').hidden = Boolean(chart.draft);
    id('songKey').hidden = bare();
    id('songFree').hidden = Boolean(chart.draft) || chart.lock !== false;
    var html = editing ? '<p class="note hint">Tap a bar to change its chord. Dotted chords are uncertain.</p>' : '';
    var tag = band ? 'div' : 'button';
    chart.sections.forEach(function(s, n) {
      html += '<h2>' + esc(s[2]) + '</h2>';
      drawn.lines.forEach(function(from, i) {
        if (from < s[0] - .01 || from >= s[1] - .01) return;
        var to = i + 1 < drawn.lines.length ? drawn.lines[i + 1] : chart.end;
        var chosen = part && from >= part.start - .01 && from < part.end - .01;
        html += '<' + tag + (band ? '' : ' tabindex="' + (i ? -1 : 0) + '"') + ' class="bar' + (chosen ? ' chosen' : '') + '" data-beat="' + from + '" id="bar' + i + '"><small>' + barNumber(i) + '</small><span class="in">' +
          chordsIn(from, to).map(chordHtml).join(' ') + '</span></' + tag + '>';
      });
    });
    id('map').innerHTML = html;
    timeline();
    drawPanel();
    tools();
    paint();  // The words first, they take room too.
    fit();
    paint();
  }
  function plural(n, word) { return n + ' ' + word + (n === 1 ? '' : 's'); }
  // Also asked while the list is on the screen, when the chart has no drawn bar lines.
  function partText() {
    var lines = barLines(), a = barNumber(barAt(part.start, lines)), b = barNumber(barAt(part.end - .02, lines));
    return a === b ? 'bar ' + a : 'bars ' + a + ' to ' + b;
  }
  function choosePart(start, end) {
    part = start <= drawn.lines[0] + .01 && end >= chart.end - .01 ? null : {song:chart.rendition, start:start, end:end};
    try {
      var key = 'passage/' + owner(chart);
      if (part) localStorage.setItem(key,JSON.stringify({part:part,grid:partKey}));
      else localStorage.removeItem(key);
    } catch (e) {}
    build(); updateTake();
  }
  // Beat positions already include the lead-in. The same half-open interval
  // drives the timeline, the chart, rehearsal and the take.
  function minute(beat) {
    var t = Math.round(60 * beat / chart.bpm);
    return Math.floor(t / 60) + ':' + ('0' + t % 60).slice(-2);
  }
  function boundary(i) { return i < drawn.lines.length ? drawn.lines[i] : chart.end; }
  function timeline() {
    if (band || !root || !drawn.lines.length) return;
    var box = id('passage'), start = drawn.lines[0], end = chart.end;
    box.classList.toggle('open', wave);
    var a = part ? part.start : start, b = part ? part.end : end;
    var data = chart.peaks, length = drawn.lines.length;
    function x(beat) { return 100 * (beat - start) / (end - start); }
    var marks = '', step = Math.max(1, Math.ceil(length / 100));
    for (var i = step; i < length; i += step) marks += '<i style="left:' + x(boundary(i)) + '%"></i>';
    var sections = chart.sections.map(function(s,n) {
      var repeated = chart.sections.slice(0,n).filter(function(other) { return other[2] === s[2]; }).length;
      if (s[0] > start) marks += '<i class="division" style="left:' + x(s[0]) + '%"></i>';
      return choice(esc(s[2]) + (repeated ? ' ' + (repeated + 1) : '') + '<small>' + minute(s[0]) + '</small>',
        wave && a === s[0] && b === s[1], 'data-act="section" data-value="' + n + '"');
    }).join('');
    var path = '';
    if (data && data.length) {
      for (var j = 0; j < 192; j++) {
        var p = Math.floor((start + (end - start) * j / 192) / end * data.length);
        var h = Math.max(1, Math.round(data[p] / 12));
        path += 'M' + (2*j+1) + ' ' + (23-h) + 'v' + 2*h;
      }
    } else {
      // Old charts without audio peaks still have the real chord boundaries.
      chart.chords.forEach(function(c) {
        var left = Math.max(0,x(c[0])) * 3.84, right = x(c[1]) * 3.84;
        if (right > left) path += 'M' + left + ' 23h' + Math.max(.4,right-left-.8);
      });
    }
    var shape = '<svg viewBox="0 0 384 46" preserveAspectRatio="none" aria-hidden="true"><path d="' + path +
      '" stroke="currentColor" stroke-width="' + (data && data.length ? 1.4 : 16) + '"/></svg>';
    var prev = id('sectionStrip'), scroll = prev ? prev.scrollLeft : 0;
    var had = box.contains(document.activeElement) && document.activeElement.dataset.act && JSON.stringify(document.activeElement.dataset);
    var nudge = !part ? '' : [-1, 1].map(function(n) {
      return '<button data-act="nudge" data-step="' + n + '">' + (n < 0 ? '−1' : '+1') + ' bar</button>';
    }).join('');
    // The parts by name are always there. A tapped one stays where it is, and its wave opens below.
    var rest = wave ? '' : ' hidden';
    box.innerHTML = '<div class="sections" id="sectionStrip">' +
      '<button data-act="repeat" id="repeat" aria-label="Loop ' + (part ? 'these bars' : 'the song') + '">Loop</button>' +
      choice('All', !wave, 'data-act="whole" aria-label="All of the song"') + sections + '</div>' +
      '<div class="range-actions"' + rest + '><span class="range-title" id="rangeText"></span>' + nudge + '</div>' +
      '<div class="rail-wave" id="railWave"' + rest + '>' + shape + marks + '<div class="picked-wave">' + shape + '</div>' +
      '<div class="edge from" tabindex="0" role="slider" aria-label="First bar"></div>' +
      '<div class="edge to" tabindex="0" role="slider" aria-label="Last bar"></div><i id="songNeedle"></i></div>';
    id('sectionStrip').scrollLeft = scroll;
    if (had) Array.prototype.some.call(box.querySelectorAll('button'), function(b) {
      if (JSON.stringify(b.dataset) !== had) return false;
      b.focus({preventScroll:true});
      return true;
    });
    var current = id('sectionStrip').querySelector('[data-act=section][aria-pressed=true]');
    if (current) {
      var r = current.getBoundingClientRect(), frame = id('sectionStrip').getBoundingClientRect(), edge = frame.left + id('repeat').offsetWidth;  // Loop stays in front.
      // Only a part that is out of sight moves the row. One that was tapped stays under the finger.
      if (r.right <= edge || r.left >= frame.right) id('sectionStrip').scrollLeft += r.left - edge;
    }
    drawn.running = undefined;
    var rail = id('railWave'), from = rail.querySelector('.from'), to = rail.querySelector('.to');
    var left = barAt(a), right = barAt(b - .02) + 1, drag = null;
    function show() {
      rail.style.setProperty('--from',x(boundary(left)) + '%');
      rail.style.setProperty('--to',x(boundary(right)) + '%');
      [from,to].forEach(function(el,k) {
        var now = barNumber(k ? right-1 : left);
        el.setAttribute('aria-valuemin',barNumber(k ? left : 0));
        el.setAttribute('aria-valuemax',barNumber(k ? length-1 : right-1));
        el.setAttribute('aria-valuenow',now);
        el.setAttribute('aria-valuetext','bar ' + now + ', ' + plural(right-left,'bar') + ' chosen');
        el.classList.toggle('last', Boolean(part) && edgeSide === (k ? 'to' : 'from'));
      });
      Array.prototype.forEach.call(box.querySelectorAll('[data-act=nudge]'), function(b) {
        b.setAttribute('aria-label', (edgeSide === 'to' ? 'Last' : 'First') + ' bar one ' + (b.dataset.step < 0 ? 'earlier' : 'later'));
      });
      drawn.range = (left === 0 && right === length ? 'Whole song' :
        right - left === 1 ? 'Bar ' + barNumber(left) : 'Bars ' + barNumber(left) + '–' + barNumber(right-1)) +
        ' / ' + minute(boundary(left)) + '–' + minute(boundary(right));
      if (!drawn.running) id('rangeText').textContent = drawn.range;
    }
    function select() {
      if (!rail.isConnected) return;
      choosePart(boundary(left),boundary(right));
    }
    function at(e) {
      var rect = rail.getBoundingClientRect();
      return barAt(start + Math.max(0,Math.min(1,(e.clientX - rect.left) / rect.width)) * (end - start));
    }
    // A handle moves its own edge. Elsewhere a drag draws a new range.
    function move(e) {
      if (!drag || drag.pointer !== e.pointerId) return;
      var i = at(e);
      if (drag.side) {
        if (drag.side === 'from') left = Math.min(i,right-1); else right = Math.max(i+1,left+1);
      } else if (drag.moved || Math.abs(e.clientX - drag.x) > 8) {
        drag.moved = true;
        left = Math.min(drag.i,i); right = Math.max(drag.i,i)+1;
        edgeSide = i < drag.i ? 'from' : 'to';
      }
      show();
    }
    rail.onpointerdown = function(e) {
      if (drag || e.button !== 0 || plays() || takePhase() !== 'idle') return;
      drawn.scrubbing = true;
      drag = {i:at(e), x:e.clientX, pointer:e.pointerId, side:e.target === from ? 'from' : e.target === to ? 'to' : ''};
      if (drag.side) edgeSide = drag.side;
      rail.setPointerCapture(e.pointerId);
      show();
    };
    rail.onpointermove = move;
    rail.onpointerup = function(e) {
      if (!drag || drag.pointer !== e.pointerId) return;
      var i = drag.i;
      // A tap moves the nearer edge there, so two taps choose a part.
      if (!drag.side && !drag.moved) {
        edgeSide = i <= left || i < right-1 && i - left < right - 1 - i ? 'from' : 'to';
        if (edgeSide === 'from') left = i; else right = i+1;
      }
      drag = null; drawn.scrubbing = false; select();
    };
    rail.onpointercancel = function() { drag = null; drawn.scrubbing = false; left = barAt(a); right = barAt(b-.02)+1; show(); };
    rail.onkeydown = function(e) {
      var delta = {ArrowRight:1,ArrowLeft:-1,ArrowUp:1,ArrowDown:-1,PageUp:4,PageDown:-4,Home:-length,End:length}[e.key];
      if (!delta || plays() || takePhase() !== 'idle') return;
      e.preventDefault();
      var first = e.target === from;
      edgeSide = first ? 'from' : 'to';
      if (first) left = Math.max(0,Math.min(right-1,left+delta));
      else right = Math.min(length,Math.max(left+1,right+delta));
      select();
      id('railWave').querySelector(first ? '.from' : '.to').focus({preventScroll:true});
    };
    show();
  }
  // The level of the song's own track, in a small box beside its button. Every other level is on the Mixer tab.
  function balance() {
    var box = id('balance');
    if (!box) return;
    box.hidden = panel !== 'balance';
    if (box.hidden || app.dragging && box.dataset.of) return;  // Never a new fader under a finger.
    var t = viewing ? null : mixerTracks().filter(function(t) { return t.role === 'backing'; })[0], key = t ? 'channel ' + chId(t) : 'none';
    if (box.dataset.of === key) return;
    box.dataset.of = key;
    var had = box.contains(document.activeElement);
    box.innerHTML = (t ? '<div class="gain"><span>Backing track</span><b class="num"></b><i><i></i><i></i></i></div>' :
      '<p>The level of this song shows here while it is on in Live.</p>') + '<button data-act="mixer">Open Mixer</button>';
    var fader = box.querySelector('.gain');
    if (fader) {
      if (t.color) fader.style.setProperty('--tone', t.color);
      levelSlider(fader, Object.assign({}, t, {name:'Backing track'}), 'volume', function(v, text) {
        fader.style.setProperty('--gain', v);
        fader.querySelector('b').textContent = text;
      });
    }
    if (had) (fader || box.querySelector('button')).focus({preventScroll:true});
  }
  function preview(repeat) {
    if (plays() || !chart || takePhase() !== 'idle' || Date.now() - previewed < 400) return;
    previewed = Date.now();  // The second tap of a double tap comes before Live plays.
    if (!app.state.can_rehearse) return notify('Close and reopen Ableton Live once, then tap Play. If this stays, open Third Hand on the PC.');
    var chosen = part || {song:chart.rendition,start:drawn.lines[0],end:chart.end};
    function start() {
      if (!chart || chosen.song !== chart.rendition || !root || !root.isConnected || view !== 'chart') return;
      perform({type:'play',part:chosen,loop:repeat});
    }
    if (viewing) Song.openThen(start); else start();
  }
  function widest(set, box) { box.innerHTML = Object.keys(set).map(function(l) { return '<span>' + esc(l) + '</span>'; }).join('<br>'); return box.offsetWidth / 100; }
  // The widest chord of this song sets one size for all, so nothing moves when a chord changes.
  function fit() {
    if (!root || !root.isConnected) return;  // Another tab may be open.
    // A phone's larger text makes one of these two lines larger, and tells the page nothing.
    var big = widest({Songs:1}, id('mapProbe')) / widest({Songs:1}, id('probe')) > 1.4, shell = document.querySelector('.shell');
    if (shell) shell.classList.toggle('big-text', big);
    if (!chart || id('songChart').hidden) return;
    var hero = id('hero'), map = id('map'), page = id('songChart'), seen = {}, parts = {};
    chart.chords.forEach(function(c) { var l = label(c); seen[l] = 1; l.split(/(?=\/)/).forEach(function(p) { parts[p] = 1; }); });
    var stood = page.scrollTop;
    page.classList.remove('flow', 'big');
    page.style.removeProperty('--above');
    var whole = widest(seen, id('probe')), piece = widest(parts, id('mapProbe'));
    var wide = hero.clientWidth, high = root.clientHeight, pad = 28;
    var side = matchMedia('(max-height:480px) and (min-width:520px)').matches;
    var top = Math.min(band ? 160 : 96, high * (side ? .3 : .15)), room = wide * .65 - pad;
    // Side by side only while the chord keeps 44 pixels, and not with a large text setting on a phone.
    var stack = bare() || room / whole < 44 || (big && wide < 480);
    hero.classList.toggle('stack', stack);
    page.classList.toggle('big', big);
    if (stack) room = wide - pad;
    var size = Math.max(44, Math.min(top, room / whole)), chord = id('nowChord');
    // Sideways the title and the bars leave the chord its height.
    var low = side && hero.offsetParent ? hero.clientHeight - id('where').offsetHeight - 10 : Infinity;
    size = Math.max(44, Math.min(size, low / 1.1));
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
    // No room for two rows of bars under the chord, or sideways for the chord itself: the whole chart scrolls and the chord stays on top.
    var flow = side && !sheet() ? low < 48 : (sheet() ? id('panel') : map).clientHeight < (wave ? 80 : 110);
    page.classList.toggle('flow', flow);
    page.scrollTop = stood;
    // The chord sticks to the top there, and the tools to the bottom, or sideways beside the chord. Nothing with the focus hides behind them.
    drawn.top = Math.max(hero.offsetHeight, side ? id('toolRow').offsetHeight : 0);
    drawn.below = side ? 0 : id('toolRow').offsetHeight;
    page.style.setProperty('--above', drawn.top + 'px');
    page.style.setProperty('--below', drawn.below + 'px');
    drawn.probe = piece;
    drawn.bar = null;
  }
  function first(rows, t) { for (var i = 0; i < rows.length; i++) if (rows[i][1] > t + .001) return i; return rows.length; }
  function trouble() {
    if (!linked || app.linkDown) return 'Reconnecting to Third Hand…';
    return !app.state.connected || Clock.silent() > 900 ? 'Waiting for Live' : '';
  }
  function stateText(live) {
    var lost = trouble();
    if (lost) return lost;
    if (viewing && now.next && now.next.phase === 'loading' && now.next.rendition === viewing.rendition) return PHASES.loading;
    if (viewing) return !plays() ? 'Tap Play to start it' : now.active ? 'Live plays ' + now.active.title : 'Live is playing';
    if (!live) return PHASES[now.next.phase] || '';
    if (!now.active) return '';
    if (now.active.by_hand) return 'Placed by hand';
    if (now.active.why) return {muted:'Muted in Live', soloed:'Another track is soloed', routed:'Plays to another output'}[now.active.why] || '';
    var take = band ? '' : takePhase();
    return take === 'recording' ? 'Recording' : take === 'countIn' ? 'Count-in' : plays() ? app.state.looping ? 'Looping' : 'Playing' : 'Ready in Live';
  }
  function paint() {
    if (!root || !root.isConnected || !chart || document.hidden || id('songChart').hidden) return;
    var live = !viewing && (shown() !== now.next || !now.next), t = live ? Clock.read() : 0;
    // Live turns back at the end of a part that repeats. The phone hears of it a moment later, so it turns by itself.
    var turn = live && plays() && app.state.looping;
    // Without news the clock runs on for 0.6 seconds, so a page that stood still can come that far past the turn.
    if (!turn || t < turn[1]) drawn.near = turn && t >= turn[1] - Math.max(1, app.state.tempo / 80);
    else if (drawn.near && t < turn[1] + 2) t -= turn[1] - turn[0];
    if (!band && id('songNeedle')) {
      var start = drawn.lines[0], running = plays() || takePhase() !== 'idle';
      id('songNeedle').style.left = Math.min(100,Math.max(0,100*(t-start)/(chart.end-start))) + '%';
      if (drawn.running !== running) {
        drawn.running = running;
        id('passage').classList.toggle('running',running);
        id('railWave').classList.toggle('monitor',running);
        var row = id('passage').querySelectorAll('.sections button, .range-actions button');
        if (running && Array.prototype.indexOf.call(row, document.activeElement) >= 0) id('play').focus({preventScroll:true});  // That is Stop now.
        Array.prototype.forEach.call(row, function(el) { el.disabled = running; });
      }
      var words = !running ? drawn.range : /^(playing|review)$/.test(takePhase()) ? 'Keep or redo the take first' :
        Song.part() ? 'Stop to change the part' : 'Stop to choose a part';
      if (id('rangeText').textContent !== words) id('rangeText').textContent = words;
      id('repeat').disabled = running || !app.state.can_rehearse || !linked;
      id('repeat').setAttribute('aria-pressed', String(Boolean(running && app.state.looping)));
    }
    if (!band && takePhase() === 'idle' && !plays() && Song.part()) t = Song.part().start;
    var coming = live && now.active && now.active.coming;
    if (coming && t >= coming.beat) {
      var better = charts[chart.rendition + ' ' + coming.rev];
      if (better && better !== chart) { now.active.rev = coming.rev; now.active.coming = null; return use(better); }
    }
    var i = first(chart.chords, t), current = chart.chords[i] && chart.chords[i][0] <= t + .001 ? chart.chords[i] : null;
    var countIn = !band && takePhase() === 'countIn', waits = t < chart.start && (viewing || !plays()) && !countIn;
    // Nothing counts before the song plays, so the chord it starts with shows.
    if (waits) { i = chart.chords.indexOf(chart.chords.filter(function(c) { return c[2] >= 0; })[0]); current = chart.chords[i]; }
    // After the count-in comes the first chord itself.
    var next = chart.chords[current && !countIn ? i + 1 : i], part = chart.sections[first(chart.sections, t)];
    var after = chart.sections[first(chart.sections, t) + 1], m = barAt(t), ends = next ? next[0] : 0;
    // After the last bar of a part that repeats comes its first one.
    var loop = live && plays() && !countIn && app.state.looping;
    if (loop && t >= loop[0] - .02 && t < loop[1]) {
      if (!next || next[0] >= loop[1] - .02) { next = chart.chords[first(chart.chords, loop[0])]; ends = loop[1]; }
      if (!after || after[0] >= loop[1] - .02) after = [loop[1], 0, 'Again'];
    }
    var counting = countIn || t < chart.start, over = t >= chart.end, pulse = chart.bar / chart.pulse;
    var left = 0;
    if (counting) {
      // While a take counts in, this is the only number on the screen: beats until the first chord.
      var before = countIn ? Math.max(0, (app.countEnd - Date.now()) / 1000 * app.state.tempo / 60) : 0;
      left = Math.ceil(before + Math.max(0, chart.start - t) / pulse - .05);
    }
    var big = counting && !waits ? left > 0 ? String(left) : label(current) : over ? '—' : label(current);
    var here = waits ? 'Starts with' : counting ? 'Count-in' : over ? 'End' : (part ? part[2] + ' / ' : '') + 'Bar ' + barNumber(m);
    if (bare()) {
      var instead = meanwhile();
      if (!countIn) { here = instead[0]; big = instead[1]; }
      put('map', instead[2]);
    }
    put('nowChord', nameHtml(big));
    var dotted = (waits || !counting && !over) && unsure(current);
    var style = (waits ? 'quiet' : '') + (dotted ? ' maybe' : '');
    if (drawn.style !== style) { drawn.style = style; id('nowChord').className = style; }
    setText('where', here);
    put('nextChord', nameHtml(label(next)));
    var maybe = unsure(next);
    if (drawn.maybe !== maybe) { drawn.maybe = maybe; id('nextChord').className = maybe ? 'maybe' : ''; }
    var bars = after ? Math.ceil((after[0] - t) / chart.bar - .001) : 0;
    setText('nextPart', counting && part ? part[2] : after ? after[2] + ' in ' + bars + (bars === 1 ? ' bar' : ' bars') : '');
    var soon = Boolean(next && plays() && live && ends - t <= 1.5 * pulse);
    if (drawn.soon !== soon) { drawn.soon = soon; id('nextBox').classList.toggle('soon', soon); }
    var state = stateText(live);
    setText('songState', state);
    if (!band) {  // Stop keeps its place in the bottom row, so the other song starts from up here.
      id('songStart').hidden = Boolean(viewing) && !plays();  // Play below starts it.
      var asks = plays() && sure === (viewing ? viewing.rendition : 'start');
      setText('songStart', viewing ? asks ? 'Switch?' : 'Play this' : asks ? 'Restart?' : 'To start');
      id('songStart').classList.toggle('call', Boolean(viewing));
      id('songStart').setAttribute('aria-label', viewing ? asks ? 'Switch to this song?' : 'Play this song' : asks ? 'Restart the song?' : 'To the start of the song');
    }
    if (part && drawn.section !== part[2] && plays()) { drawn.section = part[2]; say(part[2]); }
    var into = t < chart.start ? ((t - chart.start) % chart.bar + chart.bar) % chart.bar : t - drawn.lines[m];  // Lit in the count-in too.
    var beat = plays() && live ? Math.floor(into / pulse + .0001) % chart.pulse : -1;
    if (drawn.beat !== beat) {
      drawn.beat = beat;
      for (var k = 0; k < id('beats').children.length; k++) id('beats').children[k].className = k === beat ? 'lit' : '';
    }
    var at = t < chart.start ? plays() ? -2 : -1 : m;  // The count-in is a place of its own: a small phone scrolls to its number.
    if (drawn.bar !== at) {
      var old = id('map').querySelector('.at'), cell = id('bar' + at);  // fit() forgets the number.
      if (old) { old.classList.remove('at'); old.removeAttribute('aria-current'); }
      if (cell) { cell.classList.add('at'); cell.setAttribute('aria-current', 'true'); }
      drawn.bar = at;
      if (drawn.probe && Math.abs(id('mapProbe').offsetWidth / 100 - drawn.probe) > .02) { fit(); drawn.bar = at; }  // The phone's text size changed.
      if (follow) center(cell);
    }
  }
  function center(cell) {
    if (sheet()) return;  // It hides the bars, and stays where the player reads.
    var box = id('map'), start = box.offsetTop;
    if (id('songChart').classList.contains('flow')) {
      box = id('songChart');
      if (plays() || !wave && cell && cell !== id('bar0')) box.scrollTop = start + (cell ? cell.offsetTop : 0) - drawn.top;
      // The title, as far as the whole first chord leaves it room. A part that was just opened stays where it was tapped.
      else if (!wave) box.scrollTop = start + drawn.below - box.clientHeight;
    } else if (cell) {
      var head = cell.previousElementSibling, top = cell.offsetTop;
      while (head && head.offsetTop === cell.offsetTop) head = head.previousElementSibling;
      box.scrollTop = head && head.tagName === 'H2' ? head.offsetTop : top;
    } else if (!plays()) box.scrollTop = 0;
    want = box.scrollTop;
  }
  // Where the whole chart scrolls, an open panel comes into sight below the chord. Closed, the chart is back at its place.
  function reveal(place) {
    var page = id('songChart');
    if (sheet()) page.scrollTop = id('panel').offsetTop - drawn.top; else if (!plays()) page.scrollTop = place;
    want = page.scrollTop;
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
  // What sounds different from the recording, in a word or two.
  function changed() {
    var muted = (chart.mute || []).length === 1 ? STEMS.filter(function(n) { return n.toLowerCase() === chart.mute[0]; })[0] : '';
    return [muted ? muted + ' off' : (chart.mute || []).length ? chart.mute.length + ' off' : '',
      chart.shift ? 'Pitch ' + (chart.shift > 0 ? '+' : '−') + Math.abs(chart.shift) : '',
      now.active && now.active.follows && now.active.rendition === chart.rendition && Math.abs(app.state.tempo - chart.bpm) >= .5 ?
        Math.round(app.state.tempo) + ' BPM' : ''].filter(Boolean).join(', ');
  }
  // Close takes the place of the name, so the button keeps its size under the finger.
  function tool(name, opens, text, more) {
    var on = panel === opens;
    return '<button id="' + name + '" data-act="' + opens + '" aria-expanded="' + on + '"' + (more || '') + '><span' + (on ? ' class="off"' : '') + '>' + text +
      '</span><span' + (on ? '' : ' class="off"') + '>Close</span></button>';
  }
  function tools() {
    if (!root || !chart) return;
    var by = shift();
    var html = (follow ? '' : '<button id="tFollow" data-act="follow" class="call">Follow</button>') +
      tool('tShift', 'reading', bare() ? 'My view' : '<small>My view</small>In ' + readKey(by));
    if (!band && editing) html += '<button id="tEdit" data-act="editing" aria-pressed="true">Done</button>';
    if (!band) html += tool('tBalance', 'balance', 'Balance', ' aria-controls="balance"') +
      tool('tSound', 'sound', changed() ? '<small>Song settings</small>' + changed() : 'Song settings');
    put('tools', html);
    id('map').hidden = sheet();
    id('panel').hidden = !sheet();
    id('songChart').classList.toggle('open', sheet() && !plays());
    balance();
  }
  // It takes the place of the bars. Balance only lies over them.
  function sheet() { return Boolean(panel) && panel !== 'balance'; }
  // Replaces the content only when it changed, and keeps the scroll position and the focused control.
  function put(name, html) {
    if (drawn[name + 'Html'] === html) return;
    drawn[name + 'Html'] = html;
    var box = id(name), top = box.scrollTop, had = document.activeElement;
    var key = had && box.contains(had) ? JSON.stringify(had.dataset) : null;
    box.innerHTML = html;
    box.scrollTop = top;
    if (!key) return;
    // The same button, else one of the same row, else the first one that stands here now.
    var all = Array.prototype.slice.call(box.querySelectorAll('button:not(:disabled)'));
    var next = all.filter(function(b) { return JSON.stringify(b.dataset) === key; })[0] ||
      had.dataset.value && all.filter(function(b) { return b.dataset.value === had.dataset.value; })[0] || all[0];
    if (next) next.focus({preventScroll:true});
  }
  // The control that was tapped is gone, so a keyboard goes on at the one that counts now.
  function land(el) {
    var at = document.activeElement;
    if (el && (!at || at === document.body || !at.offsetParent)) el.focus({preventScroll:true});
  }
  function save() { try { localStorage.setItem('stagerig_reading', JSON.stringify(mine)); } catch (e) {} build(); }
  function open(name) {
    if (!sheet()) drawn.place = id('songChart').scrollTop;
    panel = panel === name ? '' : name; edit = others = takes = null;
    if (!band) app.recordOpen = false;
    dock(); drawPanel(); tools(); fit(); paint(); reveal(drawn.place);
  }

  // --- The panels: my view, more, one chord, the key ---
  function choice(name, on, data, off) { return '<button ' + data + ' aria-pressed="' + on + '"' + (off ? ' disabled' : '') + '>' + name + '</button>'; }
  function group(title, columns, buttons) { return (title ? '<h2>' + title + '</h2>' : '') + '<div class="acts ' + columns + '">' + buttons + '</div>'; }
  function stepper(title, value, act) {
    return group(title, '', '<button data-act="' + act + '" data-step="-1" aria-label="Lower">−</button><output class="num">' + value +
      '</output><button data-act="' + act + '" data-step="1" aria-label="Higher">+</button>');
  }
  function drawPanel() {
    if (!root || !chart) return;
    var html = '', k;
    if (panel === 'reading') {
      html = group('Instrument', 'four', INSTRUMENTS.map(function(n, i) { return choice(n[0], i === mine.instrument, 'data-act="instrument" data-value="' + i + '"'); }).join('')) +
        stepper(band ? 'Capo for this song' : 'Shift or capo, changes only the chords', capo(), 'capo') +
        (bare() ? '' : '<p class="note">Sounds in ' + readKey(0) + '. You read ' + readKey(shift()) + '.</p>') +
        group('Chord names', 'three', STYLES.map(function(s) { return choice(s, s === mine.style, 'data-act="style" data-value="' + s + '"'); }).join(''));
      if (!band) html += group('', 'one', choice('Match my keyboards', mine.match, 'data-act="match"'));
    } else if (panel === 'edit') {
      var made = [0, 0, edit.root, edit.bass, edit.quality, 0], pulse = chart.bar / chart.pulse;
      html = '<div class="pick-head"><span><small>Bar ' + barNumber(barAt(edit.bar)) + ', beat ' + (Math.round((edit.from - edit.bar) / pulse) + 1) +
        '</small><b>' + nameHtml(label(made)) + '</b></span><button data-act="cancelEdit">Cancel</button><button data-act="saveEdit" class="primary">Save</button></div>';
      var beats = '', roots = '', basses = '';
      for (k = 0; k < chart.pulse; k++) beats += choice(k + 1, Math.abs(edit.from - edit.bar - k * pulse) < .01, 'data-act="from" data-value="' + (edit.bar + k * pulse) + '"');
      for (k = 0; k < 12; k++) {
        roots += choice(pitchName(k), edit.root === k, 'data-act="root" data-value="' + k + '"');
        basses += choice(pitchName(k), edit.bass === k, 'data-act="bass" data-value="' + k + '"');
      }
      html += group('Starts on beat', 'four', beats) + group('Chord', 'six', roots) +
        group('', 'five', TYPES.map(function(q) { return choice(SUFFIX[q].replace('b', '♭') || 'major', edit.quality === q, 'data-act="quality" data-value="' + q + '"'); }).join('')) +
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
      var muted = wished().mute || chart.mute || [], pitch = wishedPitch(), meter = chart.meter.join('/'), factor = chart.factor || 1, line = rowOf(chart.rendition);
      if (chart.full && chart.full !== chart.title) html += '<p class="note">' + esc(chart.full) + '</p>';
      if (chart.timing) html += '<p class="note timing">' + Object.keys(chart.timing).map(function(k) {
        return esc(PHASES[k] || k) + ' ' + Number(chart.timing[k]).toFixed(1) + 's';
      }).join(' / ') + '</p>';
      if (line || active) html += group('', line && active ? 'two' : 'one', (line ? '<button data-act="wrong" aria-expanded="' + Boolean(others) + '">Wrong song?</button>' : '') +
        (active ? '<button data-act="close">Close song</button>' : ''));
      if (others) html += otherRows();
      if (!chart.draft) html += group('', 'one', button('editing', 'Edit chords'));
      if (studio().stems !== false) html += group('Mute in the track', 'five', STEMS.map(function(n) {
        return choice(n, muted.indexOf(n.toLowerCase()) >= 0, 'data-act="mute" data-value="' + n.toLowerCase() + '"');
      }).join(''));
      if (!chart.draft) html += group('Practice tempo', 'four',
        '<button data-act="speed" data-value="slow">90%</button><button data-act="speed" data-value="-2">−2 BPM</button>' +
        '<button data-act="speed" data-value="2">+2 BPM</button><button data-act="speed" data-value="original">Original</button>');
      html += stepper('Track pitch, changes the sound', (pitch > 0 ? '+' : '') + pitch, 'pitch');
      html += chart.draft ? '<p class="note">' + (bare() ? 'Its tempo, bars and key can be changed when the chords are there.' :
        'Its chords, tempo, bars and key can be changed when Live stops.') + '</p>' :
        group('BPM wrong?', 'three', choice('Half', false, 'data-act="factor" data-value="0.5"', factor <= .5) +
          choice('Double', false, 'data-act="factor" data-value="2"', factor >= 2) +
          choice('Steady tempo', chart.lock !== false, 'data-act="lock"')) +
        group('Bar 1 in the wrong place?', 'two', '<button data-act="move" data-value="-1">Earlier</button><button data-act="move" data-value="1">Later</button>') +
        group('Beats in a bar', 'three', ['3/4', '4/4', '6/8'].map(function(v) { return choice(v, meter === v, 'data-act="meter" data-value="' + v + '"'); }).join('')) +
        group('', chart.tier === 'fast' && active ? 'three' : chart.tier === 'fast' || active ? 'two' : 'one', '<button data-act="keyPanel">Wrong key? ' + readKey(0) + '</button>' +
          (chart.tier === 'fast' ? '<button data-act="refine">Refine to Pro chords</button>' : '') +
          (active ? choice('Follow Live’s tempo', Boolean(active.follows), 'data-act="followTempo"') : ''));
      var file = '/api/songs/file?r=' + chart.rendition + '&as=';
      html += '<h2>Export</h2><div class="acts' + (chart.draft ? ' one' : '') + '"><a href="' + file + 'wav" download>Audio (WAV)</a>' + (chart.draft ? '' :
        '<a href="' + file + 'chordpro" download>Chords (ChordPro)</a><a href="' + file + 'text" download>Chords (text)</a>') + '</div>';
      if (library && library.local) html += group('', 'one', '<button data-act="reveal">Show file on this PC</button>');
      var held = takes && takes.rendition === chart.rendition, asked_now = sure === 'gone:' + chart.rendition;
      html += '<p class="note leaves"><span>' + LEAVES + ' ' + AGAIN + '</span>' + (held ? '<span>' + esc(takes.text) + '</span>' : '') + '</p>' +
        group('', 'one', button('gone', held ? 'Delete anyway' : asked_now ? 'Delete?' : 'Delete song', chart.rendition, held || asked_now ? 'ask' : '', chart.title));
    }
    put('panel', html);
  }
  function pickBar(beat) {
    var c = chart.chords[first(chart.chords, beat)] || [0, 0, chart.tonic, chart.tonic, 'maj', 0];
    var tone = c[2] < 0 ? chart.tonic : c[2];
    edit = {bar:beat, from:beat, root:tone, bass:c[3] < 0 ? tone : c[3], quality:c[4]};
    panel = 'edit'; drawPanel(); tools(); fit(); id('panel').scrollTop = 0; reveal();
    land(id('panel').querySelector('button'));
  }
  function closeEdit() {
    if (!edit) return;  // Closed while the PC answered.
    var cell = id('bar' + barAt(edit.bar)); panel = ''; edit = null; tools(); fit(); paint(); land(cell);
  }

  // --- Commands ---
  // twice: ask once more if no answer came. Only for a body with a tap, which the PC does not carry out again.
  function send(url, body, twice) {
    var tapped = Date.now();
    return request(url, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)}).then(function(r) {
      if (!r.ok && r.error.details && r.error.details.agree) return r;  // A question
      if (!r.ok) { notify(errorText(r)); return null; }
      if (r.home) keep(r.home);
      if (r.places) places = r.places;
      if (r.chart) charts[r.chart.rendition + ' ' + r.chart.rev] = r.chart;
      if (r.song) onNow(r.song); else list();
      return r;
    }).catch(function() {
      if (twice) return send(url, body);
      notify(unanswered(tapped));
      return null;
    });
  }
  // The PC knows a tap by its number, so one whose answer got lost can be sent once more and counts once.
  function post(body) { return send('/api/songs', body, Boolean(body.tap)); }
  function tapId() { return Math.random().toString(36).slice(2); }
  function empty() {
    typed = ''; hits = null; ideas = [];
    clearTimeout(ideaTimer);
    if (!band && root) { id('songInput').value = ''; if (id('songLoad')) ready(); }
  }
  // Everything the player wants to have goes through here: the PC finds it, downloads it and puts it into the open set.
  function grab(what) {
    empty(); opened = unsent = ''; others = null; viewing = null;
    id('songInput').blur();
    go('list');
    id('lists').scrollTop = 0;  // The new row is on top.
    what.do = 'grab'; what.tap = tapId();
    return post(what).then(function(r) {
      if (!r && what.text) { unsent = what.text; giveBack(); }
      return r;
    });
  }
  // A title that did not arrive comes back into its field until it is sent or changed, so nobody has to type it again.
  function giveBack() {
    away();
    if (!unsent || !root || band || view !== 'list' || id('songInput').value) return;
    id('songInput').value = typed = unsent;
    ready();
  }
  function wishedPitch() { var w = wished(); return w.pitch === undefined ? chart.shift || 0 : w.pitch; }
  // The row of a version. The PC names the row of the song that is on: Live may still play its first recording there.
  function rowOf(rendition) {
    var on = now.active && now.active.rendition === rendition && now.active.item;
    return library && library.set.songs.filter(function(s) { return s.rendition === rendition || s.id === on; })[0];
  }
  function isOn(s) { return Boolean(now.active && (s.id === now.active.item || s.rendition && s.rendition === now.active.rendition)); }
  function read(rendition) {
    var s = rowOf(rendition);
    viewing = now.active && now.active.rendition === rendition ? null : {rendition:rendition, rev:'', waits:s && s.draft ? s.id : ''};
    if (viewing) delete charts[rendition + ' '];  // Another phone may have corrected it.
  }
  function openChart(rendition) {
    read(rendition);
    opening = true;
    pick();
  }
  function play(item, way) { return post({do:'play', item:item, go:way || 'play', tap:tapId()}); }
  // A changed song takes a while to be made. Taps until then add to the first one. It ends with its request: cancelled,
  // failed, or on the screen.
  function wished() {
    if (!wish || !chart || wish.of !== chart.rendition) return {};
    var mine = now.next && now.next.id === wish.id && now.next.phase !== 'failed';
    return !wish.id || mine || (shown() || wish).rendition !== wish.of ? wish.want : {};
  }
  function change(wanted) {
    var all = Object.assign({}, wished(), wanted), of = chart.rendition;
    var made = wish = {id:'', of:of, rendition:of, title:chart.title, want:all};
    post({do:'change', rendition:of, want:all, tap:tapId()}).then(function(r) {
      if (r) made.id = r.id; else if (wish === made) wish = null;
      drawPanel();
    });
    drawPanel();
  }
  function correct(body) {
    body.rendition = chart.rendition; body.rev = chart.rev;
    return post(body).then(function(r) { if (r) { if (r.rev) { if (viewing) viewing.rev = r.rev; fetchChart(chart.rendition, r.rev); } pick(); } return r; });
  }
  function activate() {
    var next = now.next;
    if (next.source === 'setlist') return play(next.item);
    post({do:'activate', id:next.id, agree:next.code});
  }
  function tapBar(beat) {
    if (linked && viewing && !plays()) return notify('Tap Play first. Then tap a bar to jump there.');
    if (!linked || !now.active || shown() !== now.active) return;
    var take = takePhase();
    if (take === 'recording' || take === 'countIn') return notify('Stop recording first.');
    var cell = id('bar' + barAt(beat));
    if (plays() && asked === beat && Date.now() - askedAt < 400) return;  // A double tap is no answer.
    if (plays() && asked !== beat) {
      ask();
      asked = beat; askedAt = Date.now(); cell.classList.add('asked');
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
  // Another song, or this one from the start, would cut off what plays, so that takes a second tap, and not the
  // second one of a double tap.
  function agreed(v, always) {
    if ((always || plays()) && sure !== v) {
      sure = v; sureAt = Date.now(); list(); paint();
      clearTimeout(sureTimer); sureTimer = setTimeout(function() { sure = ''; list(); drawPanel(); }, 2500);
      return false;
    }
    if (sure && Date.now() - sureAt < 400) return false;
    sure = '';
    return true;
  }
  var ACTS = {
    follow: function() { setFollow(true); },
    style: function(v) { mine.style = v; save(); },
    reading: function() { open('reading'); },
    sound: function() { open('sound'); },
    keyPanel: function() { open('key'); },
    balance: function() { open('balance'); },
    mixer: function() {
      id('tabMix').click();
      var fader = document.querySelector('[data-role=backing] [role=slider]');
      if (fader) fader.closest('.ch-strip').scrollIntoView({block:'nearest', inline:'nearest'});
      (fader || id('tabMix')).focus({preventScroll:true});
    },
    repeat: function() { preview(true); },
    nudge: function(v, b) {
      var lines = drawn.lines, step = Number(b.dataset.step);
      var left = barAt(part.start), right = barAt(part.end - .02) + 1;
      if (edgeSide === 'from') left = Math.max(0, Math.min(right - 1, left + step));
      else right = Math.min(lines.length, Math.max(left + 1, right + step));
      choosePart(boundary(left), boundary(right));
      var again = root.querySelector('[data-act=nudge][data-step="' + step + '"]');
      if (again) again.focus({preventScroll:true});
    },
    editing: function() { editing = !editing; panel = ''; build(); land(editing ? id('map').querySelector('.bar') : id('tSound')); },
    section: function(v) {
      var s = chart.sections[v];
      if (!wave) turned = performance.now();
      wave = true;
      choosePart(s[0], s[1]);
    },
    whole: function() { wave = false; choosePart(drawn.lines[0], chart.end); },
    instrument: function(v) { mine.instrument = Number(v); save(); },
    match: function() { mine.match = !mine.match; save(); },
    capo: function(v, b) {
      var n = Math.max(-11, Math.min(11, capo() + Number(b.dataset.step)));
      delete mine.capo[chart.rendition];
      if (n) mine.capo[owner(chart)] = n; else delete mine.capo[owner(chart)];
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
      var muted = (wished().mute || chart.mute || []).slice(), i = muted.indexOf(v);
      if (i < 0) muted.push(v); else muted.splice(i, 1);
      change({mute:muted.sort()});
    },
    pitch: function(v, b) { change({pitch:Math.max(-12, Math.min(12, wishedPitch() + Number(b.dataset.step)))}); },
    factor: function(v) { change({factor:Math.max(.5, Math.min(2, (chart.factor || 1) * Number(v)))}); },
    lock: function() { change({lock:chart.lock === false}); },
    move: function(v) { change({move:Math.max(-8, Math.min(8, (wished().move || 0) + Number(v)))}); },  // The PC counts from the version on the screen.
    meter: function(v) { change({meter:v.split('/').map(Number)}); },
    refine: function(v) { post({do:'refine', rendition:v || chart.rendition}); },
    // Quick taps add up: each one counts from the tempo that the one before has asked for.
    speed: function(v) {
      var take = takePhase(), of = chart.rendition, follows = !viewing && now.active && now.active.follows;
      if (take !== 'idle') return notify(take === 'recording' || take === 'countIn' ? 'Stop recording first.' : 'Keep or redo the take first.');
      if (viewing && plays()) return notify('Stop playback first.');
      if (v === 'original' && !follows) { hurry = aim = null; return; }  // It has its own tempo.
      var waits = hurry && hurry.of === of && (!hurry.due || hurry.due === after), recent = waits ? hurry : aim && aim.of === of && Date.now() - aim.at < 1500 && aim;
      var bpm = v === 'original' ? chart.bpm : v === 'slow' ? chart.bpm * .9 : (recent ? recent.bpm : follows ? app.state.tempo : chart.bpm) + Number(v);
      if (follows) { aim = {of:of, bpm:bpm, at:Date.now()}; return perform({type:'setTempo', bpm:bpm, rendition:of}); }
      if (waits) { hurry.bpm = bpm; return; }
      // Only a recording that follows Live gets slower with it, so that comes first, and before it the song itself.
      var mine = hurry = {of:of, bpm:bpm};
      function end() { if (hurry === mine) hurry = null; }
      function follow() {
        mine.due = null;
        if (hurry === mine) post({do:'follow', on:true}).then(function(r) { if (!r) end(); drawPanel(); });
      }
      setTimeout(end, viewing ? 30000 : 10000);
      if (viewing) { Song.openThen(follow); mine.due = after; } else follow();  // Panic takes back what is due, and the next tap asks again.
    },
    followTempo: function() { post({do:'follow', on:!now.active.follows}).then(drawPanel); },
    close: function() { panel = ''; post({do:'close'}); },
    gone: function(v) {
      var held = takes && takes.rendition === v ? takes : null, name = chart.title;
      if (held ? Date.now() - held.at < 400 : !agreed('gone:' + v, true)) {
        drawPanel();
        return say(held ? '' : 'Delete ' + name + '? ' + LEAVES + ' ' + AGAIN);
      }
      send('/api/songs', {do:'delete', rendition:v, agree:held ? held.agree : '', tap:tapId()}, true).then(function(r) {
        takes = r && !r.ok ? {rendition:v, agree:r.error.details.agree, text:errorText(r), at:Date.now()} : null;
        if (takes) say(takes.text);
        if (r && r.ok) { panel = ''; viewing = null; go('list'); say('Deleted ' + name + '.'); }
        drawPanel();
      });
    },
    reveal: function(v) { send('/api/songs/pc', {do:'reveal', rendition:v || chart.rendition}); },
    // The list and its sheets
    back: function() { viewing = null; opened = ''; others = null; go('list'); pick(); },
    menu: function() { go('menu'); },
    row: function(v) {
      var s = library.set.songs.filter(function(s) { return s.id === v; })[0];
      if (s && s.state === 'offline') return openChart(isOn(s) ? now.active.rendition : s.rendition);
      opened = opened === v ? '' : v; others = null;
      if (opened) find(v);
      list();
    },
    get: function(v) { grab({item:v}); },
    idea: function(v) { grab({text:v}); },
    wrong: function() { if (others) { others = null; return drawPanel(); } find(rowOf(chart.rendition).id); },
    choice: function(v) { grab({item:opened || rowOf(chart.rendition).id, choice:v}); },
    play: function(v) {
      if (justTurned()) return;
      if (agreed(v)) play(v);
    },
    stop: function() { if (!justTurned()) takeCommand('stop'); },
    out: function(v) { opened = ''; back = performance.now(); setTimeout(list, 9000); changeSet('remove', {item:v}); },
    cancel: function() { post({do:'cancel', id:now.next.id}); },
    activate: activate,
    offer: function(v) {
      if (v === 'online') return send('/api/songs/pc', {do:'online', on:true});
      post({do:v === 'full_mix' ? 'full_mix' : 'retry', id:now.next.id});
    },
    parts: function() { app.tab = 'setlist'; render(); },
    check: function() { post({do:'check'}); },
    stopStage: function() { post({do:'stop_stage'}); },
    stopWork: function() { post({do:'stop_work'}); },
    prepare: function() { go('list'); post({do:'prepare', set:library.set.id}); },
    stage: function() { go('list'); post({do:'stage', set:library.set.id}); },
    take: function() { places = null; charts_only = false; go('take'); post({do:'take', set:library.set.id}).then(function(r) { if (r && !r.places) go('list'); }); },
    openSet: function() { places = null; go('open'); post({do:'open'}).then(function(r) { if (r && !r.places) go('list'); }); },
    chartsOnly: function(v) { charts_only = Boolean(v); list(); },
    place: function(v) { go('list'); post({do:'take', set:library.set.id, place:v, charts:charts_only}); },
    found: function(v) { go('list'); post({do:'open', found:v}); },
    // Lists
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
    undoSet: function() { back = 0; changeSet('undo', {no:library.undo.no}); },
    nameSet: function() {
      naming = true; picked = '';
      empty(); go('edit');
      var input = id('songInput');
      input.value = library.set.name;
      input.focus(); input.select();
    },
    keepName: function() { naming = false; empty(); go('edit'); if (root) land(root.querySelector('#lists button')); },
    deleteSet: function() { changeSet('delete').then(function(r) { if (r && view === 'edit') go('sets'); }); },
    pcPanel: function() { pc = null; go('pc'); loadPc(); },
    pc: function(v, b) {
      var i = v.indexOf(':'), what = i < 0 ? v : v.slice(0, i), body = {do:what};
      if (what === 'online') body.on = !pc.studio.online;
      if (what === 'remove') {
        body.rendition = v.slice(i + 1); body.wav = true;
        var words = sure === v ? '' : b.getAttribute('aria-label') + '? ' + AGAIN;
        if (!agreed(v, true)) return say(words);
      }
      send('/api/songs/pc', body).then(loadPc);
    }
  };
  // What else was found for the words of a row.
  function find(item) {
    var chartOf = view === 'chart' && chart;
    post({do:'others', item:item}).then(function(r) {
      if (!r || (view === 'chart' ? chart !== chartOf : opened !== item)) return;
      others = r.choices;
      if (view === 'chart') drawPanel(); else list();
    });
  }
  function loadPc() { request('/api/songs/pc').then(function(p) { pc = p; list(); }).catch(function() {}); }

  // --- The list, and the sheets that replace it ---
  // of: the song, for a screen reader that hears only the button.
  function button(act, name, value, cls, of) {
    return '<button data-act="' + act + '"' + (value === undefined ? '' : ' data-value="' + esc(value) + '"') + (cls ? ' class="' + cls + '"' : '') +
      (of ? ' aria-label="' + esc(name + ' ' + of) + '"' : '') + '>' + name + '</button>';
  }
  function status(s, on) {
    var next = now.next;
    if (next && next.phase === 'loading' && next.rendition && next.rendition === s.rendition) return 'Opening in Live';
    if (on && !s.why) return plays() ? 'Playing' : 'Ready in Live';
    return s.why || (s.draft ? soFar(s) : s.joining ? 'Adding to Live' : s.check ? 'Check your chords' : ROWS[s.state] || '');
  }
  // Which recording of the song it is. "Live" alone would read like Ableton Live.
  function recording(s) { return (s.kind || '').replace(/live$/i, '$& version'); }
  function facts(s) { return [recording(s), s.artist, pretty(s.key || ''), s.bpm ? Math.round(s.bpm) + '\u00a0BPM' : ''].filter(Boolean).join(', '); }
  // One song: its name, one line that says what happens to it, and the one thing to do next.
  function row(s) {
    var job = jobOf(s.id, s.rendition), ready = s.state === 'offline', far = '<span class="num' + (ready ? '' : ' percent') + '" data-work="percent"></span>';
    var on = isOn(s), act = '', meta = facts(s), stuck = '';
    // What keeps the chords of a song from coming stands below it, with the way to go on. The song itself can play.
    if (ready && s.why && OFFERS[s.offer]) {
      stuck = line('<small>' + esc(s.why) + '</small>', button('refine', OFFERS[s.offer], s.rendition, '', s.title), 'bad');
      s = Object.assign({}, s, {why:''});
    }
    var text = job ? '<span data-work="text"></span>' + (ready ? ' ' + far : '') : esc(status(s, on));
    if (job && !ready) act = far;
    else if (ready) act = on && plays() ? button('stop', 'Stop', s.id, 'do', s.title) : button('play', plays() && sure === s.id ? 'Switch?' : 'Play', s.id, 'do', s.title);
    else if (s.offer === 'online') act = library.local ? button('offer', 'Turn on', 'online', 'do') : '';
    else if (s.state === 'failed' && !s.offer) act = opened === s.id ? '' : button('row', 'Versions', s.id, 'do', s.title);
    else if (s.state !== 'waiting' && s.state !== 'working') act = button('get', s.state === 'failed' ? 'Try again' : 'Get', s.id, 'do', s.title);
    // What Live asks after Play stands right below the song.
    var ask = asks(s);
    if (ask) act = '';
    return '<div class="row' + (on ? ' on' : '') + (s.why ? ' bad' : '') + '"' + (job ? ' data-job="' + esc(job.id) + '"' : '') + '><button class="pick" data-act="row" data-value="' + esc(s.id) + '"' +
      (ready ? '' : ' aria-expanded="' + (opened === s.id) + '"') + '><b class="name">' + esc(s.title) + '</b><small>' +
      esc(meta) + (meta && text ? '<br>' : '') + (text ? '<span class="state">' + text + '</span>' : '') + '</small></button>' + act +
      (job ? '<i class="work" data-work="bar" role="progressbar" aria-label="' + esc(s.title) + '" aria-valuemin="0" aria-valuemax="100"></i>' : '') + '</div>' + stuck + (ask ? pending(now.next, true) : '') + (opened === s.id ? drawer(s) : '');
  }
  function question() { var next = now.next; return next && next.source === 'player' && next.phase !== 'loading' ? next : null; }
  function asks(s) { var next = question(); return Boolean(next && next.rendition && next.rendition === s.rendition); }
  function otherRows() {
    return others.length ? '<h2>Other versions</h2>' + others.map(function(c) {
      return '<div class="row"><button class="pick" data-act="choice" data-value="' + esc(c.id) + '"><b>' + esc(c.title) + '</b><small>' +
        esc([c.artist, time(c.seconds)].filter(Boolean).join(', ')) + '</small></button></div>';
    }).join('') : '<p class="note">Nothing else was found. Type it again with the artist, or paste a link.</p>';
  }
  function drawer(s) {
    var busy = Boolean(jobOf(s.id)) || s.state === 'waiting';
    return '<div class="drawer">' + (others ? others.length || !busy ? otherRows() : '' : '<p class="note">Looking…</p>') +
      group('', 'one', button('out', busy ? 'Stop and take out' : 'Take out of the list', s.id)) + '</div>';
  }
  // How far each song is that the PC works on. Only these few places change, so nothing moves under a finger.
  function paintWork() {
    var jobs = now.jobs || [], loads = jobs.filter(function(j) { return j.kind === 'download'; }), w = loads[0], tab = id('tabSong'), percent = w ? w.percent : 0;
    if (tab) {
      // A result stays on the tab until the player looks, and one that failed is never hidden by the next one.
      loads.forEach(function(j) { if (awaited.indexOf(j.item) < 0) awaited.push(j.item); });
      if (library) awaited = awaited.filter(function(item) {
        var line = library.set.songs.filter(function(s) { return s.id === item; })[0], state = line && line.state;
        if (jobOf(item) || line && state !== 'offline' && state !== 'failed') return true;
        if (line) id('newsSay').textContent = line.title + (state === 'failed' ? ' did not download.' : ' is ready.');
        if (line && result !== 'failed') result = state === 'failed' ? 'failed' : 'ready';
        return false;
      });
      if (app.tab === 'song') result = '';
      setText('tabSong', 'Songs' + (percent ? ' ' + percent + '%' : result ? ' ' + result : ''));
      tab.classList.toggle('failed', result === 'failed');
      tab.classList.toggle('busy', Boolean(w));
      tab.style.setProperty('--work', percent / 100);
    }
    jobs.forEach(function(j) {
      var row = root && root.querySelector('.row[data-job="' + j.id + '"]');
      if (!row) return;
      row.querySelector('[data-work=text]').textContent = PHASES[j.stage] || '';
      row.querySelector('[data-work=percent]').textContent = j.percent ? j.percent + '%' : '';
      row.querySelector('[data-work=bar]').style.setProperty('--work', j.percent / 100);
      row.querySelector('[data-work=bar]').setAttribute('aria-valuenow', j.percent);
    });
  }
  function line(text, buttons, cls) { return '<div class="line' + (cls ? ' ' + cls : '') + '"><span>' + text + '</span>' + (buttons || '') + '</div>'; }
  // Another mix of a song, or one that Live has a question about.
  function pending(next, below) {
    var buttons = '', offer = OFFERS[next.offer];
    if (next.button) buttons += button('activate', esc(onward(next)), undefined, 'primary');
    if (offer && (next.offer !== 'online' || library && library.local)) buttons += button('offer', offer, next.offer);
    if (next.can_cancel) buttons += button('cancel', next.phase === 'failed' ? 'Close' : 'Cancel');
    return line((below ? '' : '<b>' + esc(next.title) + '</b><br>') + '<small>' + esc(next.text || PHASES[next.phase] || '') +
      (next.percent ? ' <span class="num">' + next.percent + '%</span>' : '') + '</small>', buttons, (next.phase === 'failed' ? 'bad' : '') + (below ? ' asks' : ''));
  }
  // Record opened this song, so it also goes on with the recording.
  function onward(next) { return after && after.rendition === next.rendition ? next.button.replace(/^Play\b/, 'Record') : next.button; }

  // --- Lists: open another one, make one, and change the open one ---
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
      if (root && id('songInput').value === typing) empty();  // Not what was typed since.
      if (library.undo) say(library.undo.text);
      if (missed) refresh(missed);
      list();
      return r;
    });
  }
  // The field on top takes a song or a name.
  function field() {
    var way = naming ? ['Name of the list', 'Save'] : view === 'sets' ? ['Name of a new list', 'Create'] : ['Type a song', 'Get'];
    id('songInput').placeholder = way[0];
    id('songInput').setAttribute('aria-label', way[1] === 'Get' ? 'Song title or link' : way[0]);
    id('songLoad').textContent = way[1];
    ready();
  }
  // The button by the field stands out once there is something to send.
  function ready() { id('songLoad').classList.toggle('primary', Boolean(id('songInput').value.trim())); }
  function submit(text) {
    if (!text) return;
    if (naming || view === 'sets') id('songInput').blur();
    if (naming) return changeSet('name', {name:text}).then(function(r) { if (r && naming) ACTS.keepName(); });
    if (view === 'sets') return changeSet('new', {name:text}).then(function(r) { if (r && view === 'sets') go('list'); });
    grab({text:text});
  }
  function two(n) { return n < 10 ? '0' + n : String(n); }
  // Always on top: where you are, Undo, and one line that keeps its height, so no row moves under the finger.
  function sheetTop(head, buttons, bold, hint, act) {
    // Among the lists only a deleted one comes back. Nobody would see a song move there.
    var late = saving && performance.now() - saving > 350, undo = view === 'edit' && !naming || library.undo && library.undo.deleted ? library.undo : null;
    var lead = late ? 'Saving…' : bold ? '<b>' + esc(bold) + '</b>' : undo ? esc(undo.text) : '';
    return '<div class="top"><div class="head">' + head + (undo ? button('undoSet', 'Undo') : '') + buttons + '</div><div class="guide"><span>' +
      (lead ? '<span>' + lead + '</span>' : '') + '<small>' + hint + '</small></span>' + (act || '') + '</div></div>';
  }
  function pickRow(s, nr, act, cls, cell) {
    return '<div class="row ' + cls + '"><button class="pick" data-act="' + act + '" data-value="' + esc(s.id) + '"' + (act === 'pickSong' ? ' aria-pressed="' + (s.id === picked) + '"' : '') +
      '><span class="nr num">' + nr + '</span><b class="name">' + esc(s.title) + '</b><small>' + esc(facts(s)) + '</small></button>' + cell + '</div>';
  }
  function editSheet() {
    var set = library.set, song = set.songs.filter(function(s) { return s.id === picked; })[0];
    if (!song) picked = '';  // The other phone took it out.
    var top = '<b>' + esc(set.name) + '</b>', done = button('editSet', 'Done');
    if (naming) return sheetTop(top, '', '', 'Type the new name.', button('keepName', 'Cancel')) + editRows(set, song);
    return sheetTop(top, done, song && song.title, song ? 'Tap Put here at its new place.' : set.total ? 'Tap a song to move it or take it out.' : 'The list is empty.',
      song ? button('outSong', 'Take out') : '') + editRows(set, song);
  }
  function editRows(set, song) {
    return set.songs.map(function(s, i) {
      return pickRow(s, two(i + 1), 'pickSong', 'edit', song && s !== song ?
        '<button class="put" data-act="putSong" data-value="' + i + '" aria-label="Put here: ' + esc(song.title) + ' becomes ' + two(i + 1) + '">Put here</button>' : '');
    }).join('') + '<div class="head"><b>This list</b></div>' + group('', 'two', button('nameSet', 'Rename') + button('deleteSet', 'Delete list'));
  }
  function setsSheet() {
    return sheetTop(button('menu', 'Back') + '<b>Lists</b>', '', '', 'Tap a list to open it.') + library.sets.slice().reverse().map(function(s) {
      var on = s.id === library.set.id;
      return '<div class="row' + (on ? ' on' : '') + '"><button class="pick" data-act="openList" data-value="' + esc(s.id) + '"><b>' + esc(s.name) + '</b><small>' +
        '<span class="num">' + s.total + '</span> ' + (s.total === 1 ? 'song' : 'songs') + (on ? ', <span class="state">open now</span>' : '') + '</small></button></div>';
    }).join('');
  }
  // Everything that is not needed for playing.
  function menuSheet() {
    var set = library.set, ready = set.songs.some(function(s) { return s.state === 'offline'; }), parts = (app.state.locators || []).length + (app.state.songs || []).length;
    function item(act, name, more) { return '<div class="row"><button class="pick" data-act="' + act + '"><b>' + name + '</b><small>' + more + '</small></button></div>'; }
    return sheetHead('Song list') + item('editSet', 'Edit the list', set.total ? 'Move songs or take them out' : 'Rename or delete it') +
      item('sets', 'Lists', library.sets.length > 1 ? esc(set.name) + ' is open' : 'A list for each show') +
      (set.missing ? item('prepare', 'Download what is missing', '<span class="num">' + set.missing + '</span> of <span class="num">' + set.total + '</span> songs') : '') +
      (ready ? item('stage', 'Put all songs into Live', 'As muted tracks, so each one starts at once') + item('take', 'Copy the list to a USB drive', 'With the audio and the charts') : '') +
      item('openSet', 'Open a list from a USB drive', 'The drive goes into the PC') +
      (parts ? item('parts', 'Sections of this Live set', 'Locators, notes and saved parts') : '') +
      (library.local ? item('pcPanel', 'This PC', 'Download tools, space and saved songs') : '');
  }

  function sheetHead(title) { return '<div class="head sheet">' + button(title === 'Song list' ? 'back' : 'menu', 'Back') + '<b>' + title + '</b></div>'; }
  function takeSheet() {
    var p = places, html = sheetHead('Copy to a USB drive');
    if (!p) return html + '<p class="note">Looking for drives on the PC…</p>';
    html += p.missing.length ? '<p class="note bad">Stays behind: ' + p.missing.map(function(m) { return esc(m.title) + ' (' + esc(m.why) + ')'; }).join(', ') + '</p>' :
      '<p class="note">All ' + p.total + ' songs are ready to copy.</p>';
    html += group('What to take', 'two', choice('Songs and charts<small>' + p.size + ' MB</small>', !charts_only, 'data-act="chartsOnly" data-value=""') +
      choice('Charts only<small>' + p.small + ' MB</small>', charts_only, 'data-act="chartsOnly" data-value="1"')) + '<h2>Where to put it, on the PC</h2>';
    var need = charts_only ? p.small : p.size;
    return html + p.drives.map(function(d) {
      var full = d.free < need;
      return '<div class="row"><button class="pick plain" data-act="place" data-value="' + esc(d.id) + '"' + (full ? ' disabled' : '') + '><b>' + esc(d.name) + '</b><small>' +
        (full ? 'Not enough space' : (d.free / 1000).toFixed(1) + ' GB free') + '</small></button></div>';
    }).join('') + (p.drives.length ? '' : '<p class="note">Plug a USB drive into the PC.</p>');
  }
  function found(f, lead) {
    return '<div class="row"><button class="pick plain" data-act="found" data-value="' + esc(f.id) + '"><b>' + lead + esc(f.name) + '</b><small>' + f.offline +
      ' of ' + f.total + ' songs, ' + esc(f.where) + '</small></button></div>';
  }
  function openSheet() {
    var html = sheetHead('Open a list');
    if (!places) return html + '<p class="note">Looking for drives on the PC…</p>';
    return html + (places.found.map(function(f) { return found(f, ''); }).join('') || '<p class="note">No list found. Plug the USB drive into the PC.</p>');
  }
  // Only on the PC itself: the download tools, online search and the songs on disk.
  var AGAIN = 'To play it again, you have to download it again.', LEAVES = 'A deleted song leaves every list, Live and this PC.';
  function pcSheet() {
    var html = sheetHead('This PC');
    if (!pc) return html + '<p class="note">Looking…</p>';
    var s = pc.studio, names = {none:'New songs need Third Hand on a Windows PC', off:'The download tools come with the first song', installing:'Getting the download tools',
      ready:'The download tools are ready', broken:'The download tools come again with the next song'};
    html += '<p class="note">' + names[s.state] + (pc.message ? '. ' + esc(pc.message) : '') + '</p>';
    if (pc.work) html += line(esc(pc.work.what) + (pc.work.percent ? ' <span class="num">' + pc.work.percent + '%</span>' : ''), button('pc', 'Stop', 'stop'));
    var actions = '';
    if (s.state === 'ready' || s.state === 'broken') actions += button('pc', 'Repair the tools', 'repair') + button('pc', 'Check the graphics card', 'recheck_gpu');
    actions += choice('Online search', s.online, 'data-act="pc" data-value="online"');
    html += group('', s.state === 'ready' || s.state === 'broken' ? 'three' : 'one', actions) + '<p class="note">With online search on, searches go to YouTube.</p>';
    html += line('<span class="num">' + (pc.space.free / 1000).toFixed(1) + '</span> GB free', button('pc', 'Clear temporary files', 'free_space'));
    return html + '<h2>Saved songs</h2>' + pc.songs.map(function(song) {
      var version = song.rendition || song.id, asks = sure === 'remove:' + version;
      return line(esc(song.title) + '<br><small>' + (asks ? AGAIN : esc(facts(song))) + '</small>', button('reveal', 'Show file', version, '', song.title) +
        button('pc', asks ? 'Delete?' : 'Delete', 'remove:' + version, asks ? 'ask' : '', song.title));
    }).join('');
  }
  function list() {
    if (!root || band || id('songList').hidden) return;
    if (view === 'take') return put('lists', takeSheet());
    if (view === 'open') return put('lists', openSheet());
    if (view === 'pc') return put('lists', pcSheet());
    if (view === 'menu') return library && put('lists', menuSheet());
    if (onSets(view)) return library && put('lists', view === 'edit' ? editSheet() : setsSheet());
    var html = '', next = question(), live = now.live || {};
    if (next && !hits && library && library.set.songs.some(asks)) next = null;  // It stands below its song.
    if (live.text) html += line(esc(live.text), live.check ? button('check', 'Check again') : '', 'bad');
    if (next) html += pending(next);
    if (hits) html += results(); else if (library) html += songs();
    put('lists', html);
    paintWork();
  }
  // What fits the typed text: saved songs, then ideas from the internet.
  function results() {
    var html = hits.map(function(s) {
      return '<div class="row"><button class="pick" data-act="get" data-value="' + esc(s.id) + '"><b class="name">' + esc(s.title) + '</b><small>' + esc(facts(s)) + '</small></button></div>';
    }).join('');
    if (ideas.length) html += (html ? '<h2>Online</h2>' : '') + ideas.map(function(text) {
      return '<div class="row"><button class="pick" data-act="idea" data-value="' + esc(text) + '"><b>' + esc(text) + '</b></button></div>';
    }).join('');
    return html || '<p class="note">Tap Get. Third Hand finds it, also with typing mistakes.</p>';
  }
  function songs() {
    var set = library.set, work = set.work, html = library.trouble ? '<p class="note bad">' + esc(library.trouble) + '</p>' : '', staged = now.live && now.live.prepare;
    if (!set.total && library.found.length === 1) html += found(library.found[0], 'Open ');
    if (staged && staged.running) html += line('Putting songs into Live <span class="num">' + staged.done + ' of ' + staged.of + '</span>', button('stopStage', 'Stop'));
    if (work) html += line(esc(work.text || 'Copying ' + work.title) + (work.state === 'running' ? ' <span class="num">' + work.done + ' of ' + work.total + '</span>' : ''),
      work.state === 'running' || work.state === 'waiting' ? button('stopWork', 'Stop') : work.state === 'failed' && work.kind === 'open' ? button('openSet', 'Open a list') : '', work.state === 'failed' ? 'bad' : '');
    if (library.undo && performance.now() - back < 9000 && back) html += line(esc(library.undo.text), button('undoSet', 'Undo'));
    if (library.sets.length > 1) html += '<div class="head"><b>' + esc(set.name) + '</b></div>';
    return html + (set.songs.map(row).join('') || '<p class="note">Type a song on top. It downloads by itself, your open Live set lines up with it, and its chords show here.</p>');
  }
  // Beside Play and Record, only while there is something to do: the next song after the end of this one, or a new mix.
  function nextLine() {
    var box = !band && root && id('nextLine'), next = now.next, html = '';
    if (!box) return;
    // With its chart open, Play below starts it.
    var open = next && next.source === 'setlist' && view === 'chart' && viewing && viewing.rendition === next.rendition;
    if (next && next.phase !== 'loading' && !open) {
      var meta = [pretty(next.key || ''), next.bpm ? Math.round(next.bpm) + ' BPM' : ''].filter(Boolean).join(', ');
      var state = next.button ? '' : (PHASES[next.phase] || (next.phase === 'failed' ? 'Failed' : '')) + (next.percent ? ' ' + next.percent + '%' : '');
      html = '<button class="open" data-act="back"><small>Next' + (meta ? ', <span class="num">' + esc(meta) + '</span>' : '') + (next.kind ? ', ' + esc(recording(next)) : '') + (state ? ', ' + esc(state) : '') + '</small><b>' +
        esc(next.title) + '</b></button>' + (next.button ? button('activate', esc(onward(next)), undefined, 'act primary') :
          next.can_cancel && next.phase !== 'prepared' ? button('cancel', next.phase === 'failed' ? 'Close' : 'Cancel', undefined, 'act') : '');
    }
    box.hidden = !html;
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
  // Another tab is open: news still counts, but there is nothing to draw on.
  function away() { if (root && !root.isConnected) root = null; }
  function onNow(d) {
    if (now.seq && d.seq < now.seq && now.run === app.state.run) return;  // A restarted PC counts from the beginning again.
    d.run = app.state.run;
    var again = d.next && d.next.text_no && now.next && now.next.id === d.next.id && d.next.text_no > now.next.text_no;
    away();
    var was = now.active && now.active.rendition, is = d.active && d.active.rendition, first = !now.seq;
    var before = question();
    // A song that got its chords is still the same song. Nobody is led to it a second time.
    var same = Boolean(was && is && now.active.draft && !d.active.draft && now.active.title === d.active.title);
    now = d;
    if (hurry && d.active && d.active.follows && d.active.rendition === hurry.of) {
      aim = {of:hurry.of, bpm:hurry.bpm, at:Date.now()};
      hurry = null;
      perform({type:'setTempo', bpm:aim.bpm, rendition:aim.of});
    }
    if (again) said = '';
    if (is !== was) {
      // A song that got ready must not take away a chart that somebody reads, or a chord that is not saved yet.
      // Its own change is no other song.
      var mineNow = viewing && wish && wish.of === viewing.rendition && d.active && d.active.title === wish.title;
      var busy = root && !band && view === 'chart' && chart && (viewing ? viewing.rendition !== is && !mineNow : editing || panel === 'edit');
      if (busy) viewing = viewing || {rendition:was, rev:chart.rev};
      else { viewing = null; if (!same) jump = Boolean(is && !first && !band); }
    }
    if (after) {
      var coming_up = d.next && d.next.rendition === after.rendition, then = after.then;
      if (d.active && is === after.rendition) {
        var due = after;
        if (!due.on) { due.on = true; setTimeout(function() { if (after === due) { after = null; then(); } }, 300); }
      }
      else if (after.seen && !coming_up || coming_up && d.next.phase === 'failed') after = null;  // Taken back.
      else if (coming_up) after.seen = true;
    }
    if (d.next && d.next.source === 'player') say(d.next.text || PHASES[d.next.phase]);
    pick(); list(); paintWork(); nextLine(); if (!band && root && chart) { notice(); drawPanel(); }
    var asking_now = question(), box = root && !band && root.querySelector('.asks');
    if (box && asking_now && (!before || before.id !== asking_now.id || again)) box.scrollIntoView({block:'nearest'});
    if (band && root && chart) notice();
  }
  function mount(ws, readonly) {
    band = Boolean(readonly);
    ws.innerHTML = '<div class="song' + (band ? ' band' : '') + '" id="song">' + (band ? '' :
      '<section id="songList" class="lists-view"><form id="songForm" class="find"><input id="songInput" aria-label="Song title or link" placeholder="Type a song" maxlength="200" autocomplete="off" autocapitalize="off" spellcheck="false" enterkeyhint="go">' +
      '<button id="songLoad">Get</button><button id="songMenu" type="button" data-act="menu" aria-label="More">' +
      '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="5" cy="12" r="2"/><circle cx="12" cy="12" r="2"/><circle cx="19" cy="12" r="2"/></svg></button></form><div id="lists" class="lists"></div></section>') +
      '<section id="songChart" class="chart" hidden><div class="title" id="title">' + (band ? '' : '<button id="songBack" data-act="back">Songs</button>') +
      '<b class="name" id="songTitle"></b><span class="meta"><span id="songKind"></span><span class="num" id="songBpm"></span><span id="songKey"></span><span id="songFree">Free timing</span><span class="state" id="songState"></span></span>' +
      (band ? '' : '<button id="songStart" aria-label="To the start of the song">To start</button>') + '</div>' +
      '<div class="over">' + (band ? '' : '<section id="passage" class="passage" aria-label="Song timeline"></section>') + '<div class="line bad" id="liveText" hidden></div><div class="beats" id="beats" aria-hidden="true"></div></div>' +
      '<div class="hero" id="hero"><div><span id="where"></span><strong id="nowChord"></strong></div><div id="nextBox"><span>Up next</span><strong id="nextChord"></strong><span id="nextPart"></span></div></div>' +
      '<div class="map" id="map"></div><div class="panel" id="panel" hidden></div><div class="tool-row" id="toolRow"><div class="tools" id="tools"></div>' +
      (band ? '' : '<div class="balance" id="balance" role="group" aria-label="Song balance" hidden></div>') + '</div></section>' +
      '<div class="probes" aria-hidden="true"><div id="probe" class="probe own"></div><div id="mapProbe" class="probe"></div></div>' +
      '<span id="say" class="say" role="status"></span></div>';
    root = id('song'); drawn = {};
    root.onclick = function(e) {
      var b = e.target.closest('button'), act = b && b.dataset.act;
      // The second tap of a double tap must not hit a row of the page that just appeared.
      if (performance.now() - turned < 400 && e.target.closest('#lists .row, .range-actions')) return;
      if (act && ACTS[act]) return ACTS[act](b.dataset.value, b);
      var cell = e.target.closest('.bar');
      if (!cell || band || (e.detail && performance.now() - pressed > 500)) return;  // A long press never jumps.
      if (editing) return pickBar(Number(cell.dataset.beat));
      tapBar(Number(cell.dataset.beat));
    };
    // Following stops only when the player himself scrolls.
    var map = id('map');
    map.ontouchmove = map.onwheel = function() { touched = performance.now(); };
    // The chart is one stop for the Tab key. The arrows walk through its bars.
    map.addEventListener('focusin', function(e) {
      var was = map.querySelector('.bar[tabindex="0"]'), cell = e.target.closest('.bar');
      if (was && cell) { was.tabIndex = -1; cell.tabIndex = 0; }
    });
    map.onkeydown = function(e) {
      touched = performance.now();
      var cell = e.target.closest('.bar'), by = {ArrowRight:1, ArrowDown:1, ArrowLeft:-1, ArrowUp:-1}[e.key];
      if (!cell || !by) return;
      e.preventDefault();
      var cells = Array.prototype.slice.call(map.querySelectorAll('.bar')), i = cells.indexOf(cell) + by, next = cells[i];
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        while (next && next.offsetTop === cell.offsetTop) next = cells[i += by];
        cells.forEach(function(c) {  // The row may be shorter.
          if (next && c.offsetTop === next.offsetTop && Math.abs(c.offsetLeft - cell.offsetLeft) < Math.abs(next.offsetLeft - cell.offsetLeft)) next = c;
        });
      }
      if (next) next.focus();
    };
    map.onpointerdown = function() { pressed = touched = performance.now(); };
    map.onscroll = id('songChart').onscroll = function() { if (performance.now() - touched < 1000 && Math.abs(this.scrollTop - want) > 2) setFollow(false); };
    if (!band) {
      id('nextLine').onclick = function(e) {
        var b = e.target.closest('button');
        if (b && ACTS[b.dataset.act]) ACTS[b.dataset.act](b.dataset.value, b);
      };
      id('songStart').onclick = function() {
        if (/^(recording|countIn)$/.test(takePhase())) return notify('Stop recording first.');
        if (!agreed(viewing ? viewing.rendition : 'start')) return;
        if (viewing) return Song.play();
        setFollow(true); takeCommand('toStart');
      };
      id('songForm').onsubmit = function(e) { e.preventDefault(); submit(id('songInput').value.trim()); };
      id('songInput').oninput = function() { unsent = ''; ready(); search(this.value.trim()); };
      refresh();
    }
    if (document.fonts && document.fonts.load) document.fonts.load('700 20px "Space Grotesk"').then(function() { fit(); paint(); });
    empty(); picked = opened = ''; naming = false; viewing = others = null;
    if (panel === 'balance') panel = '';
    view = band || now.active && (plays() || jump) && result !== 'failed' ? 'chart' : 'list';  // What failed is in the list.
    jump = false;
    pick(); go(view); transport();
    if (chart) notice();
  }
  // Answers can overtake each other. Only a restarted PC counts from the beginning again.
  function known(rev) { return Boolean(library && library.run === app.state.run && library.rev >= rev); }
  function keep(home) {
    if (known(home.rev + 1)) return;
    home.run = app.state.run;
    if (library && library.local) home.local = true;  // The answer to a tap leaves it out.
    library = home;
    // Somebody reads the page of a song whose chords are there now, so the page goes on with them.
    var done = viewing && viewing.waits && home.set.songs.filter(function(s) { return s.id === viewing.waits && s.state === 'offline' && !s.draft; })[0];
    if (done) { read(done.rendition); pick(); }
  }
  // told: what the PC says it has. One request at a time, and a lost one is repeated, so every phone ends up with
  // the same setlist. Nothing is asked when the answer to a tap brought it already.
  function refresh(told) {
    away();
    if (band || !root && !library && !awaited.length || told && known(told.rev)) return;
    if (asking || saving) { news = told || {rev:Infinity}; return; }
    asking = true;
    request('/api/songs').then(function(h) { if (h && h.set) { keep(h); list(); paintWork(); drawPanel(); } return true; }).catch(function() { return false; }).then(function(ok) {
      var missed = news;
      asking = false; news = null;
      if (!ok) setTimeout(refresh, 2000);
      else if (missed) refresh(missed);
    });
  }
  function transport() {
    away();
    if (!root) return;
    if (!band) field();
    if (chart && drawn.by !== undefined && drawn.by !== shift()) build(); else tools();
    pick(); list();
  }
  // True while the chart is on the screen. Only there a part that is chosen counts, or a song that is just read.
  function onChart() { return Boolean(root && root.isConnected && chart && view === 'chart'); }

  // Once the top row of the page has found its own height, in the same frame.
  window.addEventListener('resize', function() { requestAnimationFrame(function() { fit(); paint(); }); });
  setInterval(function() { if (root && root.isConnected) paint(); }, 50);

  return {
    preview:preview, balance:balance,
    // Another tab opened, or Panic: nothing starts by itself any more. Answers and timers that come later find no page.
    leave: function() { after = null; away(); },
    agreed: agreed, asks: function(v) { return plays() && sure === v; },
    mount: mount, now: onNow, library: refresh, transport: transport, name: chordName,
    fit: function() { fit(); paint(); },
    // What Play starts, or what plays.
    title: function() { return viewing && onChart() && !plays() ? chart.title : now.active ? now.active.title : ''; },
    live: function() { return now.active ? now.active.title : ''; },
    close: function() { if (panel) open(panel); },
    // From the keyboard, back to the button that opened it.
    escape: function() {
      var button = {reading:'tShift', balance:'tBalance'}[panel] || 'tSound';
      if (panel && root && root.isConnected) { open(panel); land(id(button)); }
    },
    // What Record takes of the song, if it is not all of it: for the PC, and in words.
    part: function() { return onChart() ? part : null; },
    partText: function() { return partText() + ', ' + plural(Math.round((part.end - part.start) * 60 / chart.bpm), 'second'); },
    partBars: partText,
    // The chart on the screen is not Live's song. Play then starts it, and Record opens it first.
    other: function() { return Boolean(viewing && view === 'chart'); },
    play: function() { after = null; var line = rowOf(viewing.rendition); play(line ? line.id : viewing.rendition); },
    openThen: function(then) {
      var line = rowOf(viewing.rendition), wait = after = {rendition:viewing.rendition, then:then};
      setTimeout(function() { if (after === wait && !wait.seen) after = null; }, 10000);
      play(line ? line.id : viewing.rendition, 'stop').then(function(r) { if (!r) after = null; });
    },
    link: function(ok) { linked = ok; if (root) { ask(); paint(); } },
    onChart: onChart
  };
})();
