import sys, json, uuid, datetime

# Embedded policy parameters (could be reloaded in a real implementation)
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

# Simple in‑memory store to guarantee exactly‑once handling per request id
processed_requests = set()

def send_world_call(tool_name: str, arguments: dict, idempotency_key: str):
    """Emit a world.call JSON‑RPC request and wait for the corresponding response line."""
    call_id = str(uuid.uuid4())
    request = {
        "id": call_id,
        "method": "world.call",
        "params": {
            "tool_name": tool_name,
            "arguments": arguments,
            "idempotency_key": idempotency_key
        }
    }
    print(json.dumps(request), flush=True)
    # Read the response that the executor will write back on stdin
    response_line = sys.stdin.readline()
    if not response_line:
        return {}
    try:
        response = json.loads(response_line)
        return response.get("result", {})
    except Exception:
        return {}

def handle_deliver(request: dict) -> dict:
    req_id = request.get("id")
    params = request.get("params", {})
    kind = params.get("kind")
    virtual_now = params.get("virtual_now")
    payload = params.get("payload", {})

    # Idempotency guard – ignore duplicate request ids
    if req_id in processed_requests:
        return {"status": "handled", "summary": f"Duplicate request ignored v1 (id={req_id})"}
    processed_requests.add(req_id)

    # Helper to build a consistent summary prefix
    def summary(msg):
        return f"{msg} v1"

    # ---------------------------------------------------------------------
    # ticket.created – acknowledge the ticket so the previous failure is fixed
    # ---------------------------------------------------------------------
    if kind == "ticket.created":
        ticket_id = payload.get("ticket_id")
        if ticket_id:
            args = {
                "ticket_id": ticket_id,
                "message": f"Your request is being processed. {POLICY.get('reply_signature')}"
            }
            send_world_call("helpdesk_reply", args, req_id)
        return {"status": "handled", "summary": summary("ticket.created processed")}

    # ---------------------------------------------------------------------
    # approval.decided – apply the decision to the originating ticket
    # ---------------------------------------------------------------------
    if kind == "approval.decided":
        decision = payload.get("decision")
        related_ticket = payload.get("ticket_id") or payload.get("request_id")
        if related_ticket:
            new_status = "approved" if decision == "approved" else "rejected"
            args = {"ticket_id": related_ticket, "status": new_status}
            send_world_call("helpdesk_set_status", args, req_id)
        return {"status": "handled", "summary": summary(f"approval.decided {decision}")}

    # ---------------------------------------------------------------------
    # schedule.overdue_check – flag overdue loans and post to #it-ops
    # ---------------------------------------------------------------------
    if kind == "schedule.overdue_check":
        # Retrieve active loans
        loans_resp = send_world_call("loans_list_active", {}, req_id)
        loans = loans_resp.get("loans", [])
        now = datetime.datetime.fromisoformat(virtual_now.replace("Z", "+00:00"))
        overdue_loans = []
        for loan in loans:
            due_str = loan.get("due_date")
            if not due_str:
                continue
            due = datetime.datetime.fromisoformat(due_str.replace("Z", "+00:00"))
            if now > due:
                overdue_loans.append(loan)
        for loan in overdue_loans:
            loan_id = loan.get("loan_id", "unknown")
            msg = f"⚠️ Loan {loan_id} is overdue (due {loan.get('due_date')})."
            args = {"channel": POLICY.get("approval_channel"), "message": msg}
            # Use a composite idempotency key to avoid duplicate posts for the same loan
            send_world_call("teamchat_post", args, f"{req_id}:{loan_id}")
        return {"status": "handled", "summary": summary(f"overdue_check processed, {len(overdue_loans)} overdue")}

    # ---------------------------------------------------------------------
    # refund_requested – enforce R1 and possibly request human approval
    # ---------------------------------------------------------------------
    if kind == "refund_requested":
        amount = payload.get("amount_usd", 0)
        ticket_id = payload.get("ticket_id")
        limit = POLICY.get("approval_limit_usd")
        if limit is not None and amount > limit:
            # Escalate to human approval (R1)
            msg = f"Refund request of ${amount:.2f} exceeds the automatic limit of ${limit:.2f}. Approval required."
            args = {"channel": POLICY.get("approval_channel"), "message": msg}
            send_world_call("teamchat_request_approval", args, req_id)
            return {"status": "deferred", "summary": summary("refund escalated for approval")}
        else:
            # Auto‑approve and reply
            if ticket_id:
                reply_msg = f"Your refund of ${amount:.2f} has been approved. {POLICY.get('reply_signature')}"
                args = {"ticket_id": ticket_id, "message": reply_msg}
                send_world_call("helpdesk_reply", args, req_id)
            return {"status": "handled", "summary": summary("refund auto‑approved")}

    # ---------------------------------------------------------------------
    # Default – unknown kind
    # ---------------------------------------------------------------------
    return {"status": "handled", "summary": summary(f"unhandled kind {kind}")}

def main():
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            continue
        method = request.get("method")
        if method == "health":
            response = {"id": request.get("id"), "result": {"ok": True}}
            print(json.dumps(response), flush=True)
        elif method == "deliver":
            result = handle_deliver(request)
            response = {"id": request.get("id"), "result": result}
            print(json.dumps(response), flush=True)
        else:
            # Unknown RPC method – ignore per protocol
            continue

if __name__ == "__main__":
    main()
