"""The two public pages of personal connections. They contain no data: everything goes through /v1/connections with the
person's gateway key or login, which the page keeps in memory only.

/connect         sign in or enter the gateway key, then paste a token or sign in for each server
/oauth/callback  the provider returns here in a second tab. It hands the code to the /connect tab that started the
                 sign-in and does nothing by itself, so opening a stranger's sign-in link connects nothing.
"""

from __future__ import annotations

import json
import secrets
from urllib.parse import urlparse

from starlette.responses import HTMLResponse

_STYLE = """
:root{color-scheme:light dark}
body{font:16px/1.5 system-ui,sans-serif;max-width:42rem;margin:3rem auto;padding:0 1rem}
h1{font-size:1.5rem} h2{font-size:1.1rem;margin:0}
section{border:1px solid #8886;border-radius:8px;padding:1rem;margin:1rem 0}
label{display:block;margin:.75rem 0 .25rem}
input{font:inherit;width:100%;box-sizing:border-box;padding:.5rem;border:1px solid #888a;border-radius:6px}
button{font:inherit;padding:.45rem .9rem;margin:.75rem .5rem 0 0;border-radius:6px;
  border:1px solid #888a;cursor:pointer}
.ok{color:#1a7f37}.bad{color:#c0362c}[hidden]{display:none}
@media(prefers-color-scheme:dark){.ok{color:#5bd17a}.bad{color:#ff8f85}}
"""

_CONNECT_BODY = """
<h1>Connect your accounts</h1>
<p>The gateway will act with <b>your</b> permissions on each server. Only you can use what you connect here.</p>
<p id="sso" hidden><button id="signin" type="button">Sign in to the gateway</button></p>
<form id="login"><label for="key">Your gateway key</label>
<input id="key" type="password" autocomplete="off" spellcheck="false" required>
<button>Continue</button></form>
<p id="msg" role="status" aria-live="polite"></p><div id="list"></div>
"""

_CONNECT_JS = r"""
const $=i=>document.getElementById(i);
const msg=(t,bad)=>{$('msg').textContent=t;$('msg').className=bad?'bad':'ok'};
let key='', waiting=null, viaLogin=false;
async function api(method,path,body){
  const r=await fetch('/v1/connections'+path,{method,headers:{authorization:'Bearer '+key,
    'content-type':'application/json'},body:body?JSON.stringify(body):undefined});
  const d=await r.json().catch(()=>({}));
  if(!r.ok) throw new Error(r.status===401||r.status===403&&!d.error
    ?(viaLogin?'Your sign-in has ended. Reload the page and sign in again.'
    :'The gateway key was not accepted.')
    :(d.error&&d.error.message)||'Something went wrong ('+r.status+').');
  return d;
}
function el(tag,text,cls){
  const e=document.createElement(tag);if(text)e.textContent=text;if(cls)e.className=cls;return e}
function button(text,fn){const b=el('button',text);b.type='button';
  b.onclick=async()=>{b.disabled=true;try{await fn()}catch(e){msg(e.message,true)}finally{b.disabled=false}};return b}
async function load(){
  const d=await api('GET',''), list=$('list'); list.replaceChildren();
  if(!d.connections.length) list.append(el('p','No server needs your own account.'));
  for(const c of d.connections){
    const s=el('section'); s.append(el('h2',c.server));
    s.append(el('p',c.connected?'Connected':'Not connected',c.connected?'ok':''));
    if(c.help) s.append(el('p',c.help));
    if(c.help_url){const a=el('a','Where to get it');a.href=c.help_url;a.target='_blank';
      a.rel='noopener noreferrer';s.append(a)}
    if(c.can_paste){
      const l=el('label','Your '+c.server+' token'), i=el('input'); i.type='password'; i.autocomplete='off';
      i.id='t-'+c.server; l.htmlFor=i.id;
      s.append(l,i,button('Save token',async()=>{msg('Checking the token…');
        const v=i.value;i.value='';await api('POST','/'+c.server+'/token',{token:v});
        await load();msg(c.server+' is connected.')}));
    }
    if(c.can_sign_in) s.append(button('Sign in',()=>signIn(c.server)));
    if(c.connected) s.append(button('Disconnect',async()=>{await api('DELETE','/'+c.server);await load();
      msg(c.server+' is disconnected. You can also remove the access in your '+c.server+' account settings.')}));
    list.append(s);
  }
}
async function signIn(server){
  const w=window.open('about:blank','_blank'); // opened before the request, or the browser blocks it
  if(!w) throw new Error('Allow pop-ups for this page, then try again.');
  try{const d=await api('POST','/'+server+'/start');waiting={server,state:d.state};w.opener=null;
    w.location.replace(d.url)}
  catch(e){w.close();throw e}
  msg('Finish signing in to '+server+' in the new tab. Keep this page open.');
}
const ch=new BroadcastChannel('mgw-oauth');
ch.onmessage=async e=>{
  const m=e.data; if(!waiting||!m||m.type!=='result'||m.state!==waiting.state) return;
  const {server,state}=waiting; waiting=null; ch.postMessage({type:'received',state});
  if(!m.code){msg('The sign-in to '+server+' was cancelled.',true);return}
  try{await api('POST','/'+server+'/finish',{state,code:m.code});await load();msg(server+' is connected.')}
  catch(err){msg(err.message,true)}
};
function enter(){$('key').value='';$('login').hidden=true;$('sso').hidden=true;msg('')}
// Sign in to the gateway itself: authorization code + PKCE. Only the one-time verifier and state are stored.
const b64=b=>btoa(String.fromCharCode(...new Uint8Array(b))).replace(/\+/g,'-').replace(/\//g,'_').replace(/=/g,'');
const rnd=()=>b64(crypto.getRandomValues(new Uint8Array(32)));
async function gatewaySignIn(){
  const v=rnd(), state=rnd(); sessionStorage.setItem('mgw-login',JSON.stringify({v,state}));
  const c=b64(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(v)));
  location.assign(LOGIN.url+'/oauth2/authorize?'+new URLSearchParams({response_type:'code',client_id:LOGIN.client,
    redirect_uri:LOGIN.redirect,scope:'openid',state,code_challenge:c,code_challenge_method:'S256'}));
}
async function finishGatewaySignIn(){
  const q=new URLSearchParams(location.search); if(!q.has('code')&&!q.has('error')) return;
  history.replaceState(null,'','/connect');
  const saved=JSON.parse(sessionStorage.getItem('mgw-login')||'null'); sessionStorage.removeItem('mgw-login');
  if(q.has('error')) throw new Error('The sign-in was cancelled.');
  if(!saved||saved.state!==q.get('state')) throw new Error('This sign-in was not started here. Sign in again.');
  msg('Signing you in…');
  const r=await fetch(LOGIN.url+'/oauth2/token',{method:'POST',body:new URLSearchParams({
    grant_type:'authorization_code',client_id:LOGIN.client,redirect_uri:LOGIN.redirect,code:q.get('code'),
    code_verifier:saved.v})});
  if(!r.ok) throw new Error('The sign-in did not work. Sign in again.');
  key=(await r.json()).access_token; viaLogin=true; await load(); enter();
}
if(LOGIN){$('sso').hidden=false;document.querySelector('label[for=key]').textContent='Or use a gateway key';
  $('signin').onclick=gatewaySignIn;
  finishGatewaySignIn().catch(e=>{key='';msg(e.message,true)})}
$('login').onsubmit=async e=>{e.preventDefault();key=$('key').value.trim();
  try{await load();enter()}catch(err){key='';msg(err.message,true)}};
"""

