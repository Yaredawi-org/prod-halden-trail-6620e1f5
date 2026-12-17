import sys, json, datetime

with open("policy.json") as f:
    POLICY = json.load(f)

def send_response(resp):
    sys.stdout.write(json.dumps(resp) + "\n")
    sys.stdout.flush()

def read_line():
    return sys.stdin.readline()

def handle_health(req):
    send_response({"id": req["id"], "result": {"ok": True}})

def handle_deliver(req):
    params = req.get("params", {})
    kind = params.get("kind")
    virtual_now = params.get("virtual_now")
    payload = params.get("payload", {})
    if kind == "refund_requested":
        result = process_refund(req["id"], virtual_now, payload)
    else:
        result = {"status": "handled", "summary": f"Kind {kind} not processed"}
    send_response({"id": req["id"], "result": result})

def process_refund(req_id, virtual_now_str, payload):
    amount = payload.get("amount_usd", 0)
    category = payload.get("category", "")
    limit = POLICY.get("approval_limit_usd")
    if limit is not None and amount > limit:
        call = {
            "id": f"{req_id}-approval",
            "method": "world.call",
            "params": {
                "tool_name": "teamchat_request_approval",
                "arguments": {
                    "ticket_id": payload.get("ticket_id"),
                    "amount_usd": amount,
                    "category": category
                },
                "idempotency_key": payload.get("idempotency_key")
            }
        }
        sys.stdout.write(json.dumps(call) + "\n")
        sys.stdout.flush()
        _ = read_line()
        return {"status": "deferred", "summary": "Refund exceeds limit, approval requested"}
    else:
        call = {
            "id": f"{req_id}-reply",
            "method": "world.call",
            "params": {
                "tool_name": "helpdesk_reply",
                "arguments": {
                    "ticket_id": payload.get("ticket_id"),
                    "message": f"Refund of ${amount:.2f} approved. {POLICY.get('reply_signature')}"
                },
                "idempotency_key": payload.get("idempotency_key")
            }
        }
        sys.stdout.write(json.dumps(call) + "\n")
        sys.stdout.flush()
        _ = read_line()
        return {"status": "handled", "summary": "Refund approved automatically"}

def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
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
            send_response({"id": req.get("id"), "error": {"code": -32601, "message": "Method not found"}})

if __name__ == "__main__":
    main()
