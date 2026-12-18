"""
/watch page: one HTML page, several players.

* Player libraries are downloaded ONLY when the viewer picks that player, so
  the default page (native <video>) costs a few KB - good for weak connections.
* To add another player, add an entry to LIBS (if it needs a library) and a
  case in mount() below. Nothing else in the project has to change.
"""
import html
import json

PAGE = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>__TITLE__</title>
<style>
:root{color-scheme:dark;--bg:#0e1116;--card:#171b22;--fg:#e8ecf2;--mut:#8b95a5;--acc:#4f9dff}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.4 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
  padding:env(safe-area-inset-top) env(safe-area-inset-right) env(safe-area-inset-bottom) env(safe-area-inset-left)}
main{max-width:980px;margin:0 auto;padding:12px}
h1{font-size:16px;margin:4px 0 10px;word-break:break-all;font-weight:600}
#stage{background:#000;border-radius:10px;overflow:hidden;aspect-ratio:16/9;position:relative}
#stage video,#stage .art{width:100%;height:100%;display:block;background:#000}
.row{display:flex;flex-wrap:wrap;gap:8px;margin:10px 0;align-items:center}
.lbl{color:var(--mut);font-size:12px;margin:14px 0 2px}
button,a.b,select{background:var(--card);color:var(--fg);border:1px solid #2a3140;border-radius:8px;
  padding:9px 12px;font:inherit;text-decoration:none;cursor:pointer}
button.on{border-color:var(--acc);color:var(--acc)}
a.b:active,button:active{opacity:.7}
.note{color:var(--mut);font-size:13px}
#lite{display:none;margin-top:8px}
#lite .bar{display:flex;gap:8px;align-items:center}
#seek{flex:1;min-width:0}
</style></head><body><main>
<h1>__TITLE__</h1>
<div id="stage"></div>
<div id="lite">
  <div class="bar"><button id="lpp">▶︎</button><input id="seek" type="range" min="0" max="0" step="1" value="0">
  <span id="ltime" class="note">0:00</span><button id="lfs">⛶</button></div>
</div>

<div class="lbl">Player</div>
<div class="row" id="players"></div>

<div class="lbl" id="qlbl" style="display:none">Data saver (re-encodes on the server, uses less data)</div>
<div class="row" id="qrow" style="display:none">
  <select id="q"><option value="">Original quality</option><option value="480">480p</option><option value="360">360p</option><option value="240">240p (lowest data)</option></select>
  <span class="note" id="qnote"></span>
</div>

<div class="lbl">Download / open elsewhere</div>
<div class="row">
  <a class="b" id="dl" href="#">⬇️ Download</a>
  <button id="copy">📋 Copy stream link</button>
  <button id="copyh" style="display:none">🌀 Copy HLS (m3u8) link</button>
</div>
<div class="row" id="apps"></div>
<p class="note" id="hint"></p>
</main>
<script>
const CFG = __CFG__;
const $ = s => document.querySelector(s);
const abs = u => new URL(u, location.href).href;
const STREAM = abs(CFG.stream);
$('#dl').href = abs(CFG.dl);

// ---- library loader (lazy) -------------------------------------------------
const LIBS = {
  plyr:      {css:['https://cdn.jsdelivr.net/npm/plyr@3.7.8/dist/plyr.css'],
              js:['https://cdn.jsdelivr.net/npm/plyr@3.7.8/dist/plyr.polyfilled.js']},
  videojs:   {css:['https://cdn.jsdelivr.net/npm/video.js@8.10.0/dist/video-js.min.css'],
              js:['https://cdn.jsdelivr.net/npm/video.js@8.10.0/dist/video.min.js']},
  artplayer: {js:['https://cdn.jsdelivr.net/npm/artplayer@5.1.1/dist/artplayer.js']},
  hls:       {js:['https://cdn.jsdelivr.net/npm/hls.js@1.5.17/dist/hls.min.js']},
};
const loaded = {};
function load(name){
  if(loaded[name]) return loaded[name];
  const L = LIBS[name] || {};
  const jobs = [];
  (L.css||[]).forEach(h => {const l=document.createElement('link');l.rel='stylesheet';l.href=h;document.head.appendChild(l);});
  (L.js||[]).forEach(src => jobs.push(new Promise((ok,err)=>{const s=document.createElement('script');s.src=src;s.onload=ok;s.onerror=()=>err(new Error('Could not load '+name));document.head.appendChild(s);})));
  return loaded[name] = Promise.all(jobs);
}

// ---- players ---------------------------------------------------------------
// Each mount returns {getTime, setTime, destroy}. ADD NEW PLAYERS HERE.
const PLAYERS = [
  ...(CFG.hls ? [{id:'hls', label:'⚡ Turbo (HLS)', lib:'hls'}] : []),
  {id:'native',    label:'Browser (lightest)'},
  {id:'plyr',      label:'Plyr',      lib:'plyr'},
  {id:'videojs',   label:'Video.js',  lib:'videojs'},
  {id:'artplayer', label:'ArtPlayer', lib:'artplayer'},
];
const stage = $('#stage');
let cur = null, curId = null, liteQ = '', t0 = 0;
const typeAttr = /mp4|webm|ogg|mpeg|quicktime/i.test(CFG.mime||'') ? CFG.mime : '';