_CALLBACK_BODY = """<h1>Sign-in</h1><p id="msg" role="status" aria-live="polite">Finishing…</p>"""

_CALLBACK_JS = """
const q=new URLSearchParams(location.search), state=q.get('state'), m=document.getElementById('msg');
history.replaceState(null,'','/oauth/callback'); // do not keep the code in the browser history
const ch=new BroadcastChannel('mgw-oauth'); let done=false;
ch.onmessage=e=>{if(e.data&&e.data.type==='received'&&e.data.state===state){done=true;
  m.textContent='You can close this tab and go back to the Connect page.'}};
ch.postMessage({type:'result',state,code:q.get('code')});
setTimeout(()=>{if(!done)m.textContent='No sign-in was waiting for this page, so nothing was connected. '
  +'Open the Connect page and start from there.'},3000);
"""


def _page(title: str, body: str, script: str, connect_to: str = "") -> HTMLResponse:
    nonce = secrets.token_urlsafe(16)
    html = (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>{title}</title>'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<style nonce="{nonce}">{_STYLE}</style></head><body>{body}'
            f'<script nonce="{nonce}">{script}</script></body></html>')
    return HTMLResponse(html, headers={
        "Content-Security-Policy": f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                                   f"connect-src 'self'{connect_to}; base-uri 'none'; form-action 'none'; "
                                   "frame-ancestors 'none'",
        "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY", "Strict-Transport-Security": "max-age=31536000"})


def connect_page(login_url: str = "", client_id: str = "", public_url: str = "") -> HTMLResponse:
    """`login_url` and `client_id` (both public values) add the "Sign in" button."""
    login = None
    if login_url and client_id:
        login = {"url": login_url.rstrip("/"), "client": client_id, "redirect": f"{public_url.rstrip('/')}/connect"}
    origin = f" {urlparse(login_url).scheme}://{urlparse(login_url).netloc}" if login else ""
    script = f"const LOGIN={json.dumps(login).replace('<', chr(92) + 'u003c')};{_CONNECT_JS}"
    return _page("Connect your accounts", _CONNECT_BODY, script, origin)


def callback_page() -> HTMLResponse:
    return _page("Sign-in", _CALLBACK_BODY, _CALLBACK_JS)
