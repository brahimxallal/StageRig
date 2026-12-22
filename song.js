/* Shared Song and read-only band chart. No audio or analysis runs in the browser. */
var Song = (function(){
  var chart, signature, playing=false, beat=0, sampled=0, bpm=120, shift=0, personal=0;
  var display='Pro', band=false, active=-1, timer, poll, waiting=false, revision='', lastTime;
  var sharp='C C# D D# E F F# G G# A A# B'.split(' ');
  var flat='C Db D Eb E F Gb G Ab A Bb B'.split(' ');
  function id(n){return document.getElementById(n);}
  function button(parent,label,fn){
    var b=document.createElement('button');
    b.textContent=label;
    if(fn) b.onclick=fn; else b.disabled=true;
    parent.appendChild(b);
    return b;
  }
  function pos(){return beat+(playing?(performance.now()-sampled)*bpm/60000:0);}
  function clock(s){
    var next=Number(s.transpose)||0;
    if(next!==shift){shift=next;signature='';}
    if(s.song_time!==lastTime || s.is_playing!==playing || s.tempo!==bpm){
      var delta=s.song_time-pos();
      beat=playing && s.is_playing && Math.abs(delta)<.25 ? pos()+delta*.65 : s.song_time||0;
      sampled=performance.now();lastTime=s.song_time;playing=s.is_playing;bpm=s.tempo;
    }
  }
  function mod(n){return (n%12+12)%12;}
  function spelling(){
    var pc=mod(chart.key.tonic_pc+shift+personal+(chart.key.mode==='minor'?3:0));
    return [1,3,5,6,8,10].indexOf(pc)>=0?flat:sharp;
  }
  function label(c){
    if(!c)return '—';
    if(display==='Nashville')return c.nashville;
    var names=spelling(), amount=shift+personal;
    return (display==='Clean'?c.clean_symbol:c.symbol).replace(/(^|\/)([A-G][#b]?)/g,function(all,prefix,note){
      return prefix+names[mod(Math.max(flat.indexOf(note),sharp.indexOf(note))+amount)];
    });
  }
  function post(body){
    return fetch('/api/studio',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})
      .then(function(r){return r.json();}).then(function(r){
        if(!r.ok) {notify(r.error||'Check Studio');waiting=false;}
        refresh();
      }).catch(function(){waiting=false;notify('Check the connection.');});
  }
  function prepare(query){
    waiting=true;
    var muted=Array.prototype.map.call(document.querySelectorAll('#parts input:checked'),function(el){return el.value;});
    post({action:'studio_instant',query:query,grid_lock:id('lockGrid').checked,pro_chords:id('refineSong').checked,mute:muted});
  }
  function picker(c){
    openDialog('Edit chord at beat '+c.beat_start,
      '<div class="field"><label for="chordEdit">Concert chord</label><input id="chordEdit" maxlength="12"></div><div class="quick-parts" id="roots"></div><div id="qualities" class="quick-parts"></div><button class="cta primary" id="saveChord">Save chord</button>',function(){
        var input=id('chordEdit');input.value=c.symbol;
        (chart.key.prefer_flats?flat:sharp).forEach(function(n){button(id('roots'),n,function(){input.value=n;}).className='q-btn';});
        ['m','7','maj7','m7','m9','9','dim','sus4'].forEach(function(q){button(id('qualities'),q,function(){input.value=input.value.replace(/^([A-G][#b]?).*$/,'$1')+q;}).className='q-btn';});
        id('saveChord').onclick=function(){post({action:'studio_edit_chord',beat_start:c.beat_start,symbol:input.value.trim()});closeDialog();};
      });
  }
  function exportCho(){
    var lines=['{title: '+chart.title+'}','{artist: '+chart.artist+'}'];
    chart.sections.forEach(function(s){
      lines.push('{comment: '+s.name+'}');
      chart.chords.filter(function(c){return c.beat_start>=s.beat_start&&c.beat_start<s.beat_end;}).forEach(function(c){
        lines.push('['+label(c)+'] '+c.bar+'.'+c.beat_in_bar);
      });
    });
    var a=document.createElement('a');
    a.href=URL.createObjectURL(new Blob([lines.join('\n')],{type:'text/plain'}));
    a.download='StageRig.cho';a.click();setTimeout(function(){URL.revokeObjectURL(a.href);},5000);
  }
  function build(){
    active=-1;
    var map=id('barMap'),m=chart.count_in_beats;
    map.innerHTML='';
    id('songTitle').textContent=chart.title+(chart.artist?' — '+chart.artist:'')+' / '+chart.bpm+' BPM';
    id('concert').textContent='Concert '+chart.key.label+' / Play '+spelling()[mod(chart.key.tonic_pc+shift+personal)];
    function jump(b){return band?null:function(){post({action:'studio_bar',beat_start:b});};}
    chart.sections.forEach(function(s){
      button(map,s.name,jump(s.beat_start)).className='sectionJump';
      for(var b=s.beat_start;b<s.beat_end;b+=m){
        var spans=chart.chords.filter(function(c){return c.beat_start<b+m&&c.beat_end>b;});
        var cell=button(map,spans.map(label).join(' ')||'—',jump(b));
        cell.id='measure'+Math.floor(b/m);
        cell.title='Bar '+(Math.floor(b/m)+1);
        if(spans.some(function(c){return c.confidence<.65;}))cell.className='uncertain';
      }
    });
    id('pulse').innerHTML='<i></i>'.repeat(m);
  }
  function draw(){
    if(!chart||!id('songChart')||document.hidden)return;
    if(!signature){build();signature='built';}
    var t=pos(),m=chart.count_in_beats,bar=Math.floor(t/m);
    var i=chart.chords.findIndex(function(c){return c.beat_end>t;});
    var current=i>=0&&chart.chords[i].beat_start<=t?chart.chords[i]:null;
    var next=current?chart.chords[i+1]:chart.chords[i];
    var j=chart.sections.findIndex(function(s){return s.beat_end>t;});
    var section=chart.sections[j],up=chart.sections[j+1];
    id('current').textContent=label(current);
    id('upcoming').textContent=label(next);
    id('upcoming').parentNode.classList.toggle('soon',!!next&&next.beat_start-t<=1.5);
    id('where').textContent=(t<m?'Count in':section?section.name:'End')+' / Bar '+(bar+1);
    id('notice').textContent=section&&up?up.name+' in '+Math.ceil((up.beat_start-t)/m)+' bars':'';
    if(!band){
      id('editChord').disabled=!current;
      id('editChord').onclick=function(){if(current)picker(current);};
    }
    var dots=id('pulse').children;
    for(var n=0;n<dots.length;n++)dots[n].className=n===Math.floor(t)%m?'lit':'';
    if(active!==bar){
      var old=id('measure'+active),cell=id('measure'+bar);
      if(old)old.classList.remove('current');
      if(cell){cell.classList.add('current');id('barMap').scrollTop=cell.offsetTop-cell.offsetHeight;}
      active=bar;
    }
  }
  function show(c){
    id('songChart').hidden=!c;
    if(!c){chart=null;signature='';return;}
    var rev=JSON.stringify([c.audio_file,c.tier,c.chords]);
    if(rev!==revision){revision=rev;signature='';}
    chart=c;draw();
  }
  function refresh(){
    clearTimeout(poll);
    if(!id('songForm'))return;
    fetch('/api/studio').then(function(r){return r.json();}).then(function(s){
      if(!id('songForm'))return;
      id('songStatus').textContent=s.message|| (s.enabled?'Ready for a title':'Enable Cover Studio on the PC first.');
      id('cancelSong').hidden=!s.busy;
      id('enableSong').hidden=s.enabled||!s.local||app.state.demo||s.busy;
      id('songPlay').disabled=!s.enabled;
      id('deviceTools').hidden=!s.local||!s.enabled||s.busy;
      id('provider').textContent=(s.provider==='dml'?'DirectML GPU':'CPU')+' · '+(s.reason||'');
      id('refineNow').hidden=s.busy||!s.chart||s.chart.tier==='pro';
      id('refineNow').disabled=!!app.state.is_playing;
      id('revealSong').hidden=!s.local||!s.ready;
      id('sendSong').textContent=app.state.can_import?'Load in Ableton':'Send tempo';
      id('manualSong').hidden=app.state.can_import||!s.ready;
      if(!s.busy&&s.phase==='error')waiting=false;
      id('songVersions').hidden=!(s.candidates||[]).length;
      var choices=id('songChoices');
      if(choices.dataset.rev!==JSON.stringify(s.candidates||[])){
        choices.innerHTML='';choices.dataset.rev=JSON.stringify(s.candidates||[]);
        (s.candidates||[]).forEach(function(c){
          button(choices,c.title+' / '+c.artist,function(){waiting=true;post({action:'studio_pick_candidate',video_id:c.video_id});});
        });
      }
      show(s.chart);
      if(s.chart&&waiting){
        waiting=false;
        if(app.state.connected&&!app.state.is_playing)post({action:'studio_import'});
      }
      clearTimeout(poll);poll=setTimeout(refresh,s.busy?300:1300);
    }).catch(function(){poll=setTimeout(refresh,1800);});
  }
  function mount(ws,readonly){
    band=readonly;signature='';revision='';chart=null;
    ws.innerHTML='<div class="song">'+(band?'':'<form id="songForm"><input aria-label="Song title or YouTube link" id="songInput" placeholder="Type a song name or paste a YouTube link" required><button class="primary" id="songPlay">Play</button></form>'+
      '<div class="quick"><span role="status" id="songStatus"></span><button id="cancelSong" hidden>Cancel</button><button id="enableSong" hidden>Enable Cover Studio</button></div>'+
      '<details id="songVersions" hidden><summary>Wrong version?</summary><div id="songChoices"></div></details>'+
      '<details><summary>Sound and offline setlist</summary><div class="quick"><label><input type="checkbox" id="lockGrid" checked> Grid lock</label><label><input type="checkbox" id="refineSong" checked> Refine with stems (136 MB)</label></div>'+
      '<div id="deviceTools" class="quick" hidden><span id="provider"></span><button id="gpuCheck">Re-check GPU</button><button id="repairStudio">Repair Studio</button></div><div id="parts">Mute '+['vocals','guitar','keys','bass','drums'].map(function(n){return "<label><input type=checkbox value="+n+"> "+n+"</label>";}).join('')+'</div><button id="warmSet">Cache setlist</button><p>Play again to apply changes. Search suggestions go to YouTube. Use recordings you have permission to download.</p></details>')+
      '<div id="songChart" hidden><div class="quick"><span id="songTitle"></span>'+(band?'<select id="personal" aria-label="Personal transpose"></select>':'<button id="refineNow" hidden>Refine to Pro chords</button><button id="revealSong" hidden>Reveal WAV</button><span id="manualSong" hidden>Drag the WAV to bar 1 in Arrangement.</span><button id="sendSong" class="primary">Load in Ableton</button>')+'</div>'+
      '<div id="pulse"></div><div id="hero"><div><span id="where"></span><strong id="current"></strong></div><div>Up next<strong id="upcoming"></strong><span id="notice"></span></div></div>'+
      '<div class="quick"><select id="voicing" aria-label="Chord display"><option>Pro</option><option>Clean</option><option>Nashville</option></select><span id="concert"></span>'+
      (band?'':'<button id="editChord">Edit</button><button id="cho">ChordPro</button><a href="/api/cover.wav" download>WAV</a>')+'</div><div id="barMap"></div></div></div>';
    id('voicing').value=display;
    id('voicing').onchange=function(){display=this.value;signature='';draw();};
    if(band){
      personal=Number(localStorage.getItem('capo'))||0;
      for(var i=-11;i<=11;i++)id('personal').add(new Option('Shift '+(i>0?'+':'')+i,i));
      id('personal').value=personal;
      id('personal').onchange=function(){personal=Number(this.value);localStorage.setItem('capo',personal);signature='';draw();};
      return;
    }
    id('songForm').onsubmit=function(e){e.preventDefault();clearTimeout(timer);prepare(id('songInput').value);};
    id('songInput').oninput=function(){
      clearTimeout(timer);
      var q=this.value.trim();
      if(q.length>=4&&!waiting)timer=setTimeout(function(){post({action:'studio_suggest',query:q});},250);
    };
    id('warmSet').onclick=function(){post({action:'studio_prefetch_setlist',queries:app.state.songs.map(function(s){return s.name;})});};
    id('gpuCheck').onclick=function(){post({action:'studio_recheck_gpu'});};
    id('repairStudio').onclick=function(){post({action:'studio_repair'});};
    id('refineNow').onclick=function(){post({action:'studio_refine'});};
    id('revealSong').onclick=function(){post({action:'studio_reveal'});};
    id('enableSong').onclick=function(){post({action:'studio_enable'});};
    id('cancelSong').onclick=function(){waiting=false;post({action:'studio_cancel'});};
    id('sendSong').onclick=function(){post({action:'studio_import'});};
    id('cho').onclick=exportCho;
    refresh();
  }
  setInterval(draw,70);
  return {mount:mount,clock:clock,show:show};
})();
