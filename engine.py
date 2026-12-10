"""Pure, synchronous bank state + features + rule evaluation (no I/O)."""
import json, math, os, unicodedata
from datetime import datetime

OUT = ("TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY")
IN = ("SALARY_CREDIT", "REMITTANCE_IN")
RANK = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}
# "winning": reasons of rules whose decision equals the final one; "all": every matched rule
REASONS = os.getenv("REASONS", "winning")

def when(s): return datetime.fromisoformat(s)

def get(ev, path):
    for p in path.split("."):
        if not isinstance(ev, dict): return None
        ev = ev.get(p)
    return ev

# ---------- features: name -> (kind, types, key, window, arg, flt, include_current) ----------
def F(kind, types, key, win=None, arg=None, flt=None, inc=False):
    return (kind, types, key, win, arg, flt, inc)
ACC, CUS, CARD, DEV, CP = "account_id", "customer.id", "card_id", "device_id", "counterparty.account_id"
T, L, M, C = ("TRANSFER",), ("LOGIN",), ("MFS_CASHOUT",), ("CARD_TXN",)
failed = lambda e: e.get("success") is False
FEATURES = {
 "agents_90m": F("distinct", M, ACC, 90, "agent_id", inc=True),
 "bills_20m": F("count", ("BILL_PAY",), ACC, 20),
 "card_30m": F("count", C, CARD, 30),
 "card_cnt_5m": F("count", C, CARD, 5),
 "card_count_10m": F("count", C, CARD, 10),
 "card_txn_15m": F("count", C, CARD, 15),
 "card_max_120m": F("max", C, CARD, 120, "amount", inc=True),
 "card_max_30m": F("max", C, CARD, 30, "amount"),
 "cash_count_60m": F("count", M, CUS, 60),
 "cash_max_45m": F("max", M, ACC, 45, "amount"),
 "cashouts_10m": F("count", M, ACC, 10),
 "cp_senders_30m": F("distinct", T, CP, 30, "account_id", inc=True),
 "cust_amt_60m": F("sum", T + L, CUS, 60, "amount"),
 "dev_big_60m": F("count", T + M, DEV, 60, flt=lambda e: (e.get("amount") or 0) >= 10000),
 "dev_fail_30m": F("count", L, DEV, 30, flt=failed),
 "dev_people_60m": F("distinct", L + T, DEV, 60, "customer.id"),
 "devices_60m": F("distinct", L, CUS, 60, "device_id"),
 "failed_25m": F("count", L, CUS, 25, flt=failed),
 "last_memo": F("last", T, ACC, arg="memo"),
 "last_out_memo": F("last", T + M, ACC, arg="memo"),
 "last_reset_method": F("last", ("PASSWORD_RESET",), CUS, arg="method"),
 "new_device": F("last", ("DEVICE_CHANGE",), CUS, arg="new_device_id"),
 "mins_since_device_change": F("since", ("DEVICE_CHANGE",), CUS),
 "mins_since_fail": F("since", L, CUS, flt=failed),
 "mins_since_login": F("since", L, CUS, flt=lambda e: e.get("success") is True),
 "mins_since_out": F("since", OUT, ACC),
 "mins_since_reset": F("since", ("PASSWORD_RESET",), CUS),
 "mins_since_sim_swap": F("since", ("SIM_SWAP",), CUS),
 "out_cnt_60m": F("count", OUT, ACC, 60),
 "out_new_sum_90m": F("sum", T, ACC, 90, "amount", flt=lambda e: get(e, "counterparty.first_seen") is None),
 "out_sum_30m_inc": F("sum", OUT, ACC, 30, "amount", inc=True),
 "payers_60m": F("distinct", T, CP, 60, "account_id"),
 "senders_15m": F("distinct", T, CP, 15, "account_id", inc=True),
 "senders_to_cp_60m": F("distinct", T, CP, 60, "account_id", inc=True),
 "small_card_10m": F("count", C, CARD, 10, flt=lambda e: e.get("amount", 10**18) <= 100),
 "tr_max_60m": F("max", T, ACC, 60, "amount"),
}
for n in (20, 30, 45, 60): FEATURES[f"failed_logins_{n}m"] = F("count", L, CUS, n, flt=failed)
for n in (10, 15, 20, 25, 30): FEATURES[f"out_count_{n}m"] = F("count", OUT, ACC, n)
for n in (15, 30, 60, 90): FEATURES[f"out_sum_{n}m"] = F("sum", OUT, ACC, n, "amount")

