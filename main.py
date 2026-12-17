import sys, json, uuid, datetime, threading

# Load static policy (could be reloaded on the fly in a real system)
POLICY = {
    "test_mode_only": True,
    "idempotency_required": True,
    "standard_window_days": 14,
    "window_days": 14,
    "late_window_days": 60,
    "defect_window_days": 365,
    "approval_limit_usd": 300.0,
    "fee_usd": 0.0,
    "label_fee_usd": 0.0,
    "incomplete_deduction_pct": 0.0,
    "deduction_pct": 0.0,
    "late_credit_bonus_pct": 0.0,
    "bonus_pct": 0.0,
    "max_history_count": 3,
    "approval_channel": "#it-ops",
    "reply_signature": "\u2014 Automated Refund Bot",
    "loan_max_duration_days": 14,
    "hardware_approval_amount_usd": 300,
    "use_idempotency_key": True,
    "schedule_overdue_check": "daily",
    "virtual_now": "2026-12-15T11:00:00Z",
    "refund_amount_limit_usd": None,
    "refund_product_categories_excluded": [],
    "refund_time_window_days": None,
    "escalation_channels": ["#it-ops"]
}

# In‑memory stores for idempotency & request tracking
processed_deliver_ids = set()
approval_requests_sent = {}  # request_id -> bool
lock = threading.Lock()

cid_counter = 0

def next_cid():
    global cid_counter
    cid_counter += 1
    return str(cid_counter)

def write_json(obj):
    sys.stdout.write(json.dumps(obj, separators=(',', ':')) + "\n")
    sys.stdout.flush()

def read_json_line():
    line = sys.stdin.readline()
    if not line:
        return None
    return json.loads(line)

def call_world(tool_name, arguments, idempotency_key):
    cid = next_cid()
    request = {
        "id": cid,
        "method": "world.call",
        "params": {
            "tool_name": tool_name,
            "arguments": arguments,
            "idempotency_key": idempotency_key
        }
    }
    write_json(request)
    # Wait for the matching response
    while True:
        resp = read_json_line()
        if resp is None:
            raise RuntimeError("World terminated unexpectedly")
        if resp.get("id") == cid:
            return resp.get("result")

def iso_to_dt(iso_str):
    return datetime.datetime.fromisoformat(iso_str.replace('Z', '+00:00'))

def handle_health(req):
    write_json({"id": req["id"], "result": {"ok": True}})

def handle_deliver(req):
    req_id = req["id"]
    params = req.get("params", {})
    kind = params.get("kind")
    virtual_now = iso_to_dt(params.get("virtual_now", POLICY["virtual_now"]))
    payload = params.get("payload", {})

    # Ensure exactly‑once handling per request id
    with lock:
        if req_id in processed_deliver_ids:
            write_json({"id": req_id, "result": {"status": "handled", "summary": f"duplicate {kind} ignored v1"}})
            return
        processed_deliver_ids.add(req_id)

    # Dispatch based on kind
    if kind == "refund_requested":
        result = handle_refund_requested(req_id, virtual_now, payload)
    elif kind == "approval_decided":
        result = handle_approval_decided(req_id, virtual_now, payload)
    elif kind == "schedule.overdue_check":
        result = handle_overdue_check(req_id, virtual_now)
    else:
        # For other events we simply acknowledge
        result = {"status": "handled", "summary": f"{kind} processed v1"}

    write_json({"id": req_id, "result": result})

