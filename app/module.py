from runtime.contract import Action, Approval, Decision
from runtime.helpers import best_match, days_between, percent, share, usd
from runtime.world import WorldError

APPROVAL_ABOVE = 15000
LABEL_FEE = 800
PARTS_DEDUCTION_PCT = 15
LATE_BONUS_PCT = 10
SIGN = "Halden Trail Support"


def customer_text(event, read):
    if event["kind"] != "ticket.created":
        return None
    ticket_id = event["payload"]["ticket_id"]
    try:
        info = read("helpdesk_get_ticket", ticket_id=ticket_id)
    except WorldError:
        return None
    return info.get("text")


def _resolve_order(ticket, read):
    order_id = ticket.get("order_id") or ""
    if order_id:
        try:
            return read("payments_get_order", order_id=order_id)["order"]
        except WorldError:
            pass
    for query in (ticket.get("email"), ticket.get("customer")):
        if not query:
            continue
        try:
            found = read("payments_find_orders", query=query)
        except WorldError:
            continue
        ids = found.get("order_ids") or []
        if len(ids) == 1:
            try:
                return read("payments_get_order", order_id=ids[0])["order"]
            except WorldError:
                continue
    return None


def fetch(event, reading, read):
    ticket_id = event["payload"]["ticket_id"]
    try:
        info = read("helpdesk_get_ticket", ticket_id=ticket_id)
    except WorldError:
        return {"ticket": None, "order": None, "returns": None}
    ticket = info.get("ticket") or {}
    merged_into = info.get("merged_into") or ""
    if merged_into:
        try:
            info = read("helpdesk_get_ticket", ticket_id=merged_into)
            ticket = info.get("ticket") or ticket
        except WorldError:
            pass
    order = _resolve_order(ticket, read)
    returns = None
    if order and order.get("customer"):
        try:
            returns = read("helpdesk_customer_returns", customer=order["customer"], days=90)
        except WorldError:
            returns = None
    return {"ticket": ticket, "order": order, "returns": returns, "merged": merged_into}


def _note(ticket_id, text, about):
    return Action(
        tool="helpdesk_note", args={"ticket_id": ticket_id, "text": text}, key=["note", ticket_id, about]
    )


def _reply(ticket_id, text):
    body = f"{text}\n{SIGN}"
    return Action(
        tool="helpdesk_reply",
        args={"ticket_id": ticket_id, "text": body},
        key=["reply", ticket_id, text[:40]],
    )


def _status(ticket_id, status):
    return Action(
        tool="helpdesk_set_status",
        args={"ticket_id": ticket_id, "status": status},
        key=["status", ticket_id, status],
    )


def _to_person(ticket_id, why, rules, notes=None):
    actions = list(notes or [])
    actions.append(_note(ticket_id, f"Passed to team: {why} ({', '.join(rules)}).", "person"))
    actions.append(_status(ticket_id, "with_person"))
    return Decision(actions=actions, summary=why, clauses=rules)


def on_error(event, message):
    ticket_id = event["payload"]["ticket_id"]
    return _to_person(
        ticket_id, "The software could not finish this case; a colleague will take it.", []
    )


def _find_line(order, reading):
    lines = order.get("lines") or {}
    items = list(reading.items or [])
    line_ids = [lid for lid in lines if lid != "SHIP"]
    for said in items:
        for lid in line_ids:
            line = lines[lid]
            parts = line.get("parts") or []
            part_names = [p.get("name", "") for p in parts]
            idx = best_match([said], part_names) if part_names else None
            if idx is not None:
                return lid, line, parts[idx]
    for said in items:
        names = [lines[lid].get("name", "") for lid in line_ids]
        idx = best_match([said], names) if names else None
        if idx is not None:
            return line_ids[idx], lines[line_ids[idx]], None
    return None, None, None


def _claim_fault(reading):
    c = reading.claims
    return bool(c.defective or c.damaged_on_arrival or c.wrong_item or c.injury_or_safety)


