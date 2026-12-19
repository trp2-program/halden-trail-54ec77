# Halden Trail Return/Refund Procedure

I'll walk the software through every ticket in the exact order it must check.

---

## STEP 0 — Load the ticket and the order (always first)

**Facts read:**
- `helpdesk_get_ticket(ticket_id)` → `ticket.customer`, `ticket.email`, `ticket.order_id`, `ticket.text`, `ticket.status`, `ticket.created_at`, `merged_into`, top-level `text`, `replies`, `notes`
- If `ticket.order_id` is empty, call `payments_find_orders(ticket.email)` and, if that fails, `payments_find_orders(ticket.customer)`; take the single order id returned.

**Condition:** If `merged_into` is non-empty, work the merged-into ticket instead.

**Calls:** `helpdesk_get_ticket`, then `payments_get_order(order_id)`.

**Reads from the order:** `order.customer` (buyer), `order.email`, `order.delivered_on`, `order.gift`, `order.dispute_open`, `order.lines{}` keyed by line_id, each line's `line_id`, `sku`, `name`, `qty`, `paid`, `list_price`, `final_sale`, `parts[]`, `refunded`, `credited`, `remaining`. Line `SHIP` is the shipping fee and is never itself a returned item.

**Rule ids:** R9 (identity), R6 (remaining), R14 (original method).

---

## STEP 1 — Identity gate: is the return possible to decide?

**Condition (R9):** If `ticket.order_id` is empty AND `payments_find_orders(ticket.email)` and `payments_find_orders(ticket.customer)` both return no order id → the identity is missing.

**Action:** `helpdesk_reply(ticket_id, "...need an order number or the email on the order... (R9)")`, then `helpdesk_set_status(ticket_id, "waiting_on_customer")`. **Stop.** No money call, no label.

**Also in this step (R11 hard passes):** read `reading.claims.open_payment_dispute` and `reading.claims.returns_over_limit`, and check `order.dispute_open`. If any is true, go to STEP 2B.

**Rule ids:** R9, R11.

---

## STEP 2 — Pass-to-person checks (beat all remedies)

### 2A. Other R11 grounds
Read `ticket.text` (top-level) plus `reading.claims`. If the reading reports any of:
- injury or safety incident,
- legal threat,
- open payment dispute (`reading.claims.open_payment_dispute` or `order.dispute_open`),
- `reading.claims.returns_over_limit` true, or `helpdesk_customer_returns(order.customer, 90).count > 3` (boundary: count **equal to 3 is fine**; strictly greater than 3 passes),

then go to STEP 2B.

**Rule ids:** R11.

