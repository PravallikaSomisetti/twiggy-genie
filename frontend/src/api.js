export async function api(path, token, body, method) {
  const res = await fetch(path, {
    method: method || (body ? "POST" : "GET"),
    headers: { "Content-Type": "application/json", ...(token && { Authorization: `Bearer ${token}` }) },
    body: body && JSON.stringify(body),
  });
  const data = await res.json();
  if (!res.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Check the form fields");
  return data;
}

// Server-sent events read with fetch, because EventSource cannot send a token.
export async function stream(path, token, onData, body, signal) {
  const res = await fetch(path, {
    method: body ? "POST" : "GET",
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
    body: body && JSON.stringify(body),
    signal,
  });
  if (!res.ok) throw new Error("Request failed. Try logging in again.");
  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return;
    buffer += value;
    const parts = buffer.split("\n\n");
    buffer = parts.pop();
    parts.filter((p) => p.startsWith("data: ")).forEach((p) => onData(JSON.parse(p.slice(6))));
  }
}
