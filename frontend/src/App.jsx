import { useCallback, useEffect, useState } from "react";
import { api, stream } from "./api.js";
import Auth from "./Auth.jsx";

export default function App() {
  const [token, setToken] = useState(() => sessionStorage.getItem("token"));
  const save = (t) => {
    t ? sessionStorage.setItem("token", t) : sessionStorage.removeItem("token");
    setToken(t);
  };
  return token ? <Genie token={token} logout={() => save(null)} /> : <Auth onToken={save} />;
}

function Genie({ token, logout }) {
  const [messages, setMessages] = useState([]);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [cart, setCart] = useState({ items: [], total: 0 });
  const [orders, setOrders] = useState([]);

  const refreshCart = useCallback(
    () => api("/api/cart", token).then(setCart).catch(logout), [token]);

  useEffect(() => {
    refreshCart();
    api("/api/chat", token, null, "DELETE"); // the screen starts empty, so the server should too
    const stop = new AbortController();
    stream("/api/orders/stream", token, setOrders, null, stop.signal).catch(() => {});
    return () => stop.abort();
  }, [token]);

  async function send(e) {
    e.preventDefault();
    const text = input.trim();
    if (!text || busy) return;
    setInput("");
    setBusy(true);
    setMessages((m) => [...m, { role: "you", text }, { role: "genie", text: "", trace: [] }]);
    const update = (change) => setMessages((m) => [...m.slice(0, -1), change(m.at(-1))]);
    try {
      await stream("/api/chat", token, (ev) => {
        if (ev.type === "delta" || ev.type === "text") {
          update((r) => ({ ...r, text: r.text + ev.text }));
        } else {
          const line = ev.type === "tool"
            ? `→ ${ev.name}(${JSON.stringify(ev.args)})`
            : `${ev.ok ? "✓" : "✗"} ${ev.name}${ev.ok ? "" : `: ${ev.result.error}`}`;
          update((r) => ({ ...r, trace: [...r.trace, line] }));
          if (ev.type === "result") refreshCart();
        }
      }, { message: text });
    } catch (err) {
      update((r) => ({ ...r, text: err.message }));
    }
    setBusy(false);
  }

  return (
    <div className="layout">
      <main>
        <header><h1>Twiggy Genie</h1><button className="link" onClick={logout}>Log out</button></header>
        <div className="chat">
          {!messages.length && <p>Try: “something spicy under ₹300 in 30 minutes, no peanuts”.</p>}
          {messages.map((m, i) => (
            <div key={i} className={`msg ${m.role}`}>
              {m.trace?.length > 0 && (
                <details><summary>{m.trace.length} tool steps</summary><pre>{m.trace.join("\n")}</pre></details>
              )}
              {m.text.replaceAll("**", "") || "…"}
            </div>
          ))}
        </div>
        <form onSubmit={send}>
          <input value={input} onChange={(e) => setInput(e.target.value)} placeholder="What would you like?" />
          <button disabled={busy}>Send</button>
        </form>
      </main>
      <aside>
        <h2>Cart</h2>
        {cart.items.length === 0 ? <p>Empty</p> : (
          <>
            <p><strong>{cart.restaurant}</strong> · ~{cart.eta_minutes} min</p>
            {cart.items.map((i) => <p key={i.dish_id}>{i.quantity} × {i.name} <span>₹{i.line_total}</span></p>)}
            <p><strong>Total <span>₹{cart.total}</span></strong></p>
          </>
        )}
        <h2>Orders</h2>
        {orders.map((o) => (
          <p key={o.order_id}>{o.order_id} · ₹{o.total}<br /><strong>{o.status.replaceAll("_", " ")}</strong></p>
        ))}
      </aside>
    </div>
  );
}
