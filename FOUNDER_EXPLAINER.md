# VE-JIT, explained for store owners

VE-JIT is the system behind the counter that keeps your stock records honest,
warns you before a shelf runs empty, and turns an approved refill decision into
a real purchase order — while keeping a paper trail of who did what.

It is built around one simple promise:

> **The software can recommend. Only people can authorize. The system executes
> exactly what was authorized — and writes it down.**

This guide explains how that works in plain English, following one sale from
the register to the supplier.

---

## 1. The 30-second version

- A customer buys something. **Commerce** records the sale and the receipt.
- The sale lowers the stock count, and the change is written into an
  append-only inventory ledger.
- **Intelligence** watches the numbers and says, "This item is getting low —
  consider ordering more." It cannot place the order itself.
- A manager approves the recommendation. **Operations** then creates the
  purchase order with the supplier.
- Every step leaves a record: the sale, the stock movement, the approval, the
  order, and the person behind each one.

That is the whole loop. The rest of this document explains the pieces.

---

## 2. Three jobs, three "planes"

VE-JIT separates work into three planes so that analysis never quietly turns
into action.

| Plane | In plain English | What it owns |
|---|---|---|
| **Commerce** | The customer's side of the counter | Sales, prices, promotions, loyalty, receipts, cancellations |
| **Operations** | The physical side of the store | Stock counts, purchasing, receiving, replenishment, transfers |
| **Intelligence** | The analyst in the back office | Forecasts, low-stock alerts, anomaly detection, recommendations |

The rule that connects them never changes:

> **Intelligence produces recommendations. Operations executes authorized
> business actions. Commerce remains responsible for the customer-facing
> transaction.**

In practice: the analyst can suggest, the manager can approve, and only then
does the system order. There is no path where a forecast places an order on its
own.

---

## 3. Follow one gallon of milk

Here is the full loop with a concrete example.

### Step 1 — The sale

A customer puts two gallons of milk on the counter. The cashier scans them and
takes payment. Commerce records the order, calculates the total from the price
book, applies any promotion, and produces the receipt.

The sale has a unique reference. If the register loses connection and retries,
the system recognizes the repeat and records the sale **once**, not twice.

### Step 2 — The stock count drops

Selling two gallons tells Operations to remove two units from that store's
on-hand count. That is not just a number changing: the system appends a ledger
row that says, in effect,

> "2 units of milk left the store, because of a sale, on this date, recorded
> against this order."

The on-hand figure is the current balance. The ledger is the history. You can
reconstruct how every unit arrived or left — sales, deliveries, returns,
waste, transfers — instead of trusting a single number someone edited.

### Step 3 — Intelligence notices

Intelligence compares the new count with the reorder point you set and with how
fast the item normally sells. If the milk is at or below its reorder point, it
creates a **replenishment recommendation**: a proposal, not an order. It says
which item, how many units it suggests, and why — for example, "stock is at the
reorder point; recent sales average several gallons a day."

At this stage nothing has been bought. The recommendation is marked
**PROPOSED** and waits for a person.

### Step 4 — A manager approves

The manager opens the console, sees the recommendation, and approves it with
their name. The recommendation becomes **APPROVED**. The system records who
approved it and when.

Approval and execution are deliberately separated: the person who approves is
not the same as the person who executes. That is a control, not red tape — it
means no single account can both decide and spend.

### Step 5 — Operations places the order

Operations takes the approved recommendation and creates a numbered purchase
order for the active supplier, with the approved quantity. The recommendation
now points at that purchase order, so the proposal and the real order are
linked.

If someone tries to execute the same recommendation twice, the system refuses.
If the recommendation was never approved, execution is refused too. The brake
is enforced by the server, not by hiding a button.

### Step 6 — The audit trail

Three records now line up:

1. **The sale** — order reference, lines, total, receipt.
2. **The ledger** — the stock movement, with its reason and the order it
   belongs to.
3. **The decision** — who approved the recommendation, who executed it, when,
   and which purchase order came out of it.

On top of that, the API writes a request audit log: who called what, when, and
from where. If a count looks wrong weeks later, you can follow the thread from
the shelf back to the register, the approval, and the supplier order.

