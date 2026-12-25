"""The staff review page: what is waiting for a person, and a yes or no for each.

The page itself holds nothing. It loads the list, and sends each decision, with the staff token.
"""


def page() -> str:
    return """<!doctype html><html><head><meta charset="utf-8"><title>Waiting for a person</title>
<style>body{font:14px system-ui;margin:2rem;max-width:72rem}td,th{padding:.4rem .6rem;border-bottom:1px solid #ddd;text-align:left}
button{margin-right:.3rem}</style></head><body><h1>Waiting for a person <span id="n"></span></h1>
<p>Each decision is bound to one exact action and used once.
Staff token: <input id="tok" type="password"> <button onclick="load()">Show</button> <span id="msg"></span></p>
<table><thead><tr><th>ID</th><th>Tenant</th><th>Action</th><th>Summary</th><th>Rule</th><th>Status</th><th></th></tr></thead><tbody id="rows"></tbody></table>
<script>
const el = id => document.getElementById(id), auth = () => ({'X-Admin-Token': el('tok').value});
async function load() {
  const r = await fetch('/review/waiting', {headers: auth()});
  el('msg').textContent = r.ok ? '' : 'Wrong token';
  const rows = r.ok ? (await r.json()).waiting : [];
  el('n').textContent = r.ok ? '(' + rows.length + ')' : '';
  el('rows').replaceChildren(...rows.map(x => {
    const tr = document.createElement('tr');
    for (const k of ['id', 'tenant_id', 'tool', 'summary', 'rule', 'status']) tr.insertCell().textContent = x[k];
    const td = tr.insertCell();
    for (const [name, yes] of [['Approve', true], ['Deny', false]]) {
      const b = document.createElement('button');
      b.textContent = name; b.onclick = () => decide(x.id, yes); td.append(b);
    }
    return tr;
  }));
}
async function decide(id, yes) {
  const r = await fetch('/approve', {method: 'POST', headers: {'Content-Type': 'application/json', ...auth()},
    body: JSON.stringify({approval: id, yes: yes, approver: 'reviewer'})});
  await load();
  el('msg').textContent = r.ok ? 'Done' : 'Failed: ' + r.status;
}
</script></body></html>"""