function videoEl(cls){
  const v = document.createElement('video');
  v.controls = true; v.playsInline = true; v.preload = 'auto'; v.crossOrigin = 'anonymous';
  if(cls) v.className = cls;
  return v;
}
function plain(v){
  return {getTime:()=>v.currentTime, setTime:t=>{const f=()=>{v.currentTime=t};v.readyState?f():v.addEventListener('loadedmetadata',f,{once:true})},
          destroy:()=>{v.pause();v.removeAttribute('src');v.load();}};
}
async function mount(id){
  stage.innerHTML = '';
  if(id==='native'){
    const v = videoEl(); v.src = STREAM; stage.appendChild(v);
    v.addEventListener('error', fail);
    return plain(v);
  }
  const p = PLAYERS.find(x=>x.id===id);
  if(p.lib) await load(p.lib);
  if(id==='hls'){
    const v = videoEl(); stage.appendChild(v);
    const url = abs(CFG.hls);
    if(window.Hls && Hls.isSupported()){
      // Buffer far ahead in big segments: that is what makes HLS fill so fast. 60 s ahead, up to ~120 MB.
      const h = new Hls({maxBufferLength:60, maxMaxBufferLength:120, maxBufferSize:120*1000*1000,
        backBufferLength:20, startFragPrefetch:true, fragLoadingMaxRetry:6, fragLoadingRetryDelay:800,
        manifestLoadingMaxRetry:4, enableWorker:true});
      h.on(Hls.Events.ERROR,(e,d)=>{ if(d.fatal){ $('#hint').textContent='Turbo mode failed ('+d.details+') - switching to the browser player.'; use('native'); }});
      h.loadSource(url); h.attachMedia(v);
      return {getTime:()=>v.currentTime, setTime:t=>{const f=()=>{v.currentTime=t};v.readyState?f():v.addEventListener('loadedmetadata',f,{once:true})}, destroy:()=>h.destroy()};
    }
    if(v.canPlayType('application/vnd.apple.mpegurl')){ v.src = url; v.addEventListener('error', ()=>use('native')); return plain(v); }
    throw new Error('HLS is not supported here');
  }
  if(id==='plyr'){
    const v = videoEl(); v.src = STREAM; stage.appendChild(v);
    const pl = new Plyr(v,{ratio:'16:9',keyboard:{global:true}});
    v.addEventListener('error', fail);
    return {getTime:()=>pl.currentTime, setTime:t=>{const f=()=>{pl.currentTime=t};v.readyState?f():v.addEventListener('loadedmetadata',f,{once:true})}, destroy:()=>pl.destroy()};
  }
  if(id==='videojs'){
    const v = videoEl('video-js vjs-big-play-centered'); v.controls = false; stage.appendChild(v);
    const vj = videojs(v,{controls:true,fill:true,preload:'auto',playbackRates:[.5,1,1.25,1.5,2],
      sources:[Object.assign({src:STREAM}, typeAttr?{type:typeAttr}:{})]});
    vj.on('error', fail);
    return {getTime:()=>vj.currentTime(), setTime:t=>vj.one('loadedmetadata',()=>vj.currentTime(t)), destroy:()=>vj.dispose()};
  }
  if(id==='artplayer'){
    const d = document.createElement('div'); d.className='art'; stage.appendChild(d);
    const a = new Artplayer({container:d,url:STREAM,type:typeAttr?typeAttr.split('/')[1]:undefined,playbackRate:true,setting:true,
      pip:true,fullscreen:true,fullscreenWeb:true,miniProgressBar:true,autoSize:false,playsInline:true,
      customType:{}});
    a.on('error', fail);
    return {getTime:()=>a.currentTime, setTime:t=>a.once('ready',()=>{a.currentTime=t}), destroy:()=>a.destroy()};
  }
}
function fail(){
  $('#hint').textContent = 'This browser could not play the file (MKV/AVI/HEVC and some audio codecs are not supported by browsers). Use one of the "Open in app" buttons, or download it.';
}
async function use(id){
  const t = cur ? cur.getTime() : 0;
  if(cur){ try{cur.destroy()}catch(e){} cur = null; }
  document.querySelectorAll('#players button').forEach(b=>b.classList.toggle('on', b.dataset.id===id));
  curId = id;
  try{ cur = await mount(id); if(t>1) cur.setTime(t); }
  catch(e){ $('#hint').textContent = String(e.message||e) + ' - falling back to the browser player.'; if(id!=='native') use('native'); }
}
PLAYERS.forEach(p=>{
  const b = document.createElement('button'); b.textContent = p.label; b.dataset.id = p.id;
  b.onclick = () => { if(liteQ){ $('#q').value=''; setLite(''); } use(p.id); };
  $('#players').appendChild(b);
});

