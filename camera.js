// The camera page. This phone films while the PC records a take, and sends the video there while it films.
// The PC says what to do in the answers to /api/camera. A video travels in pieces, and each one is kept here
// until the PC has said that it is saved, so a break in the Wi-Fi costs nothing.
(function() {
'use strict';
var PIECE = 1024 * 1024;
var MEMORY = 300 * 1024 * 1024;  // Three minutes and more without the PC. A phone closes pages that take much more.
var BITS = 12e6;                 // For 1920 x 1080. Other sizes get their share.
var el = function(id) { return document.getElementById(id); };
var video = el('picture');
var apple = /iPhone|iPad|iPod/.test(navigator.userAgent) || /Macintosh/.test(navigator.userAgent) && navigator.maxTouchPoints > 1;

function random() {
  return Array.from(crypto.getRandomValues(new Uint8Array(12))).map(function(n) { return (n + 256).toString(16).slice(1); }).join('');
}
function remembered(key, otherwise) {
  try {
    var value = localStorage.getItem(key);
    if (!value) localStorage.setItem(key, value = otherwise);
    return value;
  } catch (e) { return otherwise; }
}
function sleep(ms) { return new Promise(function(done) { setTimeout(done, ms); }); }

var page = random(), phone = remembered('stagerig_camera_phone', random());
var facing = remembered('stagerig_camera_side', 'environment');
var state = 'start';     // start, asking, denied, taken, old, broken, hidden, ready. The PC knows these words.
var link = 'new';        // new, on, off, pair, elsewhere, busy
var hello = true, seen = 0, asked = '', rounds = 0;
var lib = null, stream = null, camera = {}, opening = 0;
var films = [], rolling = null, wake = function() {};
var samples = [];

/* === Talking to the PC === */
// A stalled network neither answers nor fails, so every request gets a time limit.
async function post(path, body, ms, kind) {
  var ctl = new AbortController(), limit = setTimeout(function() { ctl.abort(); }, ms);
  try {
    var r = await fetch(path, {method: 'POST', cache: 'no-store', signal: ctl.signal,
      headers: {'Content-Type': kind || 'application/json'}, body: kind ? body : JSON.stringify(body)});
    return {status: r.status, data: await r.json()};
  } finally { clearTimeout(limit); }
}
function report(more) {
  return Object.assign({page: page, phone: phone, state: state, browser: navigator.userAgent, width: camera.width,
    height: camera.height, fps: camera.fps, codec: camera.codec, seen: seen,
    rolling: rolling && rolling.begun ? rolling.key : '',
    film: rolling && rolling.begun ? {key: rolling.key, began: rolling.first, clock: samples.slice(-15)} : null}, more);
}
function take(r) {
  if (r.status === 403) link = 'pair';
  else if (r.status !== 200) throw new Error('The PC answered ' + r.status);
  else if (r.data.elsewhere) {
    link = r.data.filming ? 'busy' : 'elsewhere';
    if (rolling) rolling.stop('closed');
    closeCamera();
  } else {
    if (link !== 'on') wake();
    link = 'on';
    hello = false;
    follow(r.data);
  }
  render();
}
async function listen() {
  var fails = 0, mine = ++rounds;
  while (mine === rounds && link !== 'pair' && link !== 'elsewhere' && link !== 'busy') {
    try {
      take(await post('/api/camera', report({hello: hello, wait: !hello}), 12000));
      fails = 0;
    } catch (e) {
      fails++;
      if (fails > 1) link = 'off';
      render();
      await sleep(Math.min(3000, 400 * fails));
    }
  }
}
// News of this phone doesn't wait for the next question.
function tell(more) {
  if (hello || link === 'pair' || link === 'elsewhere' || link === 'busy') return;
  post('/api/camera', report(more), 5000).then(take).catch(function() {});
}
function set(next) {
  state = next;
  render();
  tell();
}
function follow(answer) {
  if (answer.seen < seen) return;  // Overtaken by a newer one.
  seen = answer.seen;
  films.slice().forEach(function(f) { if (answer.films.indexOf(f.key) < 0) f.drop(); });
  if (rolling && answer.roll !== rolling.key) rolling.stop('');
  if (answer.roll && answer.roll !== asked && state === 'ready' && !rolling) {
    asked = answer.roll;
    film(answer.roll);
  }
}

// How the clocks of phone and PC compare. The PC works it out from these.
async function compare() {
  for (;;) {
    if (link === 'on' && !document.hidden) {
      try {
        var before = performance.now();
        var r = await fetch('/api/clock', {cache: 'no-store'});
        var after = performance.now(), answer = await r.json();
        if (r.ok) samples.push([(before + after) / 2, answer.pc, after - before]);
        if (samples.length > 3000) samples.splice(0, 1000);
      } catch (e) {}
    }
    await sleep(rolling || samples.length < 8 ? 500 : 5000);
  }
}

/* === The camera === */
function closeCamera() {
  opening++;
  if (stream) stream.getTracks().forEach(function(t) { t.onended = null; t.stop(); });
  stream = video.srcObject = null;
}
async function openCamera() {
  closeCamera();
  var mine = opening;
  if (!window.VideoEncoder || !video.requestVideoFrameCallback || !navigator.mediaDevices) return set('old');
  set('asking');
  var wanted = {facingMode: {ideal: facing}, width: {ideal: 1920}, height: {ideal: 1080}, frameRate: {ideal: 30}};
  try {
    var got;
    try {
      got = await navigator.mediaDevices.getUserMedia({audio: false, video: wanted});
    } catch (e) {
      if (e.name !== 'OverconstrainedError') throw e;
      got = await navigator.mediaDevices.getUserMedia({audio: false, video: true});
    }
    if (mine !== opening) return got.getTracks().forEach(function(t) { t.stop(); });
    stream = got;
    var track = stream.getVideoTracks()[0];
    track.onended = function() {  // Another app or a call can take the camera away.
      if (rolling) rolling.stop('ended');
      set('taken');
    };
    video.srcObject = stream;
    video.play().catch(function() {});
    if (!lib) lib = await import('/mediabunny.mjs');
    await new Promise(function(done) { video.requestVideoFrameCallback(done); });
    if (mine !== opening) return;
    var frame = new VideoFrame(video, {timestamp: 0});
    var wide = frame.codedWidth, high = frame.codedHeight;
    frame.close();
    camera = {width: wide, height: high, fps: track.getSettings().frameRate || 30,
      bitrate: Math.round(BITS * Math.min(1, wide * high / (1920 * 1080)))};
    var size = {width: wide, height: high, bitrate: camera.bitrate, latencyMode: 'realtime'};
    // iPhones and PCs all read the first one. The others are for browsers without it.
    var codecs = ['avc', 'vp9', 'av1'];
    for (var i = 0; i < codecs.length && !camera.codec; i++) {
      for (var how of ['prefer-hardware', 'no-preference']) {
        if (!camera.codec && await lib.canEncodeVideo(codecs[i], Object.assign({hardwareAcceleration: how}, size))) {
          camera.codec = codecs[i];
          camera.how = how;
        }
      }
    }
    if (mine !== opening) return;
    set(camera.codec ? 'ready' : 'old');
  } catch (e) {
    if (mine !== opening) return;
    closeCamera();
    set(e.name === 'NotAllowedError' ? 'denied' : e.name === 'NotReadableError' || e.name === 'AbortError' ? 'taken' : 'broken');
  }
}

// How far a player has to turn the picture clockwise. Most browsers say so on each frame. An iPhone doesn't, and gives
// the pixels as its sensor lies: on its side, whichever way the phone is held.
function turnOf(frame) {
  if (typeof frame.rotation === 'number') return (frame.rotation % 360 + 360) % 360;
  if (!apple || frame.codedWidth < frame.codedHeight) return 0;
  var angle = screen.orientation ? screen.orientation.angle : window.orientation || 0;
  var held = (720 - angle) % 360;
  return (facing === 'environment' ? 90 + held : 450 - held) % 360;
}

/* === Filming === */
function film(key) {
  var f = {key: key, begun: false, over: false, whole: false, why: '', first: 0, last: 0, frames: 0, skipped: 0, pause: 0,
    pieces: [], size: 0, sent: 0, width: 0, height: 0, codec: camera.codec};
  var output = null, source = null, busy = 0;

  function add(data) {
    if (f.whole) return;
    f.pieces.push({at: f.size, data: data, seconds: f.last});
    f.size += data.byteLength;
    if (f.size - f.sent > MEMORY) f.stop('memory');
    wake();
  }
  function failed() { f.stop('error'); }
  function picture(now, meta) {
    if (f.over) return;
    video.requestVideoFrameCallback(picture);
    // When the camera took it, if the browser tells.
    var at = Math.abs(meta.captureTime - now) < 1000 ? meta.captureTime : now;
    if (!f.frames) f.first = at;
    var seconds = (at - f.first) / 1000;
    if (f.frames) {
      if (seconds <= f.last) return;
      f.pause = Math.max(f.pause, seconds - f.last);
    }
    if (busy > 3) { f.skipped++; return; }  // The phone can't keep up. A missing picture is better than a late one.
    var frame = new VideoFrame(video, {timestamp: Math.round(seconds * 1e6)}), sample;
    if (!output) begin(frame);
    f.frames++;
    f.last = seconds;
    busy++;
    sample = new lib.VideoSample(frame);
    ready.then(function() { return source.add(sample); }).catch(failed).then(function() { busy--; sample.close(); });
  }
  var ready = null;
  function begin(frame) {
    var turn = turnOf(frame), side = turn % 180;
    f.width = side ? camera.height : camera.width;
    f.height = side ? camera.width : camera.height;
    source = new lib.VideoSampleSource({
      codec: camera.codec, bitrate: camera.bitrate, keyFrameInterval: 1, latencyMode: 'realtime',
      hardwareAcceleration: camera.how, sizeChangeBehavior: 'contain',
      onEncodedPacket: function() {
        if (f.begun || f.over) return;
        f.begun = true;  // The first picture is in the video, so the PC may start the take.
        render();
        tell();
      }
    });
    output = new lib.Output({
      format: new lib.Mp4OutputFormat({fastStart: 'fragmented', minimumFragmentDuration: 0.9}),
      target: new lib.AppendOnlyStreamTarget(new WritableStream({write: add}))
    });
    output.addVideoTrack(source, {rotation: turn});
    ready = output.start();
  }
  f.stop = async function(why) {
    if (f.over) return;
    f.over = true;
    f.why = why;
    if (rolling === f) rolling = null;
    render();
    // A phone that is put away may never finish this. What is complete until then is a good video already.
    if (output) await Promise.race([output.finalize().catch(function() { f.why = f.why || 'error'; }), sleep(6000)]);
    f.whole = true;
    wake();
  };
  f.drop = function() {
    if (output && !f.whole) output.cancel().catch(function() {});
    f.over = f.whole = true;
    f.pieces = [];
    if (rolling === f) rolling = null;
    films = films.filter(function(other) { return other !== f; });
    render();
  };
  // The PC says how much it has. Everything before that can go.
  f.saved = function(size) {
    f.sent = size;
    while (f.pieces.length && f.pieces[0].at + f.pieces[0].data.byteLength <= size) f.pieces.shift();
  };
  f.next = function() {
    var parts = [], size = 0, seconds = 0;
    for (var i = 0; i < f.pieces.length && size < PIECE; i++) {
      var skip = Math.max(0, f.sent - f.pieces[i].at);
      var part = f.pieces[i].data.subarray(skip, skip + PIECE - size);
      parts.push(part);
      size += part.byteLength;
      seconds = f.pieces[i].seconds;
    }
    return {body: new Blob(parts), about: 'key=' + f.key + '&at=' + f.sent + '&seconds=' + seconds.toFixed(2) + '&of=' + (f.whole ? f.size : 0)};
  };
  films.push(f);
  rolling = f;
  render();
  video.requestVideoFrameCallback(picture);
}

/* === Sending === */
async function send() {
  for (;;) {
    var f = films.find(function(one) { return one.sent < one.size || one.whole; });
    if (!f || link !== 'on' && link !== 'off' && link !== 'elsewhere' && link !== 'busy') {
      await new Promise(function(done) { wake = done; });
      continue;
    }
    try {
      var r;
      if (f.sent < f.size && f.pieces.length) {
        var piece = f.next();
        r = await post('/api/piece?' + piece.about, piece.body, 20000, 'application/octet-stream');
      } else {
        r = await post('/api/done', {
          key: f.key, size: f.size, began: f.first, seconds: f.last, frames: f.frames, skipped: f.skipped, pause: f.pause,
          width: f.width, height: f.height, codec: f.codec, why: f.why,
          clock: samples.filter(function(s) { return s[0] > f.first - 20000 && s[0] < f.first + f.last * 1000 + 20000; })
        }, 20000);
        if (r.status === 200 && r.data.size === f.size) { f.drop(); continue; }
      }
      if (r.status === 410) f.drop();
      else if (r.status === 403) { link = 'pair'; render(); }
      else if (r.status !== 200) await sleep(4000);
      else if (r.data.size < f.sent) {  // The PC lost a part that is gone here as well.
        f.size = r.data.size;
        f.pieces = [];
        f.why = 'error';
        f.whole = true;
      } else f.saved(r.data.size);
      render();
    } catch (e) { await sleep(1000); }
  }
}

/* === What this page shows === */
var MESSAGES = {
  start: ['One moment', ''],
  asking: ['Allow the camera', 'Tap Allow when the phone asks. StageRig films only while you record, and the video goes to your PC and nowhere else.'],
  denied: ['The camera is blocked', apple ?
    'Tap the button next to the address, then the three dots or Website Settings. Set Camera to Allow. Then tap Try again.' :
    'Allow the camera for this page in the settings of your browser. Then tap Try again.'],
  taken: ['The camera is in use', 'Another app or a call has it. Close that, then tap Try again.'],
  old: ['This phone can’t film', apple ? 'It needs iOS 16.4 or newer.' : 'Open this page in a current Chrome or Safari.'],
  broken: ['The camera did not start', 'Tap Try again. If that does not help, close the browser and scan the code again.'],
  hidden: ['One moment', '']
};
function clock(seconds) { return Math.floor(seconds / 60) + ':' + String(Math.floor(seconds % 60) + 100).slice(1); }
function show(id, text) {
  if (el(id).textContent !== text) el(id).textContent = text;
  el(id).hidden = !text;
}
function render() {
  var title, text, go = '', body = 'message', time = '';
  var left = films.filter(function(f) { return f !== rolling; }).reduce(function(sum, f) { return sum + f.size - f.sent; }, 0);
  if (link === 'pair') {
    title = 'Scan the code';
    text = 'In the StageRig window on the PC, choose Camera. Then scan the code with this phone.';
  } else if (link === 'elsewhere' || link === 'busy') {
    title = link === 'busy' ? 'Another phone is filming' : 'Another phone is the camera now';
    text = link === 'busy' ? 'You can switch when the take is over.' : 'Only one phone films at a time.';
    go = 'Use this phone';
  } else if (state !== 'ready') {
    title = MESSAGES[state][0];
    text = MESSAGES[state][1];
    if (state === 'denied' || state === 'taken' || state === 'broken') go = 'Try again';
  } else if (rolling) {
    body = 'filming';
    title = 'Recording';
    time = clock(rolling.last);
    text = link === 'off' ? 'The PC does not answer. This phone films on and sends the video later.' : '';
  } else if (link === 'off') {
    body = 'waiting';
    title = 'Looking for the PC';
    text = 'Check that StageRig runs there and that both are in the same Wi-Fi.' + (left ? ' Keep this page open. A video is still on this phone.' : '');
  } else if (films.length) {
    body = 'waiting';
    title = 'Saving the video';
    text = 'Keep this page open.' + (left > 1e6 ? ' ' + Math.ceil(left / 1e6) + ' MB to go.' : '');
  } else {
    body = 'ready';
    title = 'Ready';
    text = matchMedia('(orientation: portrait)').matches ?
      'Turn the phone on its side for a wide picture. If the page does not turn with it, switch off the rotation lock.' :
      'Press Record on the phone you play with.';
  }
  document.body.className = body;
  video.hidden = body === 'message';
  show('title', title);
  show('text', text);
  show('time', time);
  show('go', go);
  show('side', body === 'ready' ? (facing === 'user' ? 'Back camera' : 'Front camera') : '');
}

el('go').onclick = function() {
  if (link === 'elsewhere' || link === 'busy') {
    link = 'new';
    hello = true;
    listen();
  }
  openCamera();
};
el('side').onclick = function() {
  facing = facing === 'user' ? 'environment' : 'user';
  try { localStorage.setItem('stagerig_camera_side', facing); } catch (e) {}
  openCamera();
};
// A phone stops the camera of a page that is out of sight, so the video ends here and is sent.
document.addEventListener('visibilitychange', function() {
  if (link === 'pair' || link === 'elsewhere' || link === 'busy') return;
  if (document.hidden) {
    if (rolling) rolling.stop('hidden');
    closeCamera();
    set('hidden');
  } else openCamera();
});
window.addEventListener('pagehide', function() {
  if (hello || link !== 'on') return;
  fetch('/api/camera', {method: 'POST', keepalive: true, headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(report({state: 'left'}))}).catch(function() {});
});
window.addEventListener('pageshow', function(e) { if (e.persisted) location.reload(); });
window.addEventListener('resize', render);
setInterval(function() { if (rolling) render(); }, 500);

keepAwake(true);
render();
listen();
compare();
send();
openCamera();
})();
