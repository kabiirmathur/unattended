"""The staff page: requests waiting for a yes or no, and customers someone has to get back to."""

from html import escape
from json import dumps


def page(rows: list, followups: list = ()) -> str:
    items = "".join(
        f"""<tr><td>{escape(r["id"])}</td><td>{escape(r["tenant_id"])}</td><td>{escape(r["tool"])}</td>
        <td>{escape(r["summary"])}</td><td>{escape(r["rule"])}</td><td>{escape(r["status"])}</td>
        <td><button onclick="decide('{escape(r["id"])}', true)">Approve</button>
            <button onclick="decide('{escape(r["id"])}', false)">Deny</button></td></tr>"""
        for r in rows
    )
    calls = "".join(
        f"""<tr><td>{f["created_at"]:%d %b %H:%M}</td><td>{escape(f["tenant_id"])}</td>
        <td>{escape(f["customer"] or "")} ({escape(f["customer_id"])})</td><td>{escape(f["why"])}</td>
        <td>{escape(dumps(f["wanted"])) if f["wanted"] else ""}</td><td>{escape(f["thread_id"] or f["about"])}</td>
        <td><button onclick="followed('{escape(f["id"])}')">Done</button></td></tr>"""
        for f in followups
    )
    return f"""<!doctype html><html><head><meta charset="utf-8"><title>Waiting for a person</title>
<style>body{{font:14px system-ui;margin:2rem;max-width:72rem}}td,th{{padding:.4rem .6rem;border-bottom:1px solid #ddd;text-align:left}}
button{{margin-right:.3rem}}</style></head><body><h1>Waiting for a person ({len(rows)})</h1>
<p>Each decision is bound to one exact action and used once. Staff token: <input id="tok" type="password"></p>
<table><tr><th>ID</th><th>Tenant</th><th>Action</th><th>Summary</th><th>Rule</th><th>Status</th><th></th></tr>{items}</table>
<h1>Get back to the customer ({len(followups)})</h1>
<table><tr><th>Since (UTC)</th><th>Tenant</th><th>Customer</th><th>Why</th><th>What was being tried</th><th>Conversation or payment</th><th></th></tr>{calls}</table>
<script>async function send(url, body){{const r=await fetch(url,{{method:'POST',headers:{{'Content-Type':'application/json',
'X-Admin-Token':document.getElementById('tok').value}},body:JSON.stringify(body)}});
alert(r.status===200?'done':'failed: '+r.status);location.reload()}}
const decide=(id, yes)=>send('/approve',{{approval:id,yes:yes,approver:'reviewer'}});
const followed=(id)=>send('/followups/'+id+'/done',{{by:'reviewer'}});</script></body></html>"""