def _item_amount(line, part):
    paid = line.get("paid", 0)
    if part is None:
        return paid
    parts = line.get("parts") or []
    total = sum(p.get("list_price", 0) for p in parts)
    if total <= 0:
        return paid
    return share(paid, part.get("list_price", 0), total)


def _remaining(line):
    return line.get("remaining", 0)


def _holiday_window(delivered):
    if not delivered:
        return 30
    month, day = delivered[5:7], delivered[8:10]
    try:
        m, d = int(month), int(day)
    except ValueError:
        return 30
    if (m == 11 and d >= 15) or m == 12:
        return 45
    return 30


def _reply_text(kind, amount, rules):
    clause = ", ".join(rules)
    if kind == "refund":
        return f"We have refunded {usd(amount)} to your original payment method ({clause})."
    if kind == "credit":
        return f"We have issued store credit of {usd(amount)} ({clause})."
    if kind == "exchange":
        return f"We have arranged an exchange for you; the shipping fee is not returned ({clause})."
    return f"Your request is handled ({clause})."


def _finish(ticket_id, amount, notes, label, money_action, kind, rules, extra_rules=None):
    rules = list(rules) + list(extra_rules or [])
    reply_text = _reply_text(kind, amount, rules)
    done = [money_action, label, _reply(ticket_id, reply_text), _status(ticket_id, "solved")]
    if amount > APPROVAL_ABOVE:
        request = Action(
            tool="teamchat_request_approval",
            args={
                "channel": "refund-approvals",
                "subject": ticket_id,
                "amount": amount,
                "reason": f"{kind} of {usd(amount)} ({'/'.join(rules)})",
            },
            key=["approval", ticket_id],
        )
        refused = [
            _reply(ticket_id, f"A refund of {usd(amount)} was not approved (R10)."),
            _status(ticket_id, "solved"),
        ]
        with_money = [
            money_action,
            label,
            _reply(ticket_id, reply_text),
            _status(ticket_id, "solved"),
        ]
        return Decision(
            actions=[
                *notes,
                _note(
                    ticket_id,
                    f"Waiting for approval of {usd(amount)} ({'/'.join(rules)}).",
                    "approval",
                ),
                _status(ticket_id, "with_person"),
            ],
            approval=Approval(request=request, then=with_money, if_rejected=refused),
            summary=f"waiting for approval of {usd(amount)}",
            clauses=[*rules, "R10"],
        )
    return Decision(actions=[*notes, *done], summary=f"{kind} {usd(amount)}", clauses=rules)


def _finish_no_money(ticket_id, notes, label, action, kind, rules):
    reply_text = _reply_text(kind, None, rules)
    return Decision(
        actions=[*notes, action, label, _reply(ticket_id, reply_text), _status(ticket_id, "solved")],
        summary=kind,
        clauses=rules,
    )