def handle_refund_requested(req_id, now, payload):
    # Expected payload fields: request_id, amount, category, created_at
    request_id = payload.get("request_id")
    amount = payload.get("amount", 0.0)
    category = payload.get("category", "")
    created_at = iso_to_dt(payload.get("created_at", now.isoformat()))

    # Policy checks
    exceeds_limit = POLICY["approval_limit_usd"] is not None and amount > POLICY["approval_limit_usd"]
    excluded_category = category in POLICY["refund_product_categories_excluded"]
    time_window_ok = True
    if POLICY["refund_time_window_days"] is not None:
        delta = (now - created_at).days
        time_window_ok = delta <= POLICY["refund_time_window_days"]

    needs_approval = exceeds_limit or excluded_category or not time_window_ok

    if needs_approval:
        # Ensure exactly one approval request per refund request
        with lock:
            if approval_requests_sent.get(request_id):
                # Already asked – do not duplicate
                return {"status": "handled", "summary": f"refund_requested already escalated v1"}
            approval_requests_sent[request_id] = True
        message = (f"Refund request {request_id} requires approval:\n"
                   f"- Amount: ${amount:.2f}\n"
                   f"- Category: {category}\n"
                   f"- Created: {created_at.isoformat()}")
        call_world(
            "teamchat_request_approval",
            {"channel": POLICY["approval_channel"], "message": message},
            idempotency_key=f"refund_approval:{request_id}"
        )
        return {"status": "handled", "summary": f"refund_requested escalated v1"}
    else:
        # Auto‑approve: reply on helpdesk
        reply_text = (f"Your refund of ${amount:.2f} has been approved and will be processed shortly.\n"
                      f"{POLICY["reply_signature"]}")
        call_world(
            "helpdesk_reply",
            {"request_id": request_id, "message": reply_text},
            idempotency_key=f"refund_reply:{request_id}"
        )
        return {"status": "handled", "summary": f"refund_requested auto‑approved v1"}

def handle_approval_decided(req_id, now, payload):
    # Expected payload: request_id, decision ("approved"/"denied"), original_kind
    request_id = payload.get("request_id")
    decision = payload.get("decision")
    amount = payload.get("amount", 0.0)
    if decision == "approved":
        reply_text = (f"Your refund of ${amount:.2f} has been approved by a human operator and will be processed.\n"
                      f"{POLICY["reply_signature"]}")
        call_world(
            "helpdesk_reply",
            {"request_id": request_id, "message": reply_text},
            idempotency_key=f"refund_reply:{request_id}"
        )
        return {"status": "handled", "summary": f"approval_decided approved v1"}
    else:
        reply_text = (f"Your refund request could not be approved. Please contact support for further assistance.\n"
                      f"{POLICY["reply_signature"]}")
        call_world(
            "helpdesk_reply",
            {"request_id": request_id, "message": reply_text},
            idempotency_key=f"refund_reply:{request_id}"
        )
        return {"status": "handled", "summary": f"approval_decided denied v1"}

def handle_overdue_check(req_id, now):
    # Retrieve active loans
    loans = call_world(
        "loans_list_active",
        {},
        idempotency_key=f"overdue_check:{now.isoformat()}"
    ) or []
    overdue_count = 0
    for loan in loans:
        # Expected loan fields: loan_id, start_date (ISO), asset_id, assignee
        start = iso_to_dt(loan.get("start_date"))
        max_days = POLICY["loan_max_duration_days"]
        if (now - start).days > max_days:
            overdue_count += 1
            message = (f"Loan {loan.get('loan_id')} for asset {loan.get('asset_id')} assigned to "
                       f"{loan.get('assignee')} is overdue (started {start.date()}, >{max_days}d).")
            call_world(
                "teamchat_post",
                {"channel": POLICY["approval_channel"], "message": message},
                idempotency_key=f"overdue_notice:{loan.get('loan_id')}"
            )
    return {"status": "handled", "summary": f"overdue_check processed, {overdue_count} overdue v1"}

def main():
    while True:
        line = sys.stdin.readline()
        if not line:
            break
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        method = req.get("method")
        if method == "health":
            handle_health(req)
        elif method == "deliver":
            handle_deliver(req)
        else:
            # Unknown method – respond with error
            write_json({"id": req.get("id"), "error": {"code": -32601, "message": "Method not found"}})

if __name__ == "__main__":
    main()