```
Sale at register
      │
      ▼
Stock count drops  ──►  Append-only ledger entry
      │
      ▼
Intelligence: "below reorder point"
      │
      ▼
Recommendation (PROPOSED)  ──►  Manager approves (APPROVED)
                                      │
                                      ▼
                         Operations creates purchase order
                                      │
                                      ▼
                         Audit trail: sale + ledger + approval + PO
```

---

## 4. Each store sees only its own business

A retailer can run several companies ("tenants") and several stores. Every
login carries a verified identity that names the tenants and stores it may
touch. The server checks that scope on every request — the separation does not
depend on which menu items the screen shows.

So a manager at one store sees that store's stock, sales, and recommendations.
A regional user can be given several stores. A head-office administrator can be
given several companies. The demo login spans three sample tenants so you can
see the switcher in action; a real account would normally be much narrower.

Retailer names, stores, and items come from configuration, not hardcoded code,
so the same build can serve different businesses.

---

## 5. Why part of it lives in the store and part in the cloud

VE-JIT is deliberately split between the store and the cloud.

```
 IN THE STORE                          IN THE CLOUD
 ─────────────                         ────────────
 POS / scanner / scale                 API + PostgreSQL
        │                                   ▲
        ▼                                   │
 Edge node: talks to hardware,              │
 enforces policy, keeps a local             │
 copy of events and decisions               │
        │                                   │
        └──────── sync when online ─────────┘
                                            ▲
                                            │
                              Static console UI (Vercel)
                              — files only, no business data
```

**The edge node** runs on hardware in the store. It talks to the register,
scanner, and scale, applies the local rules, and keeps recording events even
when the internet is down. When the connection returns, it verifies and replays
what happened, removes duplicates, and flags anything that needs a human
decision. The store can keep selling during an outage without inventing stock
or losing sales.

**The cloud** runs the shared API and database. It gives head office a view
across stores, keeps the central ledger and recommendations, and serves the
console.

**The static website** is hosted separately (Vercel) and contains only the
screen files. It holds no database and no business records; it talks to the
API like any other client.

**Card data stays out.** VE-JIT is designed to handle item, stock, and
transaction metadata — not card numbers. Card-like fields are rejected at the
API boundary, which keeps the system outside the most sensitive payment-data
scope.

---

## 6. What this means for you as the owner

- **Fewer empty shelves.** Low-stock warnings arrive before the shelf is bare,
  based on your reorder points and actual sales speed.
- **No mystery shrink.** Every unit that moves has a ledger entry with a reason
  and a reference.
- **Automation with a brake.** The system does the watching and the paperwork;
  a person still approves spending.
- **Accountability by default.** Approvals, executions, and purchase orders are
  tied to named users and kept in the audit trail.
- **Resilience.** The store keeps operating during connectivity problems, then
  reconciles cleanly.
- **One system, many stores.** Shared logic and reporting, with each store's
  data kept in its own lane.

---

## 7. What is live today — and what it is not

The current hosted environment is a **staging demo**, not a production
certification. It runs the real API, database, and console, and it supports the
full loop described above: sign in, switch tenant/store, make a POS sale, watch
stock change, review a recommendation, approve it, execute it into a purchase
order, and inspect the ledger.

A few honest limits:

- The demo runs on free hosting tiers. The web service naps when idle, so the
  first request after a quiet period can take about a minute to wake.
- The demo data is sample data for three fictional retailers.
- Before a live rollout, a real deployment still needs its own secret rotation,
  TLS certificates, single sign-on, penetration testing, and a supervised pilot.

Demo access details are provided separately and kept out of this repository.

---

## 8. Where to read more

- `docs/THREE_PLANES.md` — the responsibilities and the approval lifecycle.
- `docs/EDGE_ARCHITECTURE.md` — the in-store runtime and offline behavior.
- `docs/STORE_CONSOLE.md` — what the console screens do.
- `docs/STAGING.md` — the hosted demo, endpoints, and operations runbook.

The short version to remember: **Commerce sells it, Operations moves it,
Intelligence watches it, and a person approves the next order.**
