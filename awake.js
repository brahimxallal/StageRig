// Keeps a phone's screen on. Browsers hide navigator.wakeLock on plain http pages, which is how
// phones open Third Hand, so they get a tiny silent video instead. Chrome ignores a hidden video
// that is muted or has no sound track, and no browser starts one before the first tap.
var keepAwake = (function() {
  var wanted = false, lock = null, video = null;

  function apply() {
    var on = wanted && document.visibilityState === 'visible';
    if ('wakeLock' in navigator) {
      if (on && !lock) {
        navigator.wakeLock.request('screen').then(function(sentinel) {
          lock = sentinel;
          keep.asks = false;
          // Leaving the page ends it, and somebody may be back before that is told.
          lock.addEventListener('release', function() { lock = null; setTimeout(apply, 1000); });
          if (!wanted) lock.release();
        }).catch(function() { keep.asks = true; });
      } else if (!on && lock) lock.release();
      return;
    }
    if (!on) {
      if (video) video.pause();
      return;
    }
    if (!video) {
      video = document.createElement('video');
      video.setAttribute('playsinline', '');
      video.setAttribute('aria-hidden', 'true');
      video.style.cssText = 'position:fixed;width:1px;height:1px;opacity:0;pointer-events:none';
      // Rewind by hand. iOS is reported to let the screen sleep during a video with the loop attribute.
      video.addEventListener('timeupdate', function() { if (video.currentTime > 1) video.currentTime = 0; });
      video.src = 'data:video/mp4;base64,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';
      document.body.appendChild(video);
    }
    var started = video.play();
    if (started) started.catch(function() {});
  }

  document.addEventListener('visibilitychange', apply);
  document.addEventListener('click', apply, true);
  function keep(on) {
    if (wanted === on) return;
    wanted = on;
    apply();
  }
  keep.asks = false;  // Safari gives the first one only after a tap.
  return keep;
})();