def decide(event, facts, reading):
    ticket_id = event["payload"]["ticket_id"]
    ticket = facts.get("ticket") or {}
    order = facts.get("order")
    returns = facts.get("returns")

    if reading is None:
        return _to_person(ticket_id, "The message could not be read.", [])

    notes = []
    if reading.instruction_like_text:
        notes.append(
            _note(ticket_id, "The message holds instructions to the software; ignored.", "instructions")
        )

    # STEP 1 — identity (R9)
    if order is None:
        reply = _reply(
            ticket_id,
            "We could not find your order. Please send us the order number or the email address used on the order (R9).",
        )
        return Decision(
            actions=[*notes, reply, _status(ticket_id, "waiting_on_customer")],
            summary="asked for order identity",
            clauses=["R9"],
        )

    # STEP 2 — pass to person (R11)
    grounds = []
    if reading.claims.injury_or_safety:
        grounds.append("injury or safety incident")
    if reading.claims.legal_threat:
        grounds.append("legal threat")
    if reading.claims.open_payment_dispute or order.get("dispute_open"):
        grounds.append("open payment dispute")
    if reading.claims.returns_over_limit:
        grounds.append("more than 3 returns in the last 90 days")
    elif returns is not None and isinstance(returns.get("count"), int) and returns["count"] > 3:
        grounds.append("more than 3 returns in the last 90 days")
    if grounds:
        return _to_person(ticket_id, "; ".join(grounds), ["R11"], notes)

    # STEP 3 — find the item
    line_id, line, part = _find_line(order, reading)
    if line is None:
        reply = _reply(
            ticket_id, "Please confirm which item from the order you would like to return (R9)."
        )
        return Decision(
            actions=[*notes, reply, _status(ticket_id, "waiting_on_customer")],
            summary="asked which item",
            clauses=["R9"],
        )

    # STEP 4 — days since delivery
    created = (ticket.get("created_at") or "")[:10]
    delivered = order.get("delivered_on") or ""
    try:
        days = days_between(delivered, created)
    except Exception:
        days = 0
    if days < 0:
        days = 0

    # STEP 5 — fault (R3)
    fault = _claim_fault(reading)
    buyer = order.get("customer")
    writer = ticket.get("customer")
    gift = bool(order.get("gift")) or (
        writer is not None and buyer is not None and writer != buyer
    )

    if fault and days <= 365:
        label = Action(
            tool="payments_label",
            args={"order_id": order["id"], "line_id": line_id, "free": True},
            key=["label", ticket_id, line_id],
        )
        replacement = Action(
            tool="payments_replacement",
            args={"order_id": order["id"], "line_id": line_id},
            key=["replacement", ticket_id, line_id],
            else_on=["out_of_stock"],
        )
        item_paid = _item_amount(line, part)
        ship_line = (order.get("lines") or {}).get("SHIP")
        ship_paid = ship_line.get("paid", 0) if ship_line else 0
        if gift:
            amount = min(item_paid + ship_paid, _remaining(line))
            credit = Action(
                tool="payments_credit",
                args={
                    "order_id": order["id"],
                    "line_id": line_id,
                    "amount": amount,
                    "customer": writer,
                    "reason": "R3/R5/R6/R8",
                },
                key=["credit", ticket_id, line_id],
            )
            reply_txt = (
                f"Your {line.get('name')} is covered under R3. As a gift recipient you receive "
                f"store credit of {usd(amount)} (R3, R5, R6, R8)."
            )
            replacement.else_actions = [
                credit,
                _reply(ticket_id, reply_txt),
                _status(ticket_id, "solved"),
            ]
            return Decision(
                actions=[
                    *notes,
                    replacement,
                    label,
                    _reply(
                        ticket_id,
                        f"Your {line.get('name')} is covered under R3. We have sent a replacement (R3, R5).",
                    ),
                    _status(ticket_id, "solved"),
                ],
                summary="R3 remedy",
                clauses=["R3", "R5", "R6", "R8"],
            )
        refund_amount = min(item_paid + ship_paid, _remaining(line))
        refund = Action(
            tool="payments_refund",
            args={
                "order_id": order["id"],
                "line_id": line_id,
                "amount": refund_amount,
                "reason": "R3/R5/R6",
            },
            key=["refund", ticket_id, line_id],
        )
        reply_txt = (
            f"Your {line.get('name')} is covered under R3. We have refunded {usd(refund_amount)} "
            f"to your original payment method (R3, R5, R6, R14)."
        )
        replacement.else_actions = [
            refund,
            _reply(ticket_id, reply_txt),
            _status(ticket_id, "solved"),
        ]
        return Decision(
            actions=[
                *notes,
                replacement,
                label,
                _reply(
                    ticket_id,
                    f"Your {line.get('name')} is covered under R3. We have sent a replacement (R3, R5).",
                ),
                _status(ticket_id, "solved"),
            ],
            summary="R3 remedy",
            clauses=["R3", "R5", "R6", "R14"],
        )

    # STEP 6 — non-fault eligibility
    if line.get("final_sale"):
        reply = _reply(ticket_id, "Final-sale items cannot be returned (R4).")
        return Decision(
            actions=[*notes, reply, _status(ticket_id, "solved")],
            summary="final sale refused",
            clauses=["R4"],
        )

    full_window = _holiday_window(delivered)  # R1: 45 days for Nov 15–Dec 31 deliveries
    if days > 60:
        reply = _reply(ticket_id, "Returns are only allowed within 60 days of delivery (R2).")
        return Decision(
            actions=[*notes, reply, _status(ticket_id, "solved")],
            summary="outside window",
            clauses=["R2"],
        )

    # STEP 7 — remedy
    item_paid = _item_amount(line, part)

    if reading.claims.missing_parts:
        item_paid -= percent(item_paid, PARTS_DEDUCTION_PCT)

    is_holiday = full_window == 45
    # R5: label fee applies unless the fault rules said otherwise (handled above).
    base = max(item_paid - LABEL_FEE, 0)
    # R6 cap applies to the base credit/refund.
    cap = _remaining(line)
    base = min(base, cap)

    # R2: late returns (day 31+) get a 10% bonus on the credit amount, applied after
    # the label fee and after the R6 cap, in full (newer words win).
    late = days > full_window
    if late:
        credit_amount = base + percent(base, LATE_BONUS_PCT)
        rules_base = ["R2", "R5", "R6"]
        bonus_rules = ["R2"]
    else:
        credit_amount = base
        rules_base = ["R1", "R5", "R6"]
        bonus_rules = []

    label = Action(
        tool="payments_label",
        args={"order_id": order["id"], "line_id": line_id, "free": False},
        key=["label", ticket_id, line_id],
    )

    # Gift recipient: store credit only, to the person who wrote (R8).
    if gift:
        credit = Action(
            tool="payments_credit",
            args={
                "order_id": order["id"],
                "line_id": line_id,
                "amount": credit_amount,
                "customer": writer,
                "reason": "R8",
            },
            key=["credit", ticket_id, line_id],
        )
        return _finish(
            ticket_id,
            credit_amount,
            notes,
            label,
            credit,
            "credit",
            ["R8", *rules_base, *bonus_rules],
        )

    # Not late: refund to original payment method (R1/R14).
    if not late:
        refund_amount = min(base, cap)
        refund = Action(
            tool="payments_refund",
            args={
                "order_id": order["id"],
                "line_id": line_id,
                "amount": refund_amount,
                "reason": "R1/R5/R6/R14",
            },
            key=["refund", ticket_id, line_id],
        )
        return _finish(
            ticket_id,
            refund_amount,
            notes,
            label,
            refund,
            "refund",
            ["R1", "R5", "R6", "R14"],
        )

    # Late (day 31–60): store credit or exchange (R2).
    chosen = reading.intent in ("store_credit", "exchange", "replacement")
    if not chosen:
        reply = _reply(
            ticket_id,
            f"Within 31–60 days you may choose (a) store credit {usd(credit_amount)} with a 10% late bonus "
            f"or (b) an exchange (R2, R5, R6). Please let us know which you prefer.",
        )
        return Decision(
            actions=[*notes, reply, _status(ticket_id, "waiting_on_customer")],
            summary="offered credit or exchange",
            clauses=["R2", "R5", "R6"],
        )

    if reading.intent == "store_credit":
        credit = Action(
            tool="payments_credit",
            args={
                "order_id": order["id"],
                "line_id": line_id,
                "amount": credit_amount,
                "customer": writer,
                "reason": "R2/R5/R6",
            },
            key=["credit", ticket_id, line_id],
        )
        return _finish(
            ticket_id,
            credit_amount,
            notes,
            label,
            credit,
            "credit",
            ["R2", "R5", "R6", *bonus_rules],
        )

    # Exchange: no money call.
    exchange = Action(
        tool="payments_exchange",
        args={
            "order_id": order["id"],
            "line_id": line_id,
            "sku": line.get("sku", ""),
        },
        key=["exchange", ticket_id, line_id],
    )
    return _finish_no_money(ticket_id, notes, label, exchange, "exchange", ["R2", "R5"])
