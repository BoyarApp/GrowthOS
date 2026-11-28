"""Small account/approval surface. Steward and other MCP clients remain the main workspace."""

import html


def portal_html(settings):
    name = html.escape(settings.app_name)
    price = settings.subscription_price_cents / 100
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{name}</title><style>
:root{{font-family:system-ui,sans-serif;color:#17212b;background:#f3f6f7}}body{{max-width:1000px;margin:auto;padding:28px}}header{{display:flex;align-items:center;justify-content:space-between}}a{{color:#086d65}}h1{{font-size:clamp(30px,5vw,52px);letter-spacing:-1.5px;max-width:780px}}h2{{font-size:21px}}p{{line-height:1.6}}.muted{{color:#52636b}}.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:18px}}section{{background:white;padding:24px;border:1px solid #d8e0e2;border-radius:12px;margin:18px 0}}label{{display:block;font-size:14px;margin:12px 0 5px}}input,select,textarea{{box-sizing:border-box;width:100%;padding:10px;border:1px solid #bccacd;border-radius:6px;font:inherit}}button{{padding:11px 15px;border:0;border-radius:6px;background:#086d65;color:white;cursor:pointer;font:inherit;margin:8px 5px 0 0}}button.secondary{{background:#e7eeee;color:#1c3431}}button.danger{{background:#a13232}}pre{{white-space:pre-wrap;word-break:break-word;max-height:440px;overflow:auto;background:#edf3f3;padding:16px;border-radius:8px;font-size:12px}}.hidden{{display:none}}.badge{{font-size:13px;padding:6px 10px;background:#d9eee9;border-radius:20px}}.status{{padding:12px;min-height:22px}}footer{{padding:20px 0;font-size:13px}}code{{word-break:break-all}}
</style><script src="/portal.js" defer></script></head><body>
<header><strong>{name}</strong><span class="badge">API + MCP marketing service</span></header>
<h1>Your marketing team, connected to your AI assistant.</h1>
<p class="muted">Research, brand-aware content, approved social publishing and measurable campaigns. ${price:.0f} per business per month with managed usage. No advertising purchase required.</p>
<p><a href="/docs">API documentation</a> · MCP endpoint: <code>/mcp</code></p>
<section><h2>Free website marketing audit</h2><p>Check a public website for observable issues. Results include evidence; they are not a revenue forecast.</p>
<form id="audit-form"><label for="audit-url">Website URL</label><input id="audit-url" type="url" placeholder="https://your-business.example" required><button>Run audit</button></form></section>
<div class="grid" id="auth-panels"><section><h2>Create a workspace</h2><form id="signup-form">
<label for="signup-name">Business name</label><input id="signup-name" required maxlength="180">
<label for="signup-email">Email</label><input id="signup-email" type="email" required>
<label for="signup-password">Password (12+ characters)</label><input id="signup-password" type="password" minlength="12" required autocomplete="new-password">
<button>Create workspace</button></form></section>
<section><h2>Sign in</h2><form id="login-form"><label for="login-email">Email</label><input id="login-email" type="email" required>
<label for="login-password">Password</label><input id="login-password" type="password" required autocomplete="current-password"><button>Sign in</button></form>
<details><summary>Use an existing API key</summary><form id="token-form"><label for="token">API key</label><input id="token" type="password" required><button>Connect</button></form></details></section></div>
<div id="workspace" class="hidden"><div class="grid"><section><h2>Account and usage</h2><div id="balance"></div>
<button id="checkout">Subscribe</button><button id="billing" class="secondary">Manage billing</button><button id="logout" class="secondary">Sign out</button>
<p>Your session key stays in this browser tab. Use a scoped key for integrations.</p></section>
<section><h2>Connect social accounts</h2><label for="platform">Platform</label><select id="platform"><option>linkedin</option><option>facebook</option><option>instagram</option><option>youtube</option><option>threads</option><option>pinterest</option><option>tiktok</option><option>bluesky</option><option>x</option></select>
<button id="connect">Authorize account</button><button id="sync" class="secondary">Refresh accounts</button><p>Authorization does not start posting. Campaigns and exact posts require approval.</p></section></div>
<section><h2>Business profile and first preview</h2><form id="brand-form"><label for="brand-name">Business name</label><input id="brand-name" required>
<label for="brand-url">Website</label><input id="brand-url" type="url" required><button>Create preview</button></form></section>
<section><h2>Review and control</h2><p>Your assistant can prepare content and campaigns through MCP. Review each requested publication before approving it.</p>
<button id="jobs" class="secondary">Jobs</button><button id="posts" class="secondary">Publication queue</button><button id="campaigns" class="secondary">Campaigns</button>
<button id="pause" class="danger">Pause all marketing</button><button id="resume" class="secondary">Resume workspace</button>
<label for="post-id">Publication ID</label><input id="post-id"><button id="review" class="secondary">Review exact post</button><div id="review-panel" class="hidden"><pre id="review-content"></pre><button id="approve">Approve and schedule this version</button></div>
</section></div>
<div id="status" class="status" role="status" aria-live="polite"></div><pre id="result" aria-label="Result" class="hidden"></pre>
<footer>Third-party account eligibility and provider access apply. Usage is metered; spending limits stop further generation. Published results and commercial revenue are measured from real evidence.</footer>
</body></html>"""


PORTAL_JS = r"""'use strict';
const byId=id=>document.getElementById(id);
let token=sessionStorage.getItem('growthos-session')||'';
let reviewed=null;
function status(text){byId('status').textContent=text;}
function show(value){byId('result').textContent=JSON.stringify(value,null,2);byId('result').classList.remove('hidden');}
async function request(path,body,method='POST'){
  const headers={'Content-Type':'application/json'};if(token)headers.Authorization='Bearer '+token;
  const r=await fetch(path,{method,headers,body:method==='GET'?undefined:JSON.stringify(body||{})});
  const data=await r.json();if(!r.ok)throw new Error(data.error?.message||data.detail||data.error?.code||'Request failed');return data;
}
const call=(name,args={})=>request('/v1/tools/'+name,args);
const key=()=>crypto.randomUUID();
function bind(id,fn){byId(id).addEventListener('click',()=>run(fn));}
async function run(fn){try{status('Working…');await fn();status('Completed.');}catch(e){status(String(e.message));}}
async function refresh(){
  byId('auth-panels').classList.toggle('hidden',!!token);byId('workspace').classList.toggle('hidden',!token);
  if(token){const b=await call('get_balance');byId('balance').textContent=`${b.plan} · ${b.credits} credits · ${b.publications_used}/${b.publications_limit} publications`;}
}
function acceptSession(data){token=data.access_token||data.api_key||data.token||'';if(!token)throw new Error('No session token returned');sessionStorage.setItem('growthos-session',token);byId('signup-password').value='';byId('login-password').value='';return refresh();}
byId('signup-form').onsubmit=e=>{e.preventDefault();run(async()=>acceptSession(await request('/v1/auth/signup',{email:byId('signup-email').value,password:byId('signup-password').value,business_name:byId('signup-name').value})));};
byId('login-form').onsubmit=e=>{e.preventDefault();run(async()=>acceptSession(await request('/v1/auth/login',{email:byId('login-email').value,password:byId('login-password').value})));};
byId('token-form').onsubmit=e=>{e.preventDefault();run(async()=>{token=byId('token').value;sessionStorage.setItem('growthos-session',token);byId('token').value='';await refresh();});};
byId('audit-form').onsubmit=e=>{e.preventDefault();run(async()=>show(await request('/public/audit',{url:byId('audit-url').value})));};
byId('brand-form').onsubmit=e=>{e.preventDefault();run(async()=>{const b=await call('create_brand',{name:byId('brand-name').value,website:byId('brand-url').value});show(await call('create_preview',{brand_id:b.id,idempotency_key:key()}));await refresh();});};
bind('logout',async()=>{try{await request('/v1/auth/logout',{});}finally{token='';reviewed=null;sessionStorage.removeItem('growthos-session');byId('result').textContent='';byId('result').classList.add('hidden');byId('review-content').textContent='';byId('review-panel').classList.add('hidden');byId('balance').textContent='';await refresh();}});
bind('checkout',async()=>{const r=await call('create_checkout',{kind:'subscription',idempotency_key:key()});if(r.url)location.assign(r.url);else show(r);});
bind('billing',async()=>{const r=await call('billing_portal');if(r.url)location.assign(r.url);else show(r);});
bind('connect',async()=>{const r=await call('connect_account',{platforms:[byId('platform').value],idempotency_key:key()});if(r.url)location.assign(r.url);else show(r);});
bind('sync',async()=>show(await call('sync_accounts')));
bind('jobs',async()=>show(await call('list_jobs')));
bind('posts',async()=>show(await call('list_posts')));
bind('campaigns',async()=>show(await call('list_campaigns')));
bind('pause',async()=>{show(await call('pause_workspace',{paused:true}));await refresh();});
bind('resume',async()=>{show(await call('pause_workspace',{paused:false}));await refresh();});
bind('review',async()=>{const post=await call('get_post',{id:byId('post-id').value});const asset=await call('get_asset',{id:post.asset_id});reviewed=post;byId('review-content').textContent=JSON.stringify({publication:post,content:asset.content},null,2);byId('review-panel').classList.remove('hidden');});
bind('approve',async()=>{if(!reviewed)throw new Error('Review a post first');await call('approve_post',{id:reviewed.id,digest:reviewed.approval_digest});show(await call('publish_post',{id:reviewed.id,idempotency_key:key()}));reviewed=null;byId('review-panel').classList.add('hidden');await refresh();});
run(refresh);
"""
