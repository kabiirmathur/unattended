"""The staff page: requests waiting for a yes or no, and customers someone has to get back to.

The page itself holds nothing. It loads both lists, and sends each decision, with the staff token.
"""


def page() -> str:
    return """<!doctype html><html><head><meta charset="utf-8"><title>Waiting for a person</title>
<style>body{font:14px system-ui;margin:2rem;max-width:72rem}td,th{padding:.4rem .6rem;border-bottom:1px solid #ddd;text-align:left}
button{margin-right:.3rem}</style></head><body><h1>Waiting for a person <span id="n"></span></h1>
<p>Each decision is bound to one exact action and used once.
Staff token: <input id="tok" type="password"> <button onclick="load()">Show</button> <span id="msg"></span></p>
<table><thead><tr><th>ID</th><th>Tenant</th><th>Action</th><th>Summary</th><th>Rule</th><th>Status</th><th></th></tr></thead><tbody id="rows"></tbody></table>
<h1>Get back to the customer <span id="fn"></span></h1>
<table><thead><tr><th>Since</th><th>Tenant</th><th>Customer</th><th>Why</th><th>What was being tried</th><th>Conversation or payment</th><th></th></tr></thead><tbody id="calls"></tbody></table>
<script>
const el = id => document.getElementById(id), auth = () => ({'X-Admin-Token': el('tok').value});
function fill(body, rows, cells, buttons) {
  el(body).replaceChildren(...rows.map(x => {
    const tr = document.createElement('tr');
    for (const text of cells(x)) tr.insertCell().textContent = text;
    const td = tr.insertCell();
    for (const [name, act] of buttons(x)) {
      const b = document.createElement('button');
      b.textContent = name; b.onclick = act; td.append(b);
    }
    return tr;
  }));
}
async function load() {
  const r = await fetch('/review/waiting', {headers: auth()});
  el('msg').textContent = r.ok ? '' : 'Wrong token';
  const {waiting, followups} = r.ok ? await r.json() : {waiting: [], followups: []};
  el('n').textContent = r.ok ? '(' + waiting.length + ')' : '';
  el('fn').textContent = r.ok ? '(' + followups.length + ')' : '';
  fill('rows', waiting, x => [x.id, x.tenant_id, x.tool, x.summary, x.rule, x.status],
    x => [['Approve', () => decide(x.id, true)], ['Deny', () => decide(x.id, false)]]);
  fill('calls', followups, x => [new Date(x.created_at).toLocaleString(), x.tenant_id, (x.customer || '') + ' (' + x.customer_id + ')',
    x.why, Object.keys(x.wanted).length ? JSON.stringify(x.wanted) : '', x.thread_id || x.about],
    x => [['Done', () => send('/followups/' + x.id + '/done', {by: 'reviewer'})]]);
}
async function send(url, body) {
  const r = await fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json', ...auth()}, body: JSON.stringify(body)});
  await load();
  el('msg').textContent = r.ok ? 'Done' : 'Failed: ' + r.status;
}
const decide = (id, yes) => send('/approve', {approval: id, yes: yes, approver: 'reviewer'});
</script></body></html>"""
