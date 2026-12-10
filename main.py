"""HTTP layer: validation, idempotency, per-night ordering. Run with ONE worker."""
import asyncio, json, re, time
from datetime import datetime
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import compiler
from engine import Night, OUT, IN

app = FastAPI()
SESSIONS = {}

class Bad(Exception):
    pass

# ---------- validation ----------
def S(v): return isinstance(v, str)
def I(v): return type(v) is int
def NN(v): return type(v) is int and v >= 0
def B(v): return type(v) is bool
def O(v): return isinstance(v, dict)
def E(*a): return lambda v: isinstance(v, str) and v in a
def TS(v):
    if not (S(v) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+06:00", v)): return False
    try: datetime.fromisoformat(v); return True
    except ValueError: return False
def DATE(v):
    if v is None: return True
    try: return bool(re.fullmatch(r"\d{4}-\d\d-\d\d", v)) and bool(datetime.fromisoformat(v))
    except (ValueError, TypeError): return False

CUSTOMER = {"id": S, "segment": E("STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"),
            "age_band": E("18-25", "26-35", "36-45", "46-59", "60+"), "account_age_days": NN,
            "last_active_days": NN, "avg_monthly_out": NN, "home_geo": S}
MONEY = {"customer": CUSTOMER, "account_id": S, "amount": lambda v: I(v) and v > 0}
SCHEMA = {
 "ANALYST_VERDICT": {"ref_seq": I, "verdict": E("FRAUD", "LEGIT")},
 "BENEFICIARY_ADD": {"customer": CUSTOMER, "beneficiary": {"account_id": S, "bank": S, "name": S}},
 "BILL_PAY": {**MONEY, "biller_category": S},
 "CARD_TXN": {**MONEY, "card_id": S, "merchant": {"id": S, "category": S, "country": S}, "entry_mode": E("ONLINE", "POS")},
 "DEVICE_CHANGE": {"customer": CUSTOMER, "old_device_id": S, "new_device_id": S},
 "LOGIN": {"customer": CUSTOMER, "device_id": S, "geo": S, "success": B},
 "MFS_CASHOUT": {**MONEY, "agent_id": S, "geo": S},
 "PASSWORD_RESET": {"customer": CUSTOMER, "device_id": S, "method": S},
 "REMITTANCE_IN": {**MONEY, "source_country": S},
 "SALARY_CREDIT": {**MONEY, "source": S},
 "RULES_UPDATE": {"rules": O},
 "SESSION_START": {"config": {"night_start": TS, "night_end": TS, "hold_capacity_per_hour": NN,
                              "gap_timeout_ms": NN, "accounts": lambda v: isinstance(v, list), "rules": O}},
 "SESSION_END": {},
 "SIM_SWAP": {"customer": CUSTOMER},
 "TRANSFER": {**MONEY, "rail": E("NPSB", "BEFTN", "RTGS", "INTERNAL"), "device_id": S, "geo": S,
              "counterparty": {"account_id": S, "bank": S, "name": S, "first_seen": DATE}},
}

def check(obj, schema):
    for k, rule in schema.items():
        if k not in obj or (obj[k] is None and rule is not DATE): raise Bad("MISSING_FIELD")
        if isinstance(rule, dict):
            if not O(obj[k]): raise Bad("INVALID_FIELD")
            check(obj[k], rule)
        elif not rule(obj[k]): raise Bad("INVALID_FIELD")

def validate(ev):
    check(ev, {"session_id": S, "seq": lambda v: I(v) and v >= 1, "type": S, "ts": TS, "received_at": TS})
    if ev["type"] not in SCHEMA: raise Bad("UNKNOWN_TYPE")
    check(ev, SCHEMA[ev["type"]])
    if ev.get("memo") is not None and not S(ev["memo"]): raise Bad("INVALID_FIELD")

def error(status, code): return status, {"error": code}

# ---------- ordering ----------
class Session:
    def __init__(self, night, gap_ms):
        self.night, self.gap = night, gap_ms / 1000
        self.next, self.done, self.pending = 1, {}, {}
        self.lock, self.timer = asyncio.Lock(), None

    async def drain(self):
        async with self.lock:
            while self.next in self.pending:
                seq = self.next
                item = self.pending[seq]
                try:
                    item["result"] = await self.apply(seq, item)
                except Exception as e:
                    print("apply error", repr(e), flush=True)
                    item["result"] = (500, {"error": "INTERNAL"})
                self.done[seq] = (item["key"], item["result"])
                del self.pending[seq]
                self.next += 1
                item["event"].set()
        self.arm()

    async def apply(self, seq, item):
        ev, task = item["ev"], item["task"]
        compiled, failed = None, False
        if task:
            try: compiled = await task
            except Exception: failed = True
        if compiled is not None:
            ruleset = ev["rules"] if ev["type"] == "RULES_UPDATE" else ev["config"]["rules"]
            self.night.set_rules(ruleset["default"], compiled)
        body = self.night.process(seq, ev)
        return error(422, "COMPILATION_FAILED") if failed else (200, body)

    def arm(self):
        """Give up on a missing seq once the oldest waiting event has waited gap_timeout."""
        if self.timer: self.timer.cancel(); self.timer = None
        if not self.pending or self.next in self.pending: return
        delay = min(i["at"] for i in self.pending.values()) + self.gap - time.monotonic()
        self.timer = asyncio.get_running_loop().call_later(max(0, delay), self.give_up)

    def give_up(self):
        self.timer = None
        if self.pending and self.next not in self.pending and not self.lock.locked():
            self.next = min(self.pending)
        asyncio.get_running_loop().create_task(self.drain())

async def decide(ev):
    try: validate(ev)
    except Bad as b: return error(400, str(b))
    sid, seq, t = ev["session_id"], ev["seq"], ev["type"]
    key = json.dumps({k: v for k, v in ev.items() if k != "received_at"}, sort_keys=True)
    s = SESSIONS.get(sid)
    if s is None:
        if t != "SESSION_START": return error(400, "UNKNOWN_SESSION")
        s = SESSIONS[sid] = Session(Night(ev["config"]), ev["config"]["gap_timeout_ms"])
    if t in OUT or t in IN:
        accounts = s.night.balance
        if ev["account_id"] not in accounts or (t == "TRANSFER" and ev["rail"] == "INTERNAL"
                and ev["counterparty"]["account_id"] not in accounts):
            return error(400, "UNKNOWN_ACCOUNT")
    if seq in s.done:
        old_key, result = s.done[seq]
        return result if old_key == key else error(409, "PAYLOAD_MISMATCH")
    if seq in s.pending:
        item = s.pending[seq]
        if item["key"] != key: return error(409, "PAYLOAD_MISMATCH")
    else:
        if seq < s.next: return error(409, "STALE_SEQ")
        ruleset = ev["rules"] if t == "RULES_UPDATE" else ev["config"]["rules"] if t == "SESSION_START" else None
        # compile starts on arrival, so it is usually finished by the time its turn comes
        task = asyncio.create_task(compiler.compile_ruleset(ruleset)) if ruleset else None
        item = s.pending[seq] = {"ev": ev, "key": key, "task": task, "event": asyncio.Event(), "at": time.monotonic()}
        asyncio.create_task(s.drain())
    await item["event"].wait()
    return item["result"]

@app.get("/health")
async def health():
    return {"status": "ok"}

@app.post("/decide")
async def decide_route(request: Request):
    try:
        ev = json.loads(await request.body())
        assert isinstance(ev, dict)
    except Exception:
        return JSONResponse({"error": "MALFORMED_JSON"}, 400)
    status, body = await decide(ev)
    return JSONResponse(body, status)
