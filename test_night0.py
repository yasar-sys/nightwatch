"""Replays Night 0 (including the out-of-order wave). --stub skips the LLM."""
import asyncio, json, sys
import compiler, main

A = lambda f, op, v: {"fact": f, "op": op, "value": v}
ATO2 = {"when": {"all": [A("f.mins_since_sim_swap", "lte", 60), A("counterparty.is_new", "eq", True),
        {"any": [A("event.amount", "gte", 50000), A("f.out_count_10m", "gte", 1)]}]},
        "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True}, "stop": True}
ATO3 = {"when": {"all": [A("f.failed_logins_45m", "gte", 2), A("f.mins_since_sim_swap", "lte", 60)]},
        "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False}, "stop": False}

async def stub(text):
    return ATO3 if "failed to log in" in text else ATO2

async def run():
    if "--stub" in sys.argv: compiler.compile_text = stub
    night = json.load(open(sys.argv[1]))
    ds, results, i = night["deliveries"], [], 0
    while i < len(ds):
        group = [ds[i]]
        while ds[i]["wave"] != "seq" and i + 1 < len(ds) and ds[i + 1]["wave"] == ds[i]["wave"]:
            i += 1; group.append(ds[i])
        i += 1
        if len(group) > 1: group.reverse()  # deliver 4 before 3
        got = await asyncio.gather(*(main.decide(d["event"]) for d in group))
        results += list(zip(group, got))
    bad = 0
    for d, (status, body) in results:
        exp = {k: v for k, v in d["body"].items() if k != "explanation"}
        act = {k: v for k, v in body.items() if k != "explanation"}
        ok = status == d["status"] and exp == act
        bad += not ok
        print("PASS" if ok else f"FAIL expected {exp}\n     got {status} {act}", "seq", d["event"]["seq"])
    # duplicate must return the same answer
    again = await main.decide(ds[-2]["event"])
    print("duplicate:", "PASS" if again[1]["decision"] == "HOLD" else "FAIL")
    print("failures:", bad)

asyncio.run(run())