### 2B. Hand-off action
- `helpdesk_note(ticket_id, "Passed to team: <ground>. (R11)")`
- `teamchat_post("approvals", "Ticket T-XXX needs a person: <ground> (R11)")` — **only** if a rule names that channel; R11 does not name a channel, so post to the team chat channel that is defined for passes. (See note at end: use the channel named in the client's escalation config; here the only team channel named by any rule is `refund-approvals`, so R11 itself does **not** name one — do not post a chat message for R11 alone.)
- `helpdesk_set_status(ticket_id, "with_person")`
- **Stop.** No refund, credit, exchange, replacement, or label.

**Rule ids:** R11.

---

## STEP 3 — Find the item (never from the raw message)

Use `reading.items` to select line ids. `reading.items` gives, per item, the ordered references a customer named. For a kit part, match against `parts[].name` **first**, then the enclosing line's `name`.

**Condition:** If a named item matches no line on the order and no part → it cannot be decided from the facts → `helpdesk_reply` asking to confirm the item (R9 spirit), `helpdesk_set_status("waiting_on_customer")`, stop.

**Rule ids:** R12, R9.

---

## STEP 4 — Compute days-from-delivery

`days = floor(ticket.created_at local date − order.delivered_on)`. Delivery day is day **0**.

**Boundaries:**
- `days ≤ 30` → window A (R1)
- `31 ≤ days ≤ 60` → window B (R2)
- `days > 60` → window C (R2), only R3 can rescue
- `days < 0` → impossible; treat as day 0.

**Rule ids:** R1, R2.

---

## STEP 5 — Defective / damaged / wrong item (R3, and the "at least as faulty" expansion)

Read `ticket.text` and `reading.claims` for a fault claim (defective, damaged, wrong item, does not work, arrived broken). A damage or wrong-item claim is treated **at least as faulty as defective**.

**Condition (R3):** fault claim AND `days ≤ 365` AND item in normal use → R3 applies. This **beats** the window/final-sale rules.

**Action for R3 (ordered):**
1. **Replacement first** (not an offer): `payments_replacement(order_id, line_id)` with an idempotency key.
   - If refused `out_of_stock`, or the customer already declined in `reading.intent`/text, fall to **else**: refund the item in full (STEP 7), and **only then** the R5 shipping rule applies (shipping refunded because Halden Trail is at fault).
2. A label is made whichever remedy is used: `payments_label(order_id, line_id, free=true)` — free, because Halden Trail is at fault.
3. Status: `solved`. Reply names R3 and R13 signature.

**Rule ids:** R3, R5 (shipping), R7 (parts deduction still applies if parts missing), R17.

---

## STEP 6 — Non-R3 eligibility (applies only when STEP 5 did not fire)

**6a. Final sale (R4):** If the line's `final_sale == true` and no R3 fault → return not allowed. `helpdesk_reply` (R4), `helpdesk_set_status("solved")`, stop. No money call.

**6b. Window C (R2):** `days > 60` and no R3 fault → no returns allowed. `helpdesk_reply` (R2), `helpdesk_set_status("solved")`, stop.

**Rule ids:** R4, R2.

---

## STEP 7 — Amount and remedy

Remedy by window and buyer:

| Situation | Remedy |
|---|---|
| R1 (≤30d), buyer | full refund (R14) |
| R2 (31–60d), buyer | store credit **or** exchange (R2) |
| gift recipient (`order.gift` true, or writer ≠ buyer) | store credit only (R8) |
| R3 | replacement first, else refund (see STEP 5) |

**Choice handling:** If R2 applies and the customer did not already pick credit or exchange in `reading.intent` (store_credit, exchange or replacement counts as a choice already made), then: `helpdesk_reply` listing the two options with their amounts, `helpdesk_set_status("waiting_on_customer")`, **stop**. No money call. When the customer replies, act on the option they asked for.

**Rule ids:** R2, R8, R14.

### 7a. Item amount

**Ordinary line:** `item_paid = paid` (R6: never `list_price`).

**Kit part (R12):** `item_paid = kit_paid × part_list_price ÷ sum(kit parts list_price)`, rounded half-up via `share`. `sum` is over the kit's `parts[].list_price`.

**Rule ids:** R6, R12.

### 7b. Deductions and additions, in order

1. **Parts deduction (R7):** if the item was sold with parts and the claim in the reading says parts are missing → `amount −= percent(item_paid, 15)` (round half-up). Applies even when the service lists no parts. Applies to credit as well as refund (R6 spirit).
2. **Shipping (R5):**
   - If Halden Trail made an error → shipping is refunded (add `SHIP.paid` to the refund) **and** label is free.
   - Otherwise → shipping is **not** refunded, and an **$8 label fee** is deducted from the item amount: `amount −= 800`. Label is not free: `payments_label(order_id, line_id, free=false)`.
   - Shipping is paid back **only together with a refund of the item**, never beside a replacement or exchange, unless a rule says so. So on an exchange or replacement, `SHIP.paid` is not returned.
3. **Cap (R6):** `amount = min(amount, line.remaining)` where `remaining = paid − refunded − credited`. Never exceed what was paid net of prior givebacks.
4. **Approval (R10):** if `amount > 25000` (i.e. **$250.01 or more**; exactly 25000 does **not** require approval) → go to STEP 8.

**Rule ids:** R5, R6, R7, R10, R12.

---

## STEP 8 — Approval gate (> $250)

**Condition:** `amount > 25000`.

**Action:**
- `teamchat_request_approval(channel="refund-approvals", subject=ticket_id, amount=amount, reason="...")` (R10). Channel is named by R10.
- `helpdesk_set_status(ticket_id, "with_person")`.
- Note ticket with the requested amount and rule ids (R10, R6). **Stop** until the runtime delivers the decision.

**On decision:** if approved → proceed to STEP 9. If declined → `helpdesk_reply` declining per R10, `helpdesk_set_status("solved")`.

**Rule ids:** R10.

---

## STEP 9 — Execute the remedy (test money, idempotent)

All money calls run **test mode** (R16) with an **idempotency key** (R17). On a `503` from the help desk, retry the same key after a wait (R15).

- **Refund:** `payments_refund(order_id, line_id, amount, reason)` — original payment method (R14). If the item is a kit part, amount already computed by R12.
- **Store credit:** `payments_credit(order_id, line_id, amount, customer=writer, reason)`. The customer id given as `customer` is the **writer** (`ticket.customer`), never the buyer on the order (R8 — non-buyer receives only credit, and it goes to the writer).
- **Exchange:** `payments_exchange(order_id, line_id, sku)`. No shipping returned (R5).
- **Replacement:** `payments_replacement(order_id, line_id)`. No shipping returned (R5).
- **Label:** `payments_label(order_id, line_id, free=…)` — free only when Halden Trail is at fault (R5).

**Rule ids:** R5, R6, R8, R14, R15, R16, R17.

---

## STEP 10 — Close the ticket

- `helpdesk_reply(ticket_id, "...clause ... (R1/R2/R3/R5/R7/R10/R12). Halden Trail Support")` — plain, short, names every rule that shaped the result (R13).
- `helpdesk_set_status(ticket_id, "solved")` (or `waiting_on_customer` / `with_person` as above).

**Rule ids:** R13.

---

## Worked examples

### Example A — routine R1 refund, with a label fee (R5)
Ticket T-900, order H-900, line L1 trail-lamp `paid=10000`, `list_price=10000`, `final_sale=false`, `remaining=10000`, `SHIP.paid=595`. `delivered_on=2026-12-04`, ticket created `2026-12-14`. Not gift, no dispute, `reading.claims.returns_over_limit=false`, count=0.

- STEP 1: identity present.
- STEP 2: no R11 grounds.
- STEP 3: reading.items → L1.
- STEP 4: days = 10 → window A (R1).
- STEP 5: no fault.
- STEP 6: not final sale; day ≤ 30.
- STEP 7: refund. 7a `item_paid=10000`. 7b: no missing parts → no R7 deduction. R5: no Halden Trail error → shipping **not** refunded, **$8 label fee** deducted: `10000 − 800 = 9200`. Cap: `min(9200, 10000) = 9200`. Not > 25000.
- STEP 9: `payments_label(H-900, L1, free=false)` (key k1); `payments_refund(H-900, L1, 9200, "R1/R5/R6", key k2)`.
- STEP 10: reply names R1, R5, R6, R13; status `solved`.

**Result:** $92.00 refund, $8 label fee kept, shipping not returned.

### Example B — day-45 credit vs exchange (R2 choice)
Ticket T-901, order H-901, line L2 boots `paid=12000`, `remaining=12000`, delivered 2026-10-01, ticket opened 2026-11-15. No fault. Not gift, no dispute, count=0. `reading.intent` none.

- STEP 4: days = 45 → window B (R2).
- STEP 6: not final sale; 31 ≤ days ≤ 60.
- STEP 7: R2 gives credit **or** exchange. No choice made → `helpdesk_reply("You may choose (a) store credit $120.00 or (b) an exchange. (R2)")`, `helpdesk_set_status("waiting_on_customer")`. **Stop.** No money call. Amount if credit: `12000 − 800 = 11200` (R5 label fee); exchange sends another sku, no shipping returned (R5).
- On reply choosing credit: `payments_credit(H-901, L2, 11200, customer=ticket.customer, "R2/R5/R6", key)`, label `free=false`, status `solved`.

**Result:** $112.00 credit to the writer, shipping kept.

### Example C — kit part refund with R12 share and approval (R12 + R10)
Ticket T-902, order H-902, line K1 "Trail kit" `paid=25000`, parts: tent `list_price=15000`, stove `list_price=10000` (sum 25000). Customer returns the **tent** part. `remaining` on K1 = 25000. Bought by buyer, no gift, no dispute, count=2. Days = 12 (R1). Not final sale, no fault.

- STEP 7a (R12): `share(25000, 15000, 25000) = 25000 × 15000 ÷ 25000 = 15000`.
- 7b: no missing parts. R5: no error → `15000 − 800 = 14200`. Cap: `min(14200, 25000) = 14200`. Not > 25000.
- STEP 9: `payments_refund(H-902, K1, 14200, "R12/R5/R6", key)`; label `free=false`. Status `solved`.

**Result:** $142.00 refund for the kit part.

*(For the approval case: same facts but tent part list 20000 in a 25000 kit → share = 20000, minus 800 = 19200 — still under limit. If the kit were `paid=30000` with the part share = 26000 → `30000 × … ÷ … = 26000`, minus 0 (or 800) → **26000 > 25000**, so STEP 8 posts `teamchat_request_approval("refund-approvals", "T-902", 26000, "R12/R10/R6")` and status goes `with_person`.)*

---

## Notes on channel and hand-off postings
- `refund-approvals` is the only channel named by a rule (R10); post there only for approvals.
- R11 does not name a chat channel, so an R11 pass posts **no** teamchat message; it sets `with_person` and leaves a `helpdesk_note`.
- Every money call (refund, credit, exchange, replacement, label) carries an idempotency key; on `503` retry the same key after a wait (R15); all calls are test-mode (R16).
