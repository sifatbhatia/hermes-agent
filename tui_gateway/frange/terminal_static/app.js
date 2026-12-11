(()=>{
const args=new URLSearchParams(location.hash.slice(1)), token=args.get('token'), threadId=args.get('threadId');
history.replaceState(null,'',location.pathname);
const statusBar=document.getElementById('statusBar'), status=document.getElementById('status'), restartBtn=document.getElementById('restartBtn'), freshBtn=document.getElementById('freshBtn');
function setStatus(msg,opts={}){status.textContent=msg||'';status.className=opts.error?'err':'';const ended=!!opts.ended;restartBtn.style.display=ended?'':'none';freshBtn.style.display=ended?'':'none';statusBar.className=(msg||ended)?'show':''}
if(!token||!threadId){setStatus('Missing connection details. Open this terminal from Interfrange.',{error:true});return}
const headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'};
const touch=matchMedia('(pointer: coarse)').matches;
const savedSize=Number(localStorage.getItem('frange_term_font')||'0');
let fontSize=(savedSize>=9&&savedSize<=22)?savedSize:(touch?12:14);
const terminal=new Terminal({
  cursorBlink:true,
  fontFamily:'"JetBrains Mono","Cascadia Code","SF Mono",ui-monospace,Consolas,monospace',
  fontSize,
  lineHeight:1.2,
  scrollback:6000,
  theme:{
    background:'#121110',foreground:'#d6d3c8',cursor:'#8db8e8',cursorAccent:'#121110',
    selectionBackground:'rgba(141,184,232,0.28)',
    black:'#1b1a18',red:'#e07b6a',green:'#7ecf9b',yellow:'#f0b86c',blue:'#8db8e8',magenta:'#c49be6',cyan:'#7cc7c7',white:'#d6d3c8',
    brightBlack:'#6e6c65',brightRed:'#ef9585',brightGreen:'#9ce0b4',brightYellow:'#f7cc8c',brightBlue:'#accdf2',brightMagenta:'#d6b6f0',brightCyan:'#9bdcdc',brightWhite:'#efebdf'
  }
});
const fit=new FitAddon.FitAddon();terminal.loadAddon(fit);terminal.open(document.getElementById('terminal'));
let after=0, stopped=false, chain=Promise.resolve(), size='', streamAbort=null;
async function api(route,body){const r=await fetch('/api/terminal/'+route,{method:body?'POST':'GET',headers,body:body?JSON.stringify(body):undefined,cache:'no-store'});const data=await r.json();if(!r.ok)throw Error(data.error||'Connection failed');return data}
let pending='',flushTimer=null;
function flushInput(){flushTimer=null;const data=pending;pending='';if(!data)return;chain=chain.then(()=>api('input',{threadId,data})).catch(e=>{setStatus(e.message,{error:true})})}
function send(data){pending+=data;if(!flushTimer)flushTimer=setTimeout(flushInput,10)}
function sendText(text){if(!text)return;if(text.includes('\n'))send('\x1b[200~'+text+'\x1b[201~\r');else send(text+'\r')}
terminal.onData(send);
const key={enter:'\r',shifttab:'\x1b[Z',esc:'\x1b',tab:'\t',up:'\x1b[A',down:'\x1b[B',right:'\x1b[C',left:'\x1b[D',pgup:'\x1b[5~',pgdn:'\x1b[6~',ctrlc:'\x03',ctrlo:'\x0f',ctrll:'\x0c'};
const line=document.getElementById('lineInput');
if(touch&&terminal.textarea){terminal.textarea.readOnly=true;terminal.textarea.setAttribute('inputmode','none')}
const focusTyping=()=>{if(touch)line.focus();else terminal.focus()};
function autoGrow(){line.style.height='auto';line.style.height=Math.min(120,Math.max(38,line.scrollHeight))+'px'}
line.addEventListener('input',autoGrow);
line.addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();document.getElementById('line').requestSubmit()}});
document.getElementById('line').addEventListener('submit',e=>{e.preventDefault();const v=line.value;line.value='';autoGrow();sendText(v);if(v==='')send('\r');line.focus()});
async function doPaste(){try{const text=await navigator.clipboard.readText();if(!text)return;if(touch){line.value+=text;autoGrow();line.focus()}else{send('\x1b[200~'+text+'\x1b[201~');terminal.focus()}}catch{setStatus('Clipboard access blocked — paste into the text box instead.')}}
function adjustFont(delta){fontSize=Math.max(9,Math.min(22,fontSize+delta));terminal.options.fontSize=fontSize;try{localStorage.setItem('frange_term_font',String(fontSize))}catch{};size='';resize()}
document.getElementById('keys').addEventListener('click',e=>{const btn=e.target.closest('button');if(!btn)return;const k=btn.dataset.key;if(k==='keyboard')focusTyping();else if(k==='paste')doPaste();else if(k==='fontup')adjustFont(1);else if(k==='fontdown')adjustFont(-1);else if(key[k]){send(key[k]);if(!touch)terminal.focus()}});
document.getElementById('stopTerminal').addEventListener('click',async()=>{
  stopped=true;
  if(streamAbort)streamAbort.abort();
  try{await api('stop',{threadId});setStatus('Freebuff stopped.',{ended:true})}
  catch(e){stopped=false;setStatus(e.message,{error:true});run(true)}
});
async function resize(){try{fit.fit();const next=terminal.cols+','+terminal.rows;if(next!==size&&terminal.cols>=20&&terminal.rows>=5){size=next;await api('resize',{threadId,cols:terminal.cols,rows:terminal.rows})}}catch{}}
let resizeTimer=null;new ResizeObserver(()=>{clearTimeout(resizeTimer);resizeTimer=setTimeout(resize,140)}).observe(document.getElementById('terminal'));
async function streamUntilClose(){
  streamAbort=new AbortController();
  const r=await fetch('/api/terminal/stream?threadId='+encodeURIComponent(threadId)+'&after='+after,{headers:{'Authorization':'Bearer '+token},cache:'no-store',signal:streamAbort.signal});
  if(!r.ok||!r.body)throw Error('stream unavailable');
  const reader=r.body.getReader(), dec=new TextDecoder();
  let buf='', ev='chunk';
  while(!stopped){
    const {value,done}=await reader.read();
    if(done)return 'closed';
    buf+=dec.decode(value,{stream:true});
    let idx;
    while((idx=buf.indexOf('\n'))>=0){
      const raw=buf.slice(0,idx).replace(/\r$/,'');
      buf=buf.slice(idx+1);
      if(raw.startsWith('event:'))ev=raw.slice(6).trim();
      else if(raw.startsWith('data:')){
        try{
          const payload=JSON.parse(raw.slice(5).trim());
          if(ev==='chunk'&&payload.data){terminal.write(payload.data);after=payload.seq;setStatus('')}
          else if(ev==='exit')return 'exit';
        }catch{}
      } else if(raw===''){ev='chunk'}
    }
  }
  return 'stopped';
}
let pid=null;
async function restartSession(resume){
  if(streamAbort)try{streamAbort.abort()}catch{}
  stopped=false;after=0;size='';terminal.reset();setStatus(resume?'Resuming Freebuff…':'Starting fresh Freebuff…');
  try{const started=await api('restart',{threadId,resume});pid=started.pid;await resize();run(true)}
  catch(e){setStatus(e.message,{error:true,ended:true})}
}
restartBtn.addEventListener('click',()=>restartSession(true));
freshBtn.addEventListener('click',()=>restartSession(false));
async function run(alreadyStarted=false){
  let failures=0;
  while(!stopped){
    try{
      if(!alreadyStarted){
        const started=await api('start',{threadId});
        if(pid!==null&&started.pid!==pid){after=0;terminal.reset()}
        pid=started.pid;
        await resize();
      }
      alreadyStarted=false;failures=0;setStatus('');
      const outcome=await streamUntilClose();
      if(outcome==='exit'){setStatus('Freebuff exited.',{ended:true});return}
      if(stopped)return;
    }catch(e){
      if(stopped)return;
      failures++;
      if(/unknown terminal thread|not installed/i.test(e.message)){setStatus(e.message,{error:true});return}
      // Fallback poll once if SSE failed before retrying stream
      try{
        const res=await api('output?threadId='+encodeURIComponent(threadId)+'&after='+after);
        for(const c of res.chunks){terminal.write(c.data);after=c.seq}
        if(!res.running){setStatus('Freebuff exited.',{ended:true});return}
        setStatus('');
      }catch{}
      setStatus('Reconnecting…');
      await new Promise(r=>setTimeout(r,Math.min(8000,800*2**Math.min(failures-1,3))));
    }
  }
}
window.addEventListener('pagehide',()=>{stopped=true;if(streamAbort)try{streamAbort.abort()}catch{}});
run();
})()