// ---- data saver (server-side transcode, native player only) -----------------
let duration = 0, lv = null;
if(CFG.liteOn){ $('#qlbl').style.display = $('#qrow').style.display = ''; }
const fmt = s => {s=Math.max(0,Math.floor(s));const h=Math.floor(s/3600),m=Math.floor(s%3600/60),x=s%60;return (h?h+':'+String(m).padStart(2,'0'):m)+':'+String(x).padStart(2,'0');};
async function setLite(q){
  liteQ = q;
  const box = $('#lite');
  if(!q){ box.style.display='none'; if(lv){lv=null;} use(curId||'native'); return; }
  $('#qnote').textContent = 'Starting...';
  if(cur){ try{cur.destroy()}catch(e){} cur=null; }
  if(!duration){ try{ duration = (await (await fetch(CFG.info)).json()).duration||0; }catch(e){} }
  stage.innerHTML=''; lv = videoEl(); lv.controls = false; stage.appendChild(lv);
  box.style.display = ''; $('#seek').max = Math.floor(duration)||0; t0 = 0;
  lv.addEventListener('timeupdate',()=>{const t=t0+lv.currentTime;$('#seek').value=t;$('#ltime').textContent=fmt(t)+(duration?' / '+fmt(duration):'');});
  lv.addEventListener('playing',()=>$('#qnote').textContent='');
  lv.addEventListener('error',()=>$('#qnote').textContent='Data saver is busy or unavailable - pick Original.');
  const go = t => { t0 = t; lv.src = CFG.lite+'&q='+liteQ+'&t='+Math.floor(t); lv.play().catch(()=>{}); };
  $('#seek').onchange = e => go(+e.target.value);
  $('#lpp').onclick = () => lv.paused ? lv.play() : lv.pause();
  lv.addEventListener('play',()=>$('#lpp').textContent='⏸'); lv.addEventListener('pause',()=>$('#lpp').textContent='▶︎');
  $('#lfs').onclick = () => (stage.requestFullscreen||stage.webkitRequestFullscreen).call(stage);
  go(0);
}
$('#q').onchange = e => setLite(e.target.value);

if(CFG.hls){ const b=$('#copyh'); b.style.display=''; b.onclick=async()=>{ try{ await navigator.clipboard.writeText(abs(CFG.hls)); b.textContent='✅ Copied'; }catch(e){ prompt('Copy:',abs(CFG.hls)); } }; }
// ---- copy + external apps -----------------------------------------------------
$('#copy').onclick = async () => { try{ await navigator.clipboard.writeText(STREAM); $('#copy').textContent='✅ Copied'; }catch(e){ prompt('Copy:',STREAM); } };
const ua = navigator.userAgent, android=/Android/i.test(ua), ios=/iPhone|iPad|iPod/i.test(ua);
const U = new URL(STREAM), enc = encodeURIComponent(STREAM);
const intent = pkg => `intent://${U.host}${U.pathname}${U.search}#Intent;scheme=${U.protocol.replace(':','')};type=video/*;package=${pkg};S.title=${encodeURIComponent(CFG.name)};end`;
// ADD NEW EXTERNAL APPS HERE: [label, href, platform]
const APPS = [
  ['VLC',            intent('org.videolan.vlc'),                       'android'],
  ['MX Player',      intent('com.mxtech.videoplayer.ad'),              'android'],
  ['MX Player Pro',  intent('com.mxtech.videoplayer.pro'),             'android'],
  ['Just Player',    intent('com.brouken.player'),                     'android'],
  ['VLC',            'vlc-x-callback://x-callback-url/stream?url='+enc,'ios'],
  ['Infuse',         'infuse://x-callback-url/play?url='+enc,          'ios'],
  ['nPlayer',        'nplayer-'+STREAM,                                'ios'],
  ['VLC',            'vlc://'+STREAM,                                  'desktop'],
  ['PotPlayer',      'potplayer://'+STREAM,                            'desktop'],
];
const here = android ? 'android' : ios ? 'ios' : 'desktop';
APPS.filter(a=>a[2]===here).forEach(a=>{
  const el = document.createElement('a'); el.className='b'; el.href=a[1]; el.textContent='📲 '+a[0]; $('#apps').appendChild(el);
});
if(!APPS.some(a=>a[2]===here)) $('#apps').remove();

use(CFG.hls ? 'hls' : 'native');
</script></body></html>
"""


def render(name, stream, dl, lite, info, mime, lite_on, hls=""):
    cfg = {"name": name, "stream": stream, "dl": dl, "lite": lite,
           "info": info, "mime": mime or "", "liteOn": bool(lite_on), "hls": hls or ""}
    # json.dumps + escaping '<' keeps a hostile filename from closing the <script> tag
    cfg_js = json.dumps(cfg).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return PAGE.replace("__TITLE__", html.escape(name)).replace("__CFG__", cfg_js)
