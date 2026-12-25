// The camera page. This phone films while the PC records a take, and sends the video there while it films.
// The PC says what to do in the answers to /api/camera. A video travels in pieces, and each one is kept here
// until the PC has said that it is saved, so a break in the Wi-Fi costs nothing. When the PC has made the finished video,
// this page loads it, so that one tap puts it on the phone.
(function() {
'use strict';
var PIECE = 1024 * 1024;
var MEMORY = 300e6;              // Bytes of video this page keeps at most. A phone closes pages that take much more.
var WAITING = 120e6;             // What may wait for a slow Wi-Fi, so that the video is there soon after the take.
var CALM = 24e6;                 // Less than that is no reason to save.
var LONGEST = 330;               // Seconds of a take that should fit in the memory if the PC is gone the whole time. A restless picture fills it sooner.
var LEAST = 3e6;                 // Bits a second. 4K gets ugly below.
var HELD = 12;                   // Pictures on their way through the encoder. A phone gives a camera only so many.
var SIZES = [[3840, 2160], [1920, 1080]];
// The first one that keeps up wins. HEVC needs half the bits, and iPhones make it at the size they film in. Safari's
// H.264 can take pictures and never give any back, so nothing is trusted before it has worked. The numbers are bits a
// second for 3840 x 2160.
var CODECS = [
  ['hevc', 'hvc1.1.6.L153.B0', 'quality', 25e6], ['hevc', 'hvc1.1.6.L153.B0', 'realtime', 25e6],
  ['avc', 'avc1.640033', 'realtime', 40e6], ['avc', 'avc1.424033', 'realtime', 40e6],
  ['vp9', 'vp09.00.51.08', 'realtime', 25e6], ['av1', 'av01.0.13M.08', 'realtime', 20e6]];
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
var state = 'start';     // start, asking, trying, denied, taken, old, broken, hidden, ready. The PC knows these words.
var link = 'new';        // new, on, off, pair, elsewhere, busy
var hello = true, seen = 0, asked = '', rounds = 0;
var lib = null, stream = null, camera = {}, opening = 0;
var known = {};          // What each camera of this phone films in, so that it is tried out only once.
var films = [], rolling = null, wake = function() {};
var samples = [], sent = [];
var made = {videos: [], making: false};  // What the PC has finished, newest first.
var clip = null;         // The finished video that is loaded here, or on its way.
var tapped = -1e9;       // When Save video was tapped.
var came = '';           // What became of that: shared, closed, download, or the name of an error.
var saved = remembered('stagerig_camera_saved', '-').split(' ');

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
    height: camera.height, fps: camera.fps, codec: camera.codec, limit: camera.limit, seen: seen,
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
  made = {videos: answer.videos || [], making: answer.making};
  choose();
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
function getCamera(size) {
  function ask(wanted) { return navigator.mediaDevices.getUserMedia({audio: false, video: wanted}); }
  function otherwise(wanted) {
    return function(e) {
      if (e.name !== 'OverconstrainedError') throw e;
      return ask(wanted);
    };
  }
  // First exactly this size, because a browser may take a wish for it lightly.
  return ask({facingMode: {exact: facing}, width: {exact: size[0]}, height: {exact: size[1]}, frameRate: {ideal: 30}})
    .catch(otherwise({facingMode: {ideal: facing}, width: {ideal: size[0]}, height: {ideal: size[1]}, frameRate: {ideal: 30}}))
    .catch(otherwise(true));
}
async function openCamera() {
  closeCamera();
  if (!window.VideoEncoder || !video.requestVideoFrameCallback || !navigator.mediaDevices) return set('old');
  set('asking');
  var mine = opening, best = null, most = 0, open = 0;
  try {
    for (var i = 0; i < SIZES.length; i++) {
      var size = await startCamera(SIZES[i], mine);
      if (!size) return;
      open = i;
      if (known[facing] && known[facing].width * known[facing].height === size[0] * size[1]) return ready(known[facing]);
      set('trying');
      most = most || Math.max(size[0], size[1]);
      var tried = await tryCodecs(size, mine);
      if (mine !== opening) return;
      if (tried && (!best || tried.share > best.share)) best = Object.assign(tried, {asked: i});
      if (best && best.share >= 0.9 || size[0] * size[1] <= 1920 * 1080) break;
    }
    if (!best) return set('old');
    if (best.asked !== open && !await startCamera(SIZES[best.asked], mine)) return;  // Nothing kept up, and that was the best of it.
    if (Math.max(best.width, best.height) < 3840) best.limit = most < 3840 ? 'camera' : 'phone';
    // A phone that was only hot or saved power gets another chance the next time.
    if (best.limit !== 'phone' && best.limit !== 'power') known[facing] = best;
    ready(best);
  } catch (e) {
    if (mine !== opening) return;
    closeCamera();
    set(e.name === 'NotAllowedError' ? 'denied' : e.name === 'NotReadableError' || e.name === 'AbortError' ? 'taken' : 'broken');
  }
}
function ready(found) {
  camera = found;
  set('ready');
}
function silent() { return new DOMException('The camera gives no pictures', 'AbortError'); }
// Returns the size of its pictures, or nothing if the camera was closed or opened again meanwhile.
async function startCamera(size, mine) {
  if (stream) stream.getTracks().forEach(function(t) { t.onended = null; t.stop(); });
  var got = await getCamera(size);
  if (mine !== opening) return got.getTracks().forEach(function(t) { t.stop(); });
  stream = got;
  stream.getVideoTracks()[0].onended = function() {  // Another app or a call can take the camera away.
    if (rolling) rolling.stop('ended');
    set('taken');
  };
  video.srcObject = stream;
  video.play().catch(function() {});
  if (!lib) lib = await import('/mediabunny.mjs');
  await Promise.race([new Promise(function(done) { video.requestVideoFrameCallback(done); }), sleep(8000).then(function() { throw silent(); })]);
  if (mine !== opening) return;
  var frame = new VideoFrame(video, {timestamp: 0});
  size = [frame.codedWidth, frame.codedHeight];
  frame.close();
  return size;
}
// Browsers say that they can do what they can't, so a second of the real picture has to come out of the encoder in time.
async function tryCodecs(size, mine) {
  var best = null, part = Math.pow(Math.min(1, size[0] * size[1] / (3840 * 2160)), 0.75);
  for (var how of ['prefer-hardware', 'no-preference']) {
    for (var one of CODECS) {
      var config = {codec: one[1], width: size[0], height: size[1], bitrate: Math.round(one[3] * part), framerate: 30,
        latencyMode: one[2], hardwareAcceleration: how};
      if (one[0] === 'avc') config.avc = {format: 'avc'};
      if (one[0] === 'hevc') config.hevc = {format: 'hevc'};
      var result = await tryOut(config, mine);
      if (mine !== opening) return;
      if (result && result.share > (best ? best.share : 0)) {
        best = Object.assign(result, {codec: one[0], config: config, width: size[0], height: size[1]});
      }
      if (best && best.share >= 0.9) return best;
    }
  }
  return best;
}
async function tryOut(config, mine) {
  var out = 0, given = 0, calls = -1, first = null, last = null, failed = false, over = false, encoder;
  try {
    if (!(await VideoEncoder.isConfigSupported(config)).supported) return null;
    encoder = new VideoEncoder({output: function() { out++; }, error: function() { failed = true; }});
    encoder.configure(config);
  } catch (e) { return null; }
  await new Promise(function(done) {
    var limit = setTimeout(done, 4000);
    video.requestVideoFrameCallback(function picture(now, meta) {
      if (over) return;
      last = [now, meta.presentedFrames];
      first = first || last;
      calls++;
      if (failed || mine !== opening || last[1] - first[1] >= (out ? 40 : 30)) { clearTimeout(limit); return done(); }
      video.requestVideoFrameCallback(picture);
      if (given - out >= HELD || encoder.encodeQueueSize > 3) return;
      var frame = new VideoFrame(video, {timestamp: Math.round((now - first[0]) * 1000)});
      try { encoder.encode(frame, {keyFrame: !given}); given++; } catch (e) { failed = true; }
      frame.close();
    });
  });
  over = true;
  if (!failed && out && mine === opening) await Promise.race([encoder.flush().catch(function() { failed = true; }), sleep(1000)]);
  if (encoder.state !== 'closed') encoder.close();
  if (failed || mine !== opening) return null;
  if (!first || last[1] === first[1]) throw silent();
  // In a second or so, a picture more or less is nothing.
  var shown = last[1] - first[1], fps = shown * 1000 / (last[0] - first[0]);
  var told = stream.getVideoTracks()[0].getSettings().frameRate || 30;
  return {share: Math.min(1, out / calls), fps: Math.abs(fps - told) < 3 ? told : fps,
    limit: calls < shown * 0.9 ? 'power' : ''};  // To save power, a phone shows pages at half the speed.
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
// Bits a second for the next moment of a film. While the Wi-Fi keeps up, that is all of them. When videos pile up on this
// phone, it is what the Wi-Fi carries and the room that is left, so that a long take still fits. Pictures are never left out for it.
function bitsFor(held, speed, filmed, full) {
  if (held < CALM) return full;
  var room = Math.max(0, (speed > 0 ? WAITING : MEMORY) - held);
  return Math.max(LEAST, Math.min(full, 8 * (0.9 * speed + room / Math.max(60, LONGEST - filmed))));
}
function held() { return films.reduce(function(sum, f) { return sum + f.size - f.sent; }, 0); }
// Bytes a second that reached the PC lately.
function speed() {
  var now = performance.now();
  sent = sent.filter(function(s) { return now - s[0] < 10000; });
  return sent.reduce(function(sum, s) { return sum + s[1]; }, 0) / 10;
}
function film(key) {
  var config = Object.assign({}, camera.config), full = config.bitrate;
  var f = {key: key, full: full, begun: false, over: false, whole: false, why: '', first: 0, last: 0, done: 0, frames: 0, given: 0,
    skipped: 0, count: 0, pause: 0, bits: full, sharp: 1, pieces: [], size: 0, sent: 0, width: 0, height: 0, codec: camera.codec};
  var output = null, source = null, encoder = null, ready = null, canvas = null;
  var heard = performance.now(), keyed = -1, checks = 0, sum = 0, before = 0, made = full, told = full, asked = full;

  function add(data) {
    if (f.whole) return;
    f.pieces.push({at: f.size, data: data, seconds: f.done});
    f.size += data.byteLength;
    if (held() > MEMORY) f.stop('memory');
    wake();
  }
  function failed() {
    known = {};  // What worked before doesn't now.
    if (f.over) return;
    f.stop('error');
    openCamera();
  }
  // Once a second. A camera or an encoder that gives nothing any more doesn't always say so.
  var watch = setInterval(function() {
    var now = performance.now();
    if (now - heard > 5000) {
      f.stop(f.given - f.frames > 3 ? 'error' : 'ended');
      return openCamera();
    }
    if (!encoder) return;
    f.bits = bitsFor(held(), speed(), f.last, full);
    sum += f.bits / full;
    f.sharp = sum / ++checks;
    // An encoder that has to save makes more than it is told to. So it is told less, by what it made too much lately.
    made = made * 0.8 + (f.size - before) * 8 * 0.2;
    told = told * 0.8 + asked * 0.2;
    before = f.size;
    var bits = f.bits === full ? full : f.bits / Math.max(1, Math.min(3, made / told));
    if (Math.abs(bits / asked - 1) < 0.15 && bits !== full || bits === asked) return;
    asked = bits;
    try { encoder.configure(Object.assign(config, {bitrate: Math.round(bits)})); } catch (e) { failed(); }
  }, 1000);
  function picture(now, meta) {
    if (f.over) return;
    video.requestVideoFrameCallback(picture);
    // When the camera took it, if the browser tells.
    var at = Math.abs(meta.captureTime - now) < 1000 ? meta.captureTime : now;
    if (!f.given) f.first = at;
    var seconds = (at - f.first) / 1000;
    if (f.given && seconds <= f.last) return;
    if (f.count) f.skipped += Math.max(0, meta.presentedFrames - f.count - 1);  // The page was too late for these.
    f.count = meta.presentedFrames;
    // The phone can't keep up. A missing picture is better than a late one.
    if (encoder && (encoder.encodeQueueSize > 3 || f.given - f.frames >= HELD)) { f.skipped++; return; }
    var frame = new VideoFrame(video, {timestamp: Math.round(seconds * 1e6)});
    try {
      if (!encoder) begin(frame);
      if (frame.codedWidth !== config.width || frame.codedHeight !== config.height) frame = fit(frame);
      f.pause = Math.max(f.pause, seconds - f.last);
      f.last = seconds;
      encoder.encode(frame, {keyFrame: Math.floor(seconds) > keyed});  // One a second, so that a player can start anywhere.
      keyed = Math.floor(seconds);
      f.given++;
    } catch (e) { failed(); }
    frame.close();
  }
  // Some phones turn the pixels when they are turned. The size of a video can't change, so this puts black around them.
  function fit(frame) {
    var size = Math.min(config.width / frame.codedWidth, config.height / frame.codedHeight);
    var wide = frame.codedWidth * size, high = frame.codedHeight * size;
    canvas = canvas || Object.assign(document.createElement('canvas'), {width: config.width, height: config.height});
    var paint = canvas.getContext('2d', {alpha: false});
    paint.fillRect(0, 0, config.width, config.height);
    paint.drawImage(frame, (config.width - wide) / 2, (config.height - high) / 2, wide, high);
    var made = new VideoFrame(canvas, {timestamp: frame.timestamp});
    frame.close();
    return made;
  }
  function begin(frame) {
    var turn = turnOf(frame), side = turn % 180;
    config.width = frame.codedWidth;  // Other than before if the phone was turned since.
    config.height = frame.codedHeight;
    f.width = side ? config.height : config.width;
    f.height = side ? config.width : config.height;
    source = new lib.EncodedVideoPacketSource(camera.codec);
    output = new lib.Output({
      format: new lib.Mp4OutputFormat({fastStart: 'fragmented', minimumFragmentDuration: 0.9}),
      target: new lib.AppendOnlyStreamTarget(new WritableStream({write: add}))
    });
    output.addVideoTrack(source, {rotation: turn});
    ready = output.start();
    encoder = new VideoEncoder({error: failed, output: function(chunk, meta) {
      f.frames++;
      f.done = chunk.timestamp / 1e6;
      heard = performance.now();
      ready = ready.then(function() { return source.add(lib.EncodedPacket.fromEncodedChunk(chunk), meta); });
      ready.catch(failed);
      if (f.begun || f.over) return;
      f.begun = true;  // The first picture is in the video, so the PC may start the take.
      render();
      tell();
    }});
    encoder.configure(config);
  }
  async function finish() {
    if (encoder.state === 'configured') await encoder.flush();
    await ready;
    await output.finalize();
  }
  f.stop = async function(why) {
    if (f.over) return;
    f.over = true;
    f.why = why;
    clearInterval(watch);
    if (rolling === f) rolling = null;
    render();
    // A phone that is put away may never finish this. What is complete until then is a good video already.
    if (output) await Promise.race([finish().catch(function() { f.why = f.why || 'error'; }), sleep(6000)]);
    if (encoder && encoder.state !== 'closed') encoder.close();
    f.whole = true;
    wake();
  };
  f.drop = function() {
    clearInterval(watch);
    if (encoder && encoder.state !== 'closed') encoder.close();
    if (output && !f.whole) output.cancel().catch(function() {});
    f.over = f.whole = true;
    f.pieces = [];
    if (rolling === f) rolling = null;
    films = films.filter(function(other) { return other !== f; });
    render();
  };
  // The PC says how much it has. Everything before that can go.
  f.saved = function(size) {
    sent.push([performance.now(), size - f.sent]);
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
  clip = null;  // The memory is for the film now. The finished video is loaded again afterwards.
  came = '';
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
          key: f.key, size: f.size, began: f.first, seconds: f.done, frames: f.frames, skipped: f.skipped, pause: f.pause,
          sharp: f.sharp, fps: camera.fps, width: f.width, height: f.height, codec: f.codec, why: f.why,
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

/* === The finished video === */
// The newest one that is not on this phone yet. The last one that was saved stays until then, so it can be saved again.
// One that the PC no longer has, because its sound was moved or its take was recorded again, must not be saved any more.
function choose() {
  if (clip && !made.videos.some(function(v) { return v.version === clip.version; })) clip = null;
  var next = made.videos.find(function(v) { return saved.indexOf(v.version) < 0; });
  if (next && (!clip || clip.version !== next.version)) {
    clip = Object.assign({parts: [], got: 0, file: null}, next);
    came = '';
  }
}
// A phone opens its list of apps only right after a tap, so the whole video has to be here before.
async function load() {
  for (;;) {
    var v = clip;
    if (!v || v.file || v.size > MEMORY || link !== 'on' || films.length) { await sleep(500); continue; }
    var ctl = new AbortController(), limit = setTimeout(function() { ctl.abort(); }, 30000);
    try {
      var r = await fetch('/api/video/' + v.key + '/' + v.version, {cache: 'no-store', signal: ctl.signal,
        headers: {Range: 'bytes=' + v.got + '-' + (Math.min(v.size, v.got + PIECE) - 1)}});
      if (r.status !== 206) throw new Error('The PC answered ' + r.status);
      var part = await r.blob();
      v.parts.push(part);
      v.got += part.size;
      if (v.got >= v.size) {
        v.file = new File(v.parts, v.name, {type: 'video/mp4'});
        v.parts = [];
      }
      render();
    } catch (e) { await sleep(2000); } finally { clearTimeout(limit); }
  }
}
function save() {
  var v = clip;
  if (performance.now() - tapped < 1500) return;  // A second tap while the list of apps opens.
  tapped = performance.now();
  function done(how) {
    came = how;
    tell({save: how});
    if ((how === 'shared' || how === 'download') && saved.indexOf(v.version) < 0) saved = saved.concat(v.version).slice(-20);
    try { localStorage.setItem('stagerig_camera_saved', saved.join(' ')); } catch (e) {}
    choose();
    render();
  }
  function download() {
    var a = document.createElement('a');
    a.href = URL.createObjectURL(v.file);
    a.download = v.name;
    a.click();
    setTimeout(function() { URL.revokeObjectURL(a.href); }, 60000);
    done('download');
  }
  if (v.plain || !navigator.canShare || !navigator.canShare({files: [v.file]})) return download();
  navigator.share({files: [v.file]}).then(function() { done('shared'); }, function(e) {
    v.plain = e.name !== 'AbortError';  // Then the next tap downloads it.
    done(v.plain ? e.name : 'closed');
  });
}
// What to do now, and after the tap where the video is.
function advice() {
  var how = apple ? 'Tap Save video. A list opens. Choose Save Video there, and it is in Photos.' : 'Tap Save video.';
  return came === 'shared' ? ['Video saved', 'Look in Photos, or in the app that you chose. You can film the next take.'] :
    came === 'download' ? ['Video downloaded', apple ? 'It is in the Files app, under Downloads. Open it there, tap the share button, then Save Video.' :
      'Look in the downloads of this phone. You can film the next take.'] :
    came === 'closed' ? ['Not saved yet', how] :
    came ? ['Not saved yet', 'The phone did not open its list (' + came + '). Tap Save video once more to download it.'] :
    ['Your video is ready', how];
}

/* === What this page shows === */
var MESSAGES = {
  start: ['One moment', ''],
  trying: ['One moment', 'The phone tries out how sharp it can film.'],
  asking: ['Allow the camera', 'Tap Allow when the phone asks. Third Hand films only while you record, and the video goes to your PC and nowhere else.'],
  denied: ['The camera is blocked', apple ?
    'Tap the button next to the address, then the three dots or Website Settings. Set Camera to Allow. Then tap Try again.' :
    'Allow the camera for this page in the settings of your browser. Then tap Try again.'],
  taken: ['The camera is in use', 'Another app or a call has it. Close that, then tap Try again.'],
  old: ['This phone can’t film', apple ? 'It needs iOS 16.4 or newer.' : 'Open this page in a current Chrome or Safari.'],
  broken: ['The camera did not start', 'Tap Try again. If that does not help, close the browser and scan the code again.'],
  hidden: ['One moment', '']
};
// What this phone films in, and why it is not 4K.
function quality() {
  var pictures = Math.round(camera.fps), wide = Math.max(camera.width, camera.height);
  return 'Films in ' + (wide >= 3840 ? '4K' : wide >= 1920 ? 'Full HD' : camera.width + ' × ' + camera.height) + ', ' +
    pictures + ' pictures a second.' + ({
      phone: ' This phone can’t keep up in 4K.', camera: ' This camera can’t do 4K.',
      power: ' Some pictures get lost. Switch off Low Power Mode on this phone.'
    }[camera.limit] || '');
}
function clock(seconds) { return Math.floor(seconds / 60) + ':' + String(Math.floor(seconds % 60) + 100).slice(1); }
// The finished video itself, over the picture of the camera, which goes on below it.
var watched = null;
function watch(v) {
  if (v === watched) return;
  if (watched) URL.revokeObjectURL(el('clip').src);
  watched = v;
  if (v) el('clip').src = URL.createObjectURL(v.file);
  else el('clip').removeAttribute('src');
  el('clip').hidden = !v;
}
function show(id, text) {
  if (el(id).textContent !== text) el(id).textContent = text;
  el(id).hidden = !text;
}
function render() {
  var title, text, go = '', body = 'message', time = '', here = clip && clip.file, fresh = here && saved.indexOf(clip.version) < 0;
  var left = films.filter(function(f) { return f !== rolling; }).reduce(function(sum, f) { return sum + f.size - f.sent; }, 0);
  if (link === 'pair') {
    title = 'Scan the code';
    text = 'In the Third Hand window on the PC, choose Camera. Then scan the code with this phone.';
  } else if (link === 'elsewhere' || link === 'busy') {
    title = link === 'busy' ? 'Another phone is filming' : 'Another phone is the camera now';
    text = link === 'busy' ? 'You can switch when the take is over.' : 'Only one phone films at a time.';
    go = 'Use this phone';
  } else if (!films.length && (fresh || here && came)) {
    body = fresh ? 'clip' : 'ready';
    title = advice()[0];
    text = advice()[1];
  } else if (state !== 'ready') {
    title = MESSAGES[state][0];
    text = MESSAGES[state][1];
    if (state === 'denied' || state === 'taken' || state === 'broken') go = 'Try again';
  } else if (rolling) {
    body = 'filming';
    title = 'Recording';
    time = clock(rolling.last);
    text = link === 'off' ? 'The PC does not answer. This phone films on and sends the video later.' :
      rolling.bits < rolling.full / 2 ? 'The connection is slow. The picture gets less sharp for now, so that all of it arrives.' : '';
  } else if (link === 'off') {
    body = 'waiting';
    title = 'Looking for the PC';
    text = 'Third Hand has to be open there, and this phone in the same network.' + (left ? ' Keep this page open. A video is still on this phone.' : '');
  } else if (films.length) {
    body = 'waiting';
    title = 'Saving the video';
    text = 'Keep this page open.' + (left > 1e6 ? ' ' + Math.ceil(left / 1e6) + ' MB to go.' : '');
  } else if (made.making || clip && !here) {
    body = 'ready';
    title = 'Ready';
    text = !clip || here ? 'The PC is making your video. It comes to this phone by itself, so keep this page open.' :
      clip.size > MEMORY ? 'Your video is too big for this page. Save it with the phone you play with.' :
      'Your video is on its way, ' + Math.floor(100 * clip.got / clip.size) + ' %.';
  } else {
    body = 'ready';
    title = 'Ready';
    text = quality() + ' ' + (matchMedia('(orientation: portrait)').matches ?
      'Turn the phone on its side for a wide picture. If the page does not turn with it, switch off the rotation lock.' :
      'Press Record on the phone you play with.');
  }
  if (here && !go && !rolling && !films.length && link !== 'pair') go = fresh ? 'Save video' : 'Save again';
  el('go').className = go === 'Save again' ? '' : 'primary';
  document.body.className = body;
  el('view').hidden = video.hidden = body === 'message';
  watch(body === 'clip' ? clip : null);
  show('title', title);
  show('text', text);
  // A screen reader hears the steps, not every percent.
  var said = text.replace(/, \d+ %\.$/, '.').replace(/ \d+ MB to go\.$/, '');
  if (el('say').textContent !== said) el('say').textContent = said;
  show('time', time);
  show('go', go);
  show('side', body === 'ready' ? (facing === 'user' ? 'Back camera' : 'Front camera') : '');
}

el('go').onclick = function() {
  if (/^Save/.test(el('go').textContent)) return save();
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
load();
openCamera();
})();