def feature(name, ev, history):
    if name not in FEATURES: return None
    kind, types, key, win, arg, flt, inc = FEATURES[name]
    k = get(ev, key)
    if k is None: return None
    t = when(ev["ts"])
    ok = lambda e: e["type"] in types and get(e, key) == k and (flt is None or flt(e))
    rows = [e for e in history if ok(e) and (win is None or (t - when(e["ts"])).total_seconds() <= win * 60)]
    if inc and ok(ev): rows.append(ev)
    if kind == "count": return len(rows)
    if kind == "since":
        return int((t - when(rows[-1]["ts"])).total_seconds() // 60) if rows else None
    if kind == "last": return get(rows[-1], arg) if rows else None
    vals = [get(e, arg) for e in rows if get(e, arg) is not None]
    if kind == "sum": return sum(vals)
    if kind == "max": return max(vals) if vals else None
    return len({(type(v).__name__, v) for v in vals})

# ---------- operators ----------
def kind_of(v):
    if isinstance(v, bool): return "b"
    if isinstance(v, (int, float)): return "n"
    if isinstance(v, str): return "s"
    return None

def same(a, b): return kind_of(a) is not None and kind_of(a) == kind_of(b) and a == b
def norm(s): return unicodedata.normalize("NFC", s).lower()

def test(cond, fact):
    if "all" in cond: return all(test(c, fact) for c in cond["all"])
    if "any" in cond: return any(test(c, fact) for c in cond["any"])
    if "not" in cond: return not test(cond["not"], fact)
    x, op, v = fact(cond["fact"]), cond["op"], cond.get("value")
    if op == "is_missing": return x is None
    if x is None: return False
    if op in ("eq", "neq"):
        if kind_of(x) is None or kind_of(x) != kind_of(v): return False
        return (x == v) == (op == "eq")
    if op in ("gt", "gte", "lt", "lte"):
        if kind_of(x) != "n" or kind_of(v) != "n": return False
        return {"gt": x > v, "gte": x >= v, "lt": x < v, "lte": x <= v}[op]
    if not isinstance(v, list) or kind_of(x) is None: return False
    if op == "in": return any(same(x, i) for i in v)
    if op == "not_in": return not any(same(x, i) for i in v)
    if op == "contains_any":
        return isinstance(x, str) and any(isinstance(i, str) and norm(i) in norm(x) for i in v)
    return False

def leaves(c):
    if "all" in c or "any" in c:
        for x in c.get("all", c.get("any")): yield from leaves(x)
    elif "not" in c: yield from leaves(c["not"])
    else: yield c["fact"]

# ---------- one night ----------
class Night:
    def __init__(self, config):
        self.balance = {a["account_id"]: a["balance"] for a in config["accounts"]}
        self.capacity = config["hold_capacity_per_hour"]
        self.rules, self.default = [], config["rules"]["default"]
        self.history, self.events, self.decisions = [], {}, {}
        self.open_holds, self.frozen, self.fraud_payees, self.hold_used = {}, set(), set(), {}

    def set_rules(self, default, compiled):
        self.default = default
        self.rules = sorted(compiled, key=lambda r: (r["priority"], r["id"]))

    def fact_value(self, name, ev):
        if name.startswith("event."): return get(ev, name[6:])
        if name.startswith("f."): return feature(name[2:], ev, self.history)
        out = ev["type"] in OUT
        cp = ev.get("counterparty") if ev["type"] == "TRANSFER" else None
        if name == "account.balance": return self.balance[ev["account_id"]] if out else None
        if name == "txn.hour": return when(ev["ts"]).hour if out else None
        if name == "txn.geo_is_home":
            return ev["geo"] == ev["customer"]["home_geo"] if out and "geo" in ev else None
        if name == "txn.amount_pct_of_monthly_avg":
            return ev["amount"] * 100 // max(1, ev["customer"]["avg_monthly_out"]) if out else None
        if cp is None: return None
        if name == "counterparty.is_new": return cp["first_seen"] is None
        if name == "counterparty.first_seen_days":
            if cp["first_seen"] is None: return None
            return (when(ev["ts"]).date() - datetime.fromisoformat(cp["first_seen"]).date()).days
        if name == "counterparty.confirmed_fraud": return cp["account_id"] in self.fraud_payees
        if name == "counterparty.mins_since_beneficiary_add":
            for e in reversed(self.history):
                if (e["type"] == "BENEFICIARY_ADD" and e["customer"]["id"] == ev["customer"]["id"]
                        and e["beneficiary"]["account_id"] == cp["account_id"]):
                    return int((when(ev["ts"]) - when(e["ts"])).total_seconds() // 60)
        return None

    def process(self, seq, ev):
        """ev is validated and in seq order. Returns the response body."""
        t = ev["type"]
        if t in OUT or t in IN:
            res = self.money(seq, ev)
        else:
            res = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
            if t == "ANALYST_VERDICT": self.verdict(ev)
        self.history.append(ev)
        self.events[seq] = ev
        return res

    def verdict(self, ev):
        ref = ev["ref_seq"]
        target = self.events.get(ref)
        if target is None: return
        hold = self.open_holds.pop(ref, None)
        if hold:
            src, amount, dst = hold
            if ev["verdict"] == "FRAUD": self.balance[src] += amount
            elif dst: self.balance[dst] += amount
        if ev["verdict"] == "FRAUD" and target["type"] == "TRANSFER":
            self.fraud_payees.add(target["counterparty"]["account_id"])

    def money(self, seq, ev):
        acc, amt = ev["account_id"], ev["amount"]
        res = {"decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
        def done(why):
            res["balance_after"] = self.balance[acc]
            res["explanation"] = why
            return res
        if ev["type"] in IN:
            self.balance[acc] += amt
            return done("Incoming money is credited without rules.")
        if acc in self.frozen:
            res.update(decision="DECLINE", reason_codes=["ACCOUNT_FROZEN"])
            return done("The account is frozen.")
        if self.balance[acc] < amt:
            res.update(decision="DECLINE", reason_codes=["INSUFFICIENT_FUNDS"])
            return done("Available balance is lower than the amount.")

        cache = {}
        def fact(name):
            if name not in cache: cache[name] = self.fact_value(name, ev)
            return cache[name]
        live = [r for r in self.rules if r["enabled"]]
        facts = {}
        for r in live:
            for n in leaves(r["when"]):
                if n.startswith(("f.", "txn.", "counterparty.", "account.")): facts[n] = fact(n)
        matched = []
        for r in live:
            if test(r["when"], fact):
                matched.append(r)
                if r["stop"]: break
        if matched:
            decision = max((r["then"]["decision"] for r in matched), key=RANK.get)
            pool = matched if REASONS == "all" else [r for r in matched if r["then"]["decision"] == decision]
            reasons = list(dict.fromkeys(r["then"]["reason"] for r in pool if r["then"]["reason"] != "NONE"))
        else:
            decision = self.default["decision"]
            reasons = [self.default["reason"]]
        reasons = reasons or ["NONE"]
        hour = ev["ts"][:13]
        if decision == "HOLD" and self.hold_used.get(hour, 0) >= self.capacity:
            decision, reasons = "APPROVE", ["HOLD_CAPACITY_EXCEEDED"]
        if decision == "DECLINE" and any(r["then"]["decision"] == "DECLINE" and r["then"].get("freeze") for r in matched):
            self.frozen.add(acc)
            res["actions"] = [{"type": "FREEZE", "account_id": acc}]
        dst = ev["counterparty"]["account_id"] if ev["type"] == "TRANSFER" and ev["rail"] == "INTERNAL" else None
        if decision != "DECLINE":
            self.balance[acc] -= amt
        if decision == "APPROVE" and dst:
            self.balance[dst] += amt
        if decision == "HOLD":
            self.hold_used[hour] = self.hold_used.get(hour, 0) + 1
            self.open_holds[seq] = (acc, amt, dst)
        ids = [r["id"] for r in matched]
        res.update(decision=decision, reason_codes=reasons, matched_rules=ids, facts=facts)
        return done(f"{decision}; matched rules: {ids or 'none (default)'}; facts: {json.dumps(facts, ensure_ascii=False)}")
