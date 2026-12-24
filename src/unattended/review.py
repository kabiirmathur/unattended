"""The staff review page: what is waiting for a person, and a yes or no for each."""

from html import escape


def page(rows: list) -> str:
    items = "".join(
        f"""<tr><td>{escape(r["id"])}</td><td>{escape(r["tenant_id"])}</td><td>{escape(r["tool"])}</td>
        <td>{escape(r["summary"])}</td><td>{escape(r["rule"])}</td><td>{escape(r["status"])}</td>
        <td><button onclick="decide('{escape(r["id"])}', true)">Approve</button>
            <button onclick="decide('{escape(r["id"])}', false)">Deny</button></td></tr>"""
        for r in rows
    )
    return f"""<!doctype html><html><head><meta charset="utf-8"><title>Waiting for a person</title>
<style>body{{font:14px system-ui;margin:2rem;max-width:72rem}}td,th{{padding:.4rem .6rem;border-bottom:1px solid #ddd;text-align:left}}
button{{margin-right:.3rem}}</style></head><body><h1>Waiting for a person ({len(rows)})</h1>
<p>Each decision is bound to one exact action and used once. Staff token: <input id="tok" type="password"></p>
<table><tr><th>ID</th><th>Tenant</th><th>Action</th><th>Summary</th><th>Rule</th><th>Status</th><th></th></tr>{items}</table>
<script>async function decide(id, yes){{const r=await fetch('/approve',{{method:'POST',headers:{{'Content-Type':'application/json',
'X-Admin-Token':document.getElementById('tok').value}},body:JSON.stringify({{approval:id,yes:yes,approver:'reviewer'}})}});
alert(r.status===200?'done':'failed: '+r.status);location.reload()}}</script></body></html>"""
