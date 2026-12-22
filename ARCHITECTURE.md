# Architecture
```mermaid
flowchart LR
  UI[React app] -->|REST + SSE| API[FastAPI]
  EXT[MCP client] -->|Streamable HTTP + bearer| MCP[/mcp tools/]
  API --> G[Genie agent] --> MCP
  G --> LLM[LLM]
  API --> S[services.py: all rules]
  MCP --> S --> DB[(SQLite or Postgres)]
```
## Data model
users, tokens (hashed), restaurants, dishes, cart_items (user + dish), confirmations,
orders (items stored as a snapshot), chats (history and pending confirmation).

## Decisions and trade-offs
- **One rules layer.** REST, MCP and Genie call `services.py`.
- **Confirmation id in code.** Random, per user, 10 minute expiry, single use, tied to a hash of
  the cart and address. A prompt cannot guarantee any of this.
- **Genie cannot order by itself.** The model has no `place_order` tool. Code calls it after a
  strict "yes", and asks twice above ₹2,000.
- **Injection.** Restaurant descriptions are never returned by any tool. There is no tool that
  changes the address.
- **Ask or act.** The model decides, following the prompt. It is not enforced in code.
- **Order simulator.** Status is computed from the order's age. No worker to keep alive.
- **ETA.** Prep time plus straight-line distance at 20 km/h. No address coordinates means city centre.
- **Hours.** `is_open` is always enforced; `open_hours` only with `ENFORCE_HOURS=1`.
- **In-process tools.** Genie calls the MCP tool functions directly, without a network hop.

## Known limits
- For external MCP clients the server cannot verify that a human said yes, and the client sets
  `confirm_high_value` itself. The confirmation id still guarantees a preview happened.
- Allergies typed in chat are detected by English patterns. Profile allergens are the reliable path.
- No rate limiting, so a public deployment can use up the LLM quota.
- Signup uses the city centre as the location; the typed address is a label only.
