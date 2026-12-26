// The camera page. This phone films while the PC records a take. The PC says what to do in the answers to /api/camera.
// There are two ways. The phone films by itself and sends the video in pieces, and each one is kept here until the PC has said that it is
// saved, so a break in the Wi-Fi costs nothing. Or it sends its picture live, and the PC writes it down, so that nothing is left to send after
// the take. That way has to prove itself first, with real pictures that arrive. When the PC has made the finished video, this page loads it, so
// that one tap puts it on the phone.
(function() {
'use strict';
var PIECE = 1024 * 1024;
var MEMORY = 300e6;              // Bytes of video this page keeps at most, a minute of 4K. A phone closes pages that take much more.
var WAITING = 120e6;             // What may wait for a slow Wi-Fi, so that the video is there soon after the take.
var LONGEST = 330;               // Seconds of a take in which no more than that has to wait.
var LEAST = 3e6;                 // Bits a second. 4K gets ugly below.
var FULL = 40e6;                 // Bits a second for 3840 x 2160 while the Wi-Fi carries them.
var SIZES = [[3840, 2160], [1920, 1080]];
// The first one that gives a film is taken. Older iPhones make a better picture if they are asked for High, and newer ones make what they like.
var TYPES = ['video/mp4;codecs=avc1.640033', 'video/mp4;codecs=avc1.42e01f', 'video/mp4'];
var IDLE = 600e3;                // Ms without a film after which nothing is sent live any more.
// On the Home Screen of an iPhone. There some versions of iOS take the camera away after seconds.
var alone = navigator.standalone === true;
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
function apart() { return /pair|elsewhere|busy/.test(link); }  // This phone is not the camera of the PC.

var page = random(), phone = remembered('stagerig_camera_phone', random());
var facing = remembered('stagerig_camera_side', 'environment');
var state = 'start';     // start, asking, trying, denied, taken, old, broken, hidden, ready. The PC knows these words.
var link = 'new';        // new, on, off, pair, elsewhere, busy
var hello = true, seen = 0, asked = '', rounds = 0;
var stream = null, recorder = null, camera = {}, opening = 0;
var known = {};          // What each camera of this phone films in, so that it is tried out only once.
var films = [], rolling = null, wake = function() {};
var phase = 'idle', since = 0;  // Where the take is, and when that began. The PC knows it, see _phase() in camera.py.
var wrong = '';          // Why the PC can't save a video now.
var heard = 0;           // When the PC last said anything. It does so every few seconds.
var way = 'pieces';      // How the PC takes the film that runs, or the next one: whip or pieces.
var gets = null;         // The size of the live picture that arrives there.
var live = null;         // The connection that sends it.
var proven = false;      // That way has shown real pictures for a while.
var tries = 0, again = 0, used = 0;  // How often it was tried, when it may be tried again, and when this phone last filmed.
var origin = 0;          // What the wall clock of this phone said when performance.now() began. WebRTC counts from there.
var samples = [], wire = null, rewire = 0, looked = function() {};
var pipe = 0;            // Bytes a second that the Wi-Fi carried lately, 0 while nobody knows.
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
    height: camera.height, fps: camera.fps, codec: camera.codec, limit: camera.limit, seen: seen, way: proven ? 'whip' : 'pieces',
    rolling: rolling && rolling.begun ? rolling.key : '',
    film: rolling && rolling.begun ? {key: rolling.key, began: rolling.first || null, origin: rolling.live ? origin : null, sharp: rolling.sharp,
      clock: samples.slice(-15)} : null}, more);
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
    heard = performance.now();
    hello = false;
    follow(r.data);
  }
  render();
}
// A dead network says nothing, and a question to it can hang for long. So the silence counts.
setInterval(function() {
  if (link !== 'on' || performance.now() - heard < (wire && wire.readyState === 1 ? 5000 : 8000)) return;
  link = 'off';
  if (wire) wire.close();
  wire = null;
  render();
}, 500);
async function listen() {
  var fails = 0, mine = ++rounds;
  while (mine === rounds && !apart()) {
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
  if (hello || apart()) return;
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
  var began = performance.now() - 1000 * answer.since;
  if (answer.phase !== phase || Math.abs(began - since) > 1000) since = began;  // A slow answer must not turn the clock back.
  phase = answer.phase;
  wrong = answer.wrong.replace(/(\d) /g, '$1\u00a0');  // A number and its unit stay on one line.
  way = answer.way;
  gets = answer.gets;
  choose();
  films.slice().forEach(function(f) { if (answer.films.indexOf(f.key) < 0) f.drop(); });
  // The PC takes a film in pieces after all if nothing of the live one arrived.
  if (rolling && (answer.roll !== rolling.key || rolling.live && way !== 'whip')) rolling.stop('');
  if (answer.roll && answer.roll + way !== asked && state === 'ready' && !rolling) {
    asked = answer.roll + way;
    if (way === 'whip') filmLive(answer.roll);
    else film(answer.roll);
  }
}

/* === The clocks === */
// How the clocks of phone and PC compare, found as NTP does it. Each look is [phone ms, PC seconds, ms for there and back], and the PC
// draws the line through them. A look can only be late, so of every five seconds the quickest one counts, here as on the PC.
function note(asked, pc) {
  var now = performance.now(), look = [(asked + now) / 2, pc, now - asked], last = samples[samples.length - 1];
  if (!last || Math.floor(last[0] / 5000) !== Math.floor(look[0] / 5000)) samples.push(look);
  else if (look[2] < last[2]) samples[samples.length - 1] = look;
  return look[2];
}
// The PC answers over a WebSocket, which nothing else has to pass. Without one it answers a plain question.
function connect() {
  if (wire || performance.now() < rewire) return;
  var mine = wire = new WebSocket('wss://' + location.host + '/api/ws');
  mine.onmessage = function(e) {
    var said = JSON.parse(e.data);
    heard = performance.now();
    if (typeof said.clock === 'number') looked(note(said.clock, said.pc));
    if (link === 'off') tell();
  };
  mine.onclose = function() {
    if (wire === mine) wire = null;
    rewire = performance.now() + 3000;
  };
}
// Resolves with the ms that it took there and back.
async function look() {
  if (wire && wire.readyState === 1) {
    var answered = new Promise(function(done) { looked = done; });
    wire.send(JSON.stringify({clock: performance.now()}));
    return Promise.race([answered, sleep(1000).then(function() { return 1000; })]);
  }
  try {
    var before = performance.now(), r = await fetch('/api/clock', {cache: 'no-store'}), after = r.ok && await r.json();
    if (after) return note(before, after.pc);
  } catch (e) {}
  return 1000;
}
// Many looks in a row find a moment in which the Wi-Fi is free. Ten are enough if one of them was quick.
async function burst() {
  var end = performance.now() + 2000, best = 1000;
  for (var n = 0; n < 40 && performance.now() < end && (n < 10 || best > 10); n++) {
    best = Math.min(best, await look());
    await sleep(25);
  }
}
// Again and again while this phone is ready, so that no take has to wait for it. A film fills the way to the PC, so there single looks do.
async function compare() {
  var last = -1e9;
  for (;;) {
    if (link === 'off') connect();
    if (link === 'on' && !document.hidden) {
      connect();
      if (rolling) await look();
      else if (performance.now() - last > 30000) {
        await burst();
        last = performance.now();
      }
    }
    await sleep(500);
  }
}

/* === The camera === */
// A recorder has to end before its camera does. Otherwise Safari loses what it has not handed over yet.
async function closeCamera() {
  var old = stream;
  opening++;
  stream = null;
  leave();
  if (recorder) await recorder.stop(true);
  if (!old) return;
  old.getTracks().forEach(function(t) { t.onended = null; t.stop(); });
  if (video.srcObject === old) video.srcObject = null;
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
  var before = closeCamera(), mine = opening, best = null, most = 0, open = 0;
  if (!window.MediaRecorder || !video.requestVideoFrameCallback || !navigator.mediaDevices) return set('old');
  set('asking');
  await before;
  try {
    for (var i = 0; i < SIZES.length && mine === opening; i++) {
      var size = await startCamera(SIZES[i], mine);
      if (!size) return;
      open = i;
      if (known[facing] && known[facing].long === Math.max(size[0], size[1])) return ready(known[facing]);
      set('trying');
      most = most || Math.max(size[0], size[1]);
      var tried = await tryTypes(size, mine);
      if (mine !== opening) return;
      if (tried && (!best || tried.share > best.share)) best = Object.assign(tried, {asked: i});
      if (best && best.share >= 0.9 || size[0] * size[1] <= 1920 * 1080) break;
    }
    if (!best) return set('old');
    if (best.asked !== open && !await startCamera(SIZES[best.asked], mine)) return;  // Nothing kept up, and that was the best of it.
    if (best.long < 3840) best.limit = most < 3840 ? 'camera' : 'phone';
    if (best.limit !== 'phone') known[facing] = best;  // A phone that was only hot gets another chance the next time.
    ready(best);
  } catch (e) {
    if (mine !== opening) return;
    closeCamera();
    set(e.name === 'NotAllowedError' ? 'denied' : e.name === 'NotReadableError' || e.name === 'AbortError' ? 'taken' : 'broken');
  }
}
function ready(found) {
  camera = found;
  used = performance.now();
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
  await Promise.race([new Promise(function(done) { video.requestVideoFrameCallback(done); }), sleep(8000).then(function() { throw silent(); })]);
  if (mine === opening) return [video.videoWidth, video.videoHeight];
}
// What is in the slices of a film, read from the boxes of the file: the size and the kind of its pictures, how many there are, and their seconds.
async function look_inside(slices) {
  var view = new DataView(await new Blob(slices).arrayBuffer()), found = {width: 0, height: 0, codec: '', count: 0, seconds: 0};
  var scale = 1, usual = 0, each = 0;
  function four(at) { return String.fromCharCode(view.getUint8(at), view.getUint8(at + 1), view.getUint8(at + 2), view.getUint8(at + 3)); }
  function walk(at, end) {
    while (at + 8 <= end) {
      var size = view.getUint32(at), kind = four(at + 4), start = at + 8, stop = Math.min(at + size, end);
      if (size < 8) return;
      if (/moov|trak|mdia|minf|stbl|mvex|moof|traf/.test(kind)) walk(start, stop);
      else if (kind === 'mdhd') scale = view.getUint32(start + (view.getUint8(start) ? 20 : 12));
      else if (kind === 'trex') usual = view.getUint32(start + 12);
      else if (kind === 'stsd') {
        found.codec = four(start + 12);
        found.width = view.getUint16(start + 40);
        found.height = view.getUint16(start + 42);
      } else if (kind === 'tfhd') {
        var said = view.getUint32(start);
        each = said & 8 ? view.getUint32(start + 8 + 8 * (said & 1) + 2 * (said & 2)) : usual;
      } else if (kind === 'trun') {
        var flags = view.getUint32(start), count = view.getUint32(start + 4), row = start + 8 + 4 * (flags & 1) + (flags & 4);
        var wide = 4 * ((flags >> 8 & 1) + (flags >> 9 & 1) + (flags >> 10 & 1) + (flags >> 11 & 1));
        for (var n = 0; n < count; n++) found.seconds += (flags & 256 ? view.getUint32(row + n * wide) : each) / scale;
        found.count += count;
      }
      at += size;
    }
  }
  try { walk(0, view.byteLength); } catch (e) { found.count = 0; }  // Half a box. No film that anybody can play.
  return found;
}
// Browsers say that they can do what they can't, so a film of the real picture has to come out with everything in it.
async function tryTypes(size, mine) {
  var bits = Math.round(wish(size)), found = null;
  for (var i = 0; i < TYPES.length && !found && mine === opening; i++) {
    if (MediaRecorder.isTypeSupported(TYPES[i])) found = await tryOut(TYPES[i], bits);
    if (found) Object.assign(found, {type: TYPES[i], bits: bits});
  }
  return found;
}
async function tryOut(type, bits) {
  var slices = [], first = null, last = null, over = false;
  try { recorder = record(type, bits, 1000, function(slice) { slices.push(slice); }); } catch (e) { return null; }
  video.requestVideoFrameCallback(function picture(now, meta) {
    last = [now, meta.presentedFrames];
    first = first || last;
    if (!over) video.requestVideoFrameCallback(picture);
  });
  await recorder.stop();  // Right after the first slice, so this takes a second or two.
  over = true;
  if (!first || last[1] === first[1]) throw silent();
  var found = await look_inside(slices);
  if (!found.count || !/^avc[13]$/.test(found.codec)) return null;
  // In a second or so, a picture more or less is nothing.
  var fps = (last[1] - first[1]) * 1000 / (last[0] - first[0]), told = stream ? stream.getVideoTracks()[0].getSettings().frameRate || 30 : 30;
  if (Math.abs(fps - told) < 3) fps = told;
  measure(slices);
  return {share: Math.min(1, found.count / found.seconds / Math.min(30, fps)), fps: fps, limit: '', codec: 'avc',
    width: found.width, height: found.height, long: Math.max(found.width, found.height)};
}

/* === Filming === */
// A film of the picture without sound, because with sound Safari gives the pictures the coarse times of that. piece() gets the slices in their
// order, and joined they are the file. A slice ends at a key frame, so there has to be one as often.
function record(type, bits, every, piece) {
  var picture = new MediaStream(stream.getVideoTracks());
  var maker = new MediaRecorder(picture, {mimeType: type, videoBitsPerSecond: bits, videoKeyFrameIntervalDuration: every});
  var limit = 0, over = new Promise(function(done) { maker.onstop = done; }).then(function() {
    clearTimeout(limit);
    if (recorder === mine) recorder = null;
  });
  function end() { if (maker.state !== 'inactive') maker.stop(); }
  maker.ondataavailable = function(e) {
    if (e.data.size) piece(e.data);
    if (limit) end();
  };
  maker.start(every);
  var mine = {over: over, stop: function(now) {
    // Safari gives an empty last slice if it is stopped while it fetches one, and that costs two seconds. Right after a slice it fetches none.
    if (now) end();
    else limit = limit || setTimeout(end, 6000);
    return over;
  }};
  return mine;
}
// Bits a second for the next film. A recorder keeps them until the end, so it gets no more than the Wi-Fi carried lately, and what then
// has to wait on this phone still fits for a long take.
function bitsFor(full) {
  return pipe ? Math.round(Math.max(LEAST, Math.min(full, 8 * (0.8 * pipe + WAITING / LONGEST)))) : full;
}
function held() { return films.reduce(function(sum, f) { return sum + f.size - f.sent; }, 0); }
function film(key) {
  var bits = bitsFor(camera.bits), asked = performance.now(), heard = asked, seen = asked;
  var f = {key: key, begun: false, over: false, whole: false, why: '', first: 0, last: 0, sharp: bits / camera.bits, pieces: [], size: 0, sent: 0,
    width: video.videoWidth, height: video.videoHeight, codec: camera.codec};
  function failed(why) {
    known = {};  // What worked before doesn't now.
    f.stop(why);
    openCamera();
  }
  // Once a second. A camera or a recorder that gives nothing any more doesn't always say so.
  var watch = setInterval(function() {
    var now = performance.now();
    if (now - seen > 5000) failed('ended');
    else if (now - heard > 12000) failed('error');
  }, 1000);
  function picture(now, meta) {
    if (f.over) return;
    video.requestVideoFrameCallback(picture);
    // When the camera took it, if the browser tells. One from before the start is not in the film.
    var at = Math.abs(meta.captureTime - now) < 1000 ? meta.captureTime : now;
    seen = performance.now();
    if (at < asked) return;
    f.first = f.first || at;
    f.last = (at - f.first) / 1000;
    if (f.begun) return;
    f.begun = true;  // From here on everything is in the video, so the PC may start the take.
    render();
    tell();
  }
  // It ends by itself after this, with everything that is complete.
  f.stop = async function(why, now) {
    if (f.over && now) mine.stop(true);
    if (f.over) return;
    f.over = true;
    f.why = why;
    clearInterval(watch);
    if (rolling === f) rolling = null;
    render();
    if (!now && !why) await sleep(500);  // A little more than the take, because some versions of Safari lose the end.
    await mine.stop(now || Boolean(why));
    f.whole = true;
    wake();
  };
  f.drop = function() {
    clearInterval(watch);
    f.over = f.whole = true;
    f.pieces = [];
    mine.stop(true);
    if (rolling === f) rolling = null;
    films = films.filter(function(other) { return other !== f; });
    render();
  };
  // The PC says how much it has. Everything before that can go.
  f.saved = function(size) {
    f.sent = size;
    while (f.pieces.length && f.pieces[0].at + f.pieces[0].data.size <= size) f.pieces.shift();
  };
  f.next = function() {
    var parts = [], size = 0, seconds = 0;
    for (var i = 0; i < f.pieces.length && size < PIECE; i++) {
      var skip = Math.max(0, f.sent - f.pieces[i].at), part = f.pieces[i].data.slice(skip, skip + PIECE - size);
      parts.push(part);
      size += part.size;
      seconds = f.pieces[i].seconds;
    }
    return {body: new Blob(parts), about: 'key=' + f.key + '&at=' + f.sent + '&seconds=' + seconds.toFixed(2) + '&of=' + (f.whole ? f.size : 0)};
  };
  films.forEach(function(other) { other.stop('', true); });  // The take before may still be at its last slice.
  leave();  // A phone may not have two encoders for this size.
  try {
    var mine = recorder = record(camera.type, bits, 2000, function(slice) {
      heard = performance.now();
      if (f.whole) return;
      f.pieces.push({at: f.size, data: slice, seconds: (heard - (f.first || asked)) / 1000});
      f.size += slice.size;
      if (held() > MEMORY) f.stop('memory');
      wake();
    });
  } catch (e) {
    clearInterval(watch);
    known = {};
    return openCamera();
  }
  mine.over.then(function() { if (!f.over) failed('error'); });
  films.push(f);
  roll(f);
  video.requestVideoFrameCallback(picture);
}
function roll(f) {
  rolling = f;
  used = performance.now();
  clip = null;  // The memory is for the film now. The finished video is loaded again afterwards.
  came = '';
  render();
}

/* === The live way === */
function wish(size) { return FULL * Math.pow(Math.min(1, size[0] * size[1] / (3840 * 2160)), 0.75); }
// Sends the picture, without sound, because that comes from Live. Everything goes to the address of this page, so there is one certificate and
// one cookie. The picture itself goes straight to the PC.
async function publish(size) {
  var pc = new RTCPeerConnection({iceServers: []}), track = stream.getVideoTracks()[0], most = wish(size);
  var one = {pc: pc, where: '', sender: null, size: size, most: most, since: performance.now()};
  try {
    origin = origin || performance.timeOrigin;
    var tr = pc.addTransceiver(track, {direction: 'sendonly', streams: [stream],
      sendEncodings: [{maxBitrate: most, maxFramerate: 30, scaleResolutionDownBy: 1}]});
    one.sender = tr.sender;
    var kinds = RTCRtpReceiver.getCapabilities('video').codecs, codec = null;
    // One kind of H.264 only, the better one where there is a choice. The PC would take the plain one if both were offered.
    ['640c', '42e0'].forEach(function(profile) {
      codec = codec || kinds.find(function(c) {
        return /h264/i.test(c.mimeType) && /packetization-mode=1/.test(c.sdpFmtpLine) &&
          new RegExp('profile-level-id=' + profile, 'i').test(c.sdpFmtpLine);
      });
    });
    tr.setCodecPreferences([codec].concat(kinds.filter(function(c) { return /rtx/i.test(c.mimeType); })));
    var how = tr.sender.getParameters();
    how.degradationPreference = 'maintain-resolution';
    await tr.sender.setParameters(how);
    await pc.setLocalDescription();
    await until(pc, 'icegatheringstatechange', 1500, function() { return pc.iceGatheringState === 'complete'; });
    var r = await fetch('/whip?page=' + page, {method: 'POST', headers: {'Content-Type': 'application/sdp'}, body: pc.localDescription.sdp});
    if (r.status !== 201) throw new Error('The PC answered ' + r.status);
    one.where = r.headers.get('Location');
    // The answer repeats the low level of the offer, with which an encoder may refuse 4K. And WebRTC would begin at 300 kbit/s, where the
    // encoder of an iPhone can stay.
    var sdp = (await r.text()).replace(/(profile-level-id=[0-9a-f]{4})[0-9a-f]{2}/gi, function(all, kind) { return kind + '33'; })
      .replace(/a=fmtp:\d+ \S*profile-level-id=\S+/g, function(line) {
        return line + ';x-google-start-bitrate=' + Math.round(most * 0.0006) + ';x-google-max-bitrate=' + Math.round(most / 1000);
      });
    await pc.setRemoteDescription({type: 'answer', sdp: sdp});
    var there = await until(pc, 'connectionstatechange', 8000, function() { return pc.connectionState === 'connected'; });
    if (!there) throw new Error('No way to the PC');
    pc.addEventListener('connectionstatechange', render);
    return one;
  } catch (e) {
    hang(one);
    throw e;
  }
}
function until(target, name, ms, yes) {
  return new Promise(function(done) {
    function look() { if (yes()) done(true); }
    target.addEventListener(name, look);
    look();
    setTimeout(function() { done(false); }, ms);
  });
}
function hang(one) {
  if (one.where) fetch(one.where, {method: 'DELETE', keepalive: true}).catch(function() {});  // Also while the page goes away.
  one.pc.close();
}
function leave() {
  if (live) hang(live);
  live = null;
  proven = false;
}
async function going(one) {
  var out = {};
  (await one.sender.getStats()).forEach(function(s) { if (s.type === 'outbound-rtp') out = s; });
  return {at: performance.now(), size: [out.frameWidth || 0, out.frameHeight || 0], pictures: out.framesEncoded || 0, bytes: out.bytesSent || 0,
    qp: out.qpSum || 0};
}
function same(a, b) { return Boolean(a && b) && Math.max(a[0], a[1]) === Math.max(b[0], b[1]) && Math.min(a[0], a[1]) === Math.min(b[0], b[1]); }
// Off and on again, for an encoder that stands still.
async function shake(one) {
  for (var on of [false, true]) {
    var how = one.sender.getParameters();
    how.encodings[0].active = on;
    await one.sender.setParameters(how);
    await sleep(200);
  }
}
// Whether everything that this page sends arrives, in its whole size and at its full rate, once a second. A picture that stands still needs few
// bits, so then the encoder has to say that it left nothing out.
async function prove() {
  var before = null, good = 0, slow = 0, shaken = false;
  for (;;) {
    await sleep(1000);
    var now = performance.now(), size = [video.videoWidth, video.videoHeight];
    var may = window.RTCPeerConnection && link === 'on' && state === 'ready' && way === 'whip' && !films.length;
    if (!live) {
      // Many minutes without a film: sending would only make this phone hot and the Wi-Fi full. The next film goes in pieces then.
      if (!may || rolling || tries >= 3 || now < again || now - used > IDLE) continue;
      var mine = opening;
      try {
        var one = await publish(size);
        if (mine !== opening || rolling || live) { hang(one); continue; }
        live = one;
        before = null;
        good = slow = 0;
        shaken = false;
      } catch (e) {
        tries++;
        again = now + 30000;
      }
      continue;
    }
    if (rolling ? !rolling.live : !may || now - used > IDLE) { leave(); continue; }
    try {
      var is = await going(live), seconds = before ? (is.at - before.at) / 1000 : 0, count = before ? is.pictures - before.pictures : 0;
      var bits = before ? 8 * (is.bytes - before.bytes) / seconds : 0, coarse = count ? (is.qp - before.qp) / count : 0;
      var fine = coarse > 0 && coarse <= 28;
      var ok = before && same(is.size, size) && same(gets, size) && count >= 0.9 * Math.min(30, camera.fps) * seconds &&
        (fine || bits >= live.most / 2);
      live.sharp = fine ? 1 : Math.min(1, bits / live.most);
      slow = before && count < 5 * seconds ? slow + 1 : 0;
      if (slow === 2 && !shaken) {
        shaken = true;
        await shake(live);
      }
      before = is;
      good = ok ? good + 1 : 0;
      if (ok) live.since = now;
      if (!proven && good >= 3) {
        proven = true;
        tell();
        render();
      } else if (!rolling && now - live.since > (proven ? 4000 : 15000)) {  // Then this phone films by itself, and tries it once more later.
        leave();
        tell();
        tries++;
        again = now + 30000;
      }
    } catch (e) { before = null; }
  }
}
// The PC writes down what this phone sends anyway, so there is nothing to do here but to go on.
function filmLive(key) {
  if (!live) return;  // The PC notices, and asks for pieces.
  roll({key: key, live: true, begun: true, sharp: live.sharp || 1, stop: function() {
    used = performance.now();
    rolling = null;
    render();
  }});
}

/* === Sending === */
// How fast it goes. Every piece goes as fast as it can, so this is what the Wi-Fi carries.
function noted(bytes, ms) {
  if (bytes < 256 * 1024) return;
  var now = bytes * 1000 / Math.max(1, ms);
  pipe = pipe ? pipe * 0.7 + now * 0.3 : now;
}
// Before the first film, the one that was made to try out the phone shows it. The PC doesn't keep that.
async function measure(slices) {
  var all = new Blob(slices);
  for (var at = 0; at < all.size && at < 6 * PIECE && link === 'on' && !films.length; at += PIECE) {
    var part = all.slice(at, at + PIECE), before = performance.now();
    try {
      await post('/api/piece?key=trial&at=0', part, 5000, 'application/octet-stream');
      noted(part.size, performance.now() - before);
    } catch (e) { return noted(part.size, performance.now() - before); }
  }
}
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
        var piece = f.next(), before = performance.now();
        r = await post('/api/piece?' + piece.about, piece.body, 20000, 'application/octet-stream');
        noted(piece.body.size, performance.now() - before);
      } else {
        if (!f.compared) {  // Nothing else is on its way now. With the looks before the film these show how far apart the clocks run.
          f.compared = true;
          await burst();
        }
        r = await post('/api/done', {
          key: f.key, size: f.size, began: f.first, seconds: f.last, sharp: f.sharp, fps: camera.fps,
          width: f.width, height: f.height, codec: f.codec, why: f.why,
          clock: samples.filter(function(s) { return s[0] > f.first - 40000 && s[0] < f.first + f.last * 1000 + 40000; })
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
    if (!v || v.file || v.size > MEMORY || link !== 'on' || films.length || rolling) { await sleep(500); continue; }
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
    setTimeout(function() { if (came === how) came = ''; }, 60000);  // Then the page is there for the next take again.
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
  asking: ['Allow the camera', 'Tap Allow when the phone asks. The picture goes to your PC and nowhere else, and it is saved only while you record.'],
  denied: ['The camera is blocked', apple ?
    'Tap the button next to the address, then the three dots or Website Settings. Set Camera to Allow. Then tap Try again.' :
    'Allow the camera for this page in the settings of your browser. Then tap Try again.'],
  taken: ['The camera is in use', 'Another app or a call has it. Close that, then tap Try again.'],
  old: ['This phone can’t film', apple ? 'It needs iOS 16.4 or newer.' : 'Open this page in a current Chrome or Safari.'],
  broken: ['The camera did not start', 'Tap Try again. If that does not help, close the browser and scan the code again.'],
  hidden: ['One moment', '']
};
var HOME = 'Open this page in Safari. From the Home Screen the phone takes the camera away while it films.';
var sleepy = / OS 16_|Version\/16/.test(navigator.userAgent);  // Newer ones keep the screen on by themselves while the camera films.
// The steps of a video in the words of the tally, and in plain ones for a screen reader.
var STEPS = {
  audio: [['CAPTURING', 'AUDIO'], 'Editing: capturing the sound'], levels: [['AUTO-', 'LEVELING'], 'Editing: setting the levels'],
  frame: [['AUTO-', 'FRAMING'], 'Editing: framing'], export: [['EXPORTING', 'HD'], 'Editing: writing the video']
};
// Where the take is. The PC knows it, but not that the way to it is gone, and only this phone knows whether it really films.
function where() {
  if (link === 'off') return 'lost';
  if (films.length && !rolling) return 'uploading';
  return phase === 'idle' || !rolling && /count_in|recording/.test(phase) ? 'ready' : phase;
}
function digits(number) { return String(100 + Math.floor(number)).slice(1); }
function percent() {
  var sum = films.reduce(function(sum, f) { return [sum[0] + f.sent, sum[1] + f.size]; }, [0, 0]);
  return sum[1] ? Math.min(99, Math.floor(100 * sum[0] / sum[1])) : 99;  // The PC still has to say that it has all of it.
}
// The big line of a phase: a small word above it, its parts, what joins them on one line, and the same in plain words.
function letters(now) {
  var size = Math.max(camera.width, camera.height) >= 3840 ? '4K ' + Math.round(camera.fps) : Math.min(camera.width, camera.height) + 'p';
  var step = STEPS[made.making && made.making.step] || STEPS.audio, seconds = Math.max(0, performance.now() - since) / 1000;
  return {
    ready: ['', ['READY', size], ' · ', 'Ready'],
    count_in: ['', ['COUNT-IN'], '', 'Count-in'],
    recording: ['', ['REC', digits(seconds / 60) + ':' + digits(seconds % 60)], ' · ', 'Recording'],
    uploading: ['', ['UPLOADING', percent() + '%'], ' ', 'Uploading the video'],
    editing: ['EDITING:', step[0], step[0][0].slice(-1) === '-' ? '' : ' ', step[1]],
    saved: ['', ['SAVED', '& READY'], ' ', 'Saved and ready'],
    lost: ['', ['RECON', 'NECTING…'], '', 'Reconnecting']
  }[now];
}
// As big as the band allows. Long words stand below each other where the letters get bigger that way. All digits are equally wide, so a clock
// doesn't change the size. A capital is 0.7 of its letter size high, a gap 0.2, and 0.2 stays free above and below, as far as a p goes down.
var fitted = '';
function fit(step, parts, glue) {
  var word = el('word'), pieces = word.children, band = el('tally');
  var shape = [step, parts.join(glue).replace(/\d/g, '0'), innerWidth, innerHeight].join();
  show('step', step);
  [parts[0], parts.length > 1 ? glue : '', parts[1] || ''].forEach(function(text, i) {
    if (pieces[i].textContent !== text) pieces[i].textContent = text;
  });
  if (shape === fitted) return;
  fitted = shape;
  function width(part) { return part.getBoundingClientRect().width; }
  word.className = glue || /-$/.test(parts[0]) ? '' : 'cut';
  word.style.fontSize = '100px';
  var look = getComputedStyle(band), wide = band.clientWidth - parseFloat(look.paddingLeft) - parseFloat(look.paddingRight) - 16;
  var high = band.clientHeight - parseFloat(look.paddingBottom), above = step ? 0.5 : 0;
  var one = Math.min(100 * wide / width(word), high / (1.1 + above));
  var longer = Math.max(width(pieces[0]) * (word.className ? 1.1 : 1), width(pieces[2]));  // A hyphen may follow the first part.
  var two = parts.length > 1 ? Math.min(100 * wide / longer, high / (2 + above)) : 0;
  var size = two > one * 1.15 ? two : one;
  if (size === two) word.classList.add('two');
  word.style.fontSize = Math.floor(size) + 'px';
  el('step').style.fontSize = Math.round(size * 0.42) + 'px';
}
// The finished video itself, over the picture of the camera, which goes on below it. Who wants less motion sees one picture of it.
var watched = null, address = '';
function watch(v) {
  if (v === watched) return;
  if (watched) URL.revokeObjectURL(address);
  watched = v;
  el('clip').hidden = !v;
  if (!v) return el('clip').removeAttribute('src');
  var still = matchMedia('(prefers-reduced-motion: reduce)').matches;
  address = URL.createObjectURL(v.file);
  el('clip').autoplay = !still;
  el('clip').src = address + (still ? '#t=1' : '');
}
function show(id, text) {
  if (el(id).textContent !== text) el(id).textContent = text;
  el(id).hidden = !text;
}
// Why the picture is not 4K, and what to do next.
function hint() {
  return (sleepy && keepAwake.asks ? 'Tap the screen once, so that it stays on. ' : '') +
    ({phone: 'This phone can’t keep up in 4K. ', camera: 'This camera can’t do 4K. '}[camera.limit] || '') +
    (camera.fps < 28 ? 'It gives only ' + Math.round(camera.fps) + ' pictures a second, more light can help. ' : '') +
    (alone ? HOME : matchMedia('(orientation: portrait)').matches ? 'For a wide picture turn the phone on its side, without the rotation lock.' :
      'Press Record on the phone you play with.');
}
// What is in the way of filming: a title, what to do, and the button for it.
function trouble(now) {
  if (link === 'pair') return ['Scan the code', 'In the Third Hand window on the PC, choose Camera. Then scan the code with this phone.', ''];
  if (link === 'elsewhere') return ['Another phone is the camera now', 'Only one phone films at a time.', 'Use this phone'];
  if (link === 'busy') return ['Another phone is filming', 'You can switch when the take is over.', 'Use this phone'];
  if (state === 'ready' && link !== 'new') return wrong && now === 'ready' ? ['The PC can’t save videos now', wrong, ''] : null;
  var said = MESSAGES[state] || MESSAGES.start;
  return [said[0], alone && !/asking|trying/.test(state) ? HOME : said[1], /denied|taken|broken/.test(state) ? 'Try again' : ''];
}
// The line next to the picture. While a take runs, nothing stands there without a need.
function beside(now) {
  if (now === 'lost' && rolling && !rolling.live) return 'This phone films on and sends the video later.';
  if (now === 'lost') return 'Third Hand has to be open on the PC, and this phone in the same network.' +
    (films.length ? ' Keep this page open. A video is still on this phone.' : '');
  if (rolling) return rolling.sharp < 0.5 ? 'The connection is slow, so this video gets less sharp and all of it arrives.' : '';
  if (now === 'uploading') return (wrong && wrong + ' ') + 'Keep this page open.';
  if (now === 'editing') return 'The video comes to this phone by itself, so keep this page open.';
  if (clip && !clip.file) return clip.size > MEMORY ? 'Your video is too big for this page. Save it with the phone you play with.' :
    'Your video is on its way to this phone.';
  return hint();
}
function render() {
  var now = where(), here = clip && clip.file, fresh = here && saved.indexOf(clip.version) < 0;
  var idle = !rolling && !films.length && now !== 'editing', clear = fresh && idle && !apart();  // Then the finished video wants to be saved.
  var why = clear ? null : trouble(now), offered = !why && idle && (fresh || here && came && now !== 'lost') ? advice() : null;
  var tally = why || state !== 'ready' && /ready|saved/.test(now) ? null : letters(now);
  var said = why || offered || ['', beside(now)], go = why ? why[2] : here && idle ? (fresh ? 'Save video' : 'Save again') : '';
  document.body.className = why ? 'message' : (tally ? now : '') + (offered ? '' : ' told') + (clear ? ' clip' : '');
  el('view').hidden = video.hidden = Boolean(why);
  el('tally').hidden = el('edge').hidden = !tally;
  if (tally) fit(tally[0], tally[1], tally[2]);
  watch(clear ? clip : null);
  show('title', said[0] || tally[3]);
  show('text', said[1]);
  show('go', go);
  el('go').className = go === 'Save again' ? '' : 'primary';
  show('side', tally && !offered && !rolling && /ready|saved/.test(now) ? (facing === 'user' ? 'Back camera' : 'Front camera') : '');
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
  if (apart()) return;
  if (document.hidden) {
    if (rolling) rolling.stop('hidden', true);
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
setInterval(render, 250);  // For the clock of the take.
document.fonts.addEventListener('loadingdone', function() {  // The letters were measured in another font.
  fitted = '';
  render();
});

keepAwake(true);
render();
listen();
compare();
send();
prove();
load();
openCamera();
})();
