"""English rule -> JSON condition, via any OpenAI-compatible LLM. Verified and cached."""
import asyncio, json, os, re, time
import httpx
from engine import FEATURES

PROVIDERS = [(os.getenv(f"LLM{i}_BASE_URL"), os.getenv(f"LLM{i}_API_KEY"), m.strip())
    for i in ("", "2") for m in os.getenv(f"LLM{i}_MODEL", "").split(",")
    if m.strip() and os.getenv(f"LLM{i}_BASE_URL") and os.getenv(f"LLM{i}_API_KEY")]
CACHE: dict[str, dict] = {}
client = httpx.AsyncClient()

EVENT = """type amount account_id customer.id customer.segment customer.age_band customer.account_age_days
customer.last_active_days customer.avg_monthly_out customer.home_geo geo device_id rail memo
counterparty.account_id counterparty.bank counterparty.name counterparty.first_seen agent_id card_id
merchant.id merchant.category merchant.country entry_mode biller_category source source_country success
old_device_id new_device_id method beneficiary.account_id beneficiary.bank beneficiary.name ref_seq verdict""".split()
BUILTIN = {
 "account.balance": "spendable balance just before this event",
 "txn.hour": "hour of day in Dhaka 0-23",
 "txn.geo_is_home": "bool: event location equals home city",
 "txn.amount_pct_of_monthly_avg": "amount as percent of average monthly outgoing",
 "counterparty.is_new": "bool: payee never paid before",
 "counterparty.first_seen_days": "days since the customer first paid this payee",
 "counterparty.confirmed_fraud": "bool: analysts confirmed the payee as fraudster",
 "counterparty.mins_since_beneficiary_add": "minutes since this payee was added as beneficiary",
}
KNOWN = set(BUILTIN) | {"event." + e for e in EVENT} | {"f." + f for f in FEATURES}

def describe(name, d):
    kind, types, key, win, arg, flt, inc = d
    extra = {"dev_big_60m": "amount>=10000", "small_card_10m": "amount<=100",
             "out_new_sum_90m": "only to never-paid payees"}.get(name, "")
    if flt and any(w in name for w in ("fail",)): extra = "failed logins only"
    if name == "mins_since_login": extra = "successful logins only"
    return (f"f.{name}: {kind} {arg or ''} of {'/'.join(types)} sharing {key}"
            f"{f' in last {win} min' if win else ''} {extra}{' (includes current)' if inc else ''}")

SYSTEM = """You compile one bank fraud rule written in English into JSON. Output ONLY a JSON object:
{"when":COND,"then":{"decision":"APPROVE|HOLD|DECLINE","reason":"ACCOUNT_TAKEOVER|MULE_ACTIVITY|SOCIAL_ENGINEERING_SCAM|CARD_TESTING|DORMANT_REACTIVATION|NONE","freeze":bool},"stop":bool}
COND = {"fact":NAME,"op":OP,"value":V} | {"all":[COND]} | {"any":[COND]} | {"not":COND}
OP: eq neq gt gte lt lte in not_in contains_any is_missing
Translate LITERALLY, even if it looks like a mistake. Add nothing. Boundaries: "X or more/at least"=gte,
"X or less/no more than"=lte, "more than"=gt, "less than"=lt. "is not equal to / something other than"=neq.
"it is not the case that"=not. "is one of"=in, "is none of"=not_in (always arrays).
"contains any of these, ignoring case"=contains_any. "is missing or null"=is_missing.
Quoted text is copied exactly. Booleans are true/false; "the number 1" is 1; 'the string "7000"' is "7000".
Empty "all" -> {"all":[]}, empty "any" -> {"any":[]}.
"don't check any further rules"=stop true; "keep checking the rest"=stop false.
If a phrase matches NO keyword exactly (e.g. risk score, a window not listed), use fact "unknown".
Pick f.* only when counted types, shared key, window and filter all match.
Payees: customer.segment/age_band etc are event.customer.*; enum values are upper case (e.g. "RTGS", "ELDERLY", "60+").
KEYWORDS
""" + "\n".join([f"event.{e}" for e in EVENT] + [f"{k}: {v}" for k, v in BUILTIN.items()]
                + [describe(n, d) for n, d in FEATURES.items()])

OPS = set("eq neq gt gte lt lte in not_in contains_any is_missing".split())

def check_cond(c):
    if "all" in c or "any" in c: [check_cond(x) for x in c.get("all", c.get("any"))]
    elif "not" in c: check_cond(c["not"])
    else:
        assert c["op"] in OPS and isinstance(c["fact"], str)
        if c["fact"] not in KNOWN: c["fact"] = "unknown"

def parse(raw):
    r = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
    check_cond(r["when"])
    assert r["then"]["decision"] in ("APPROVE", "HOLD", "DECLINE") and isinstance(r["stop"], bool)
    r["then"].setdefault("freeze", False)
    r["then"].setdefault("reason", "NONE")
    return r

def missing_literals(text, rule):
    """Self-check: every number / quoted string in the English must survive compilation."""
    blob = json.dumps(rule, ensure_ascii=False)
    nums = re.findall(r"-?\d+", re.sub(r'"[^"]*"', "", text))
    have = set(re.findall(r"-?\d+", blob))
    return [n for n in nums if n not in have] + [q for q in re.findall(r'"([^"]*)"', text) if q not in blob]

async def ask(provider, messages, timeout):
    base, key, model = provider
    body = {"model": model, "messages": messages, "temperature": 0}
    if os.getenv("REASONING_EFFORT"): body["reasoning_effort"] = os.getenv("REASONING_EFFORT")
    r = await client.post(base.rstrip("/") + "/chat/completions", json=body,
                          headers={"Authorization": f"Bearer {key}"}, timeout=timeout)
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]

async def compile_text(text):
    if text in CACHE: return CACHE[text]
    deadline = time.monotonic() + 6.5
    msgs = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": text}]
    fallback = None
    for attempt in range(8):
        left = deadline - time.monotonic()
        if left < 0.8 or not PROVIDERS: break
        try:
            raw = await ask(PROVIDERS[attempt % len(PROVIDERS)], msgs, min(left, 4.5))
            rule = parse(raw)
            miss = missing_literals(text, rule)
            if not miss or fallback:
                CACHE[text] = rule
                return rule
            fallback = rule
            msgs += [{"role": "assistant", "content": raw}, {"role": "user", "content":
                     f"These literals from the text are absent: {miss}. Recheck and output corrected JSON only."}]
        except Exception as e:
            print("compile error:", repr(e), flush=True)
            await asyncio.sleep(0.3)
    if fallback: return fallback
    raise ValueError("COMPILATION_FAILED")

async def compile_ruleset(ruleset):
    live = [r for r in ruleset["rules"] if r["enabled"]]
    out = await asyncio.gather(*(compile_text(r["text"]) for r in live))
    return [{**c, "id": r["id"], "priority": r["priority"], "enabled": True} for r, c in zip(live, out)]
