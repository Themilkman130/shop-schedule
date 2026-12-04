"""Turn a ShopMonkey snapshot plus a board snapshot into a list of board writes.

Pure functions only: no network, no clock (callers pass `now`), so the whole
mapping is covered by tests.

Board documents the sync owns carry source="shopmonkey". It never touches
other documents except: sample rows (deleted once live data arrives),
pencilled jobs (deleted when a matching ShopMonkey appointment shows up) and
the sample tech list in config/shop (replaced once).
"""
from __future__ import annotations

import re
from datetime import datetime
from zoneinfo import ZoneInfo

SOURCE = "shopmonkey"
# Fields only people change on the board. The sync never writes them.
BOARD_FIELDS = ("spot", "note", "schedOrder", "hoursLeft")


def norm(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


def user_label(u: dict) -> str:
    first, last = norm(u.get("firstName")), norm(u.get("lastName"))
    return f"{first} {last[:1]}." if last else first


def r2(x: float) -> float:
    return round(x + 1e-9, 2)


def parse_ts(s):
    if not s:
        return None
    return datetime.fromisoformat(str(s).replace("Z", "+00:00"))


def local_day(ts, tz: ZoneInfo):
    t = parse_ts(ts)
    return t.astimezone(tz).date() if t else None


# ---------------------------------------------------------------- parts

PART_KEY = re.compile(r"status|order|receiv|fulfil|arriv|stock|quantity|qty", re.I)
PART_IN = re.compile(r"receiv|fulfil|arriv|in.?stock|on.?hand|picked|install|complete|here", re.I)
PART_WAIT = re.compile(r"order|pending|back.?order|request|need|transit|ship|quote", re.I)


def _parts(services: list[dict]):
    for s in services or []:
        if s.get("deferredDate") or s.get("recommended") or s.get("hidden"):
            continue
        for part in s.get("parts") or []:
            if isinstance(part, dict):
                yield part


def part_state(part: dict) -> str:
    """"in", "waiting" or "unknown" for one part line, from whatever status fields ShopMonkey sends."""
    qty = None
    for k, v in part.items():
        if re.fullmatch(r"quantity|qty", k, re.I) and isinstance(v, (int, float)):
            qty = v
    for k, v in part.items():  # counts like fulfilledQuantity / receivedQuantity
        if isinstance(v, (int, float)) and not isinstance(v, bool) and PART_IN.search(k) and qty:
            return "in" if v >= qty else "waiting"
    for k, v in part.items():  # flags like received / fulfilled / ordered
        if isinstance(v, bool) and PART_IN.search(k):
            return "in" if v else "waiting"
    for k, v in part.items():  # status words
        if isinstance(v, str) and re.search(r"status|state", k, re.I) and v.strip():
            if PART_IN.search(v):
                return "in"
            if PART_WAIT.search(v):
                return "waiting"
    return "unknown"


def parts_summary(services: list[dict]) -> dict:
    states = [part_state(p) for p in _parts(services)]
    return {"partsTotal": len(states), "partsIn": states.count("in"), "partsWaiting": states.count("waiting")}


def _active_services(services: list[dict]):
    for s in services or []:
        if not (s.get("deferredDate") or s.get("recommended") or s.get("hidden")):
            yield s


def is_authorized(service: dict) -> bool:
    return service.get("authorizationStatus") == "Authorized"


def service_summary(services: list[dict]) -> dict:
    """Per-service approval and parts, plus parts counts for authorized services only.

    The approvals board calls a job ready for repairs when every authorized
    service has all of its parts in.
    """
    rows, a_tot, a_in, a_wait, n_auth = [], 0, 0, 0, 0
    for s in _active_services(services):
        states = [part_state(p) for p in s.get("parts") or [] if isinstance(p, dict)]
        auth = is_authorized(s)
        hours = sum(float(l.get("hours") or 0) for l in s.get("labors") or [])
        left = sum(float(l.get("hours") or 0) for l in s.get("labors") or [] if not l.get("completed"))
        rows.append({"name": norm(s.get("name"))[:40], "auth": auth,
                     "partsTotal": len(states), "partsIn": states.count("in"),
                     "hours": r2(hours), "hoursLeft": r2(left)})
        if auth:
            n_auth += 1
            a_tot += len(states)
            a_in += states.count("in")
            a_wait += states.count("waiting")
    return {"services": rows, "servicesAuth": n_auth, "authPartsTotal": a_tot,
            "authPartsIn": a_in, "authPartsWaiting": a_wait}


def auth_values(services_by_order: dict) -> list[str]:
    """Every authorizationStatus value seen on services, for checking."""
    seen = {str(s.get("authorizationStatus")) for svcs in services_by_order.values() for s in svcs or []}
    return sorted(seen)


def part_fields(services_by_order: dict) -> dict:
    """Status-like fields on part lines and the values seen (no part names), for checking what ShopMonkey sends."""
    out: dict[str, set] = {}
    for svcs in services_by_order.values():
        for p in _parts(svcs):
            for k, v in p.items():
                if PART_KEY.search(k):
                    vals = out.setdefault(f"{k}:{type(v).__name__}", set())
                    if isinstance(v, (str, bool)) and len(vals) < 12:
                        vals.add(str(v)[:40])
    return {k: sorted(v) for k, v in sorted(out.items())}


# ---------------------------------------------------------------- labor

def _labor_lines(services: list[dict]):
    """(service index, line index, service, line) for work happening on this visit.

    Deferred or recommended services are skipped: that work isn't happening on
    this visit. Lines with no hours are skipped too.
    """
    for si, s in enumerate(services or []):
        if s.get("deferredDate") or s.get("recommended") or s.get("hidden"):
            continue
        for li, line in enumerate(s.get("labors") or []):
            if float(line.get("hours") or 0) > 0:
                yield si, li, s, line


def labor_summary(services: list[dict], tech_for: dict[str, str], fallback: str = "",
                  work_done: bool = False) -> dict:
    """Hours not yet done, split per board tech and authorized / not.

    A line with no tech goes to `fallback` (the order's only assigned tech, if
    it has exactly one). Labor for anyone not on the board's tech list is
    unassigned. `work_done` (the order is in a work-done status such as
    Completed / File Review) counts every line as done, even ones nobody ticked.
    """
    techs: dict[str, dict] = {}
    left = auth = un = un_auth = done = 0.0
    for _, _, s, line in _labor_lines(services):
        is_auth = is_authorized(s)
        h = float(line.get("hours") or 0)
        if work_done or line.get("completed"):
            done += h
            continue
        left += h
        auth += h if is_auth else 0
        tid = line.get("technicianId")
        name = tech_for.get(tid) if tid else fallback
        if name:
            t = techs.setdefault(name, {"left": 0.0, "auth": 0.0})
            t["left"] += h
            t["auth"] += h if is_auth else 0
        else:
            un += h
            un_auth += h if is_auth else 0
    return {
        "smHoursLeft": r2(left),
        "smHoursDone": r2(done),
        "smAuthHoursLeft": r2(auth),
        "techHours": {k: {"left": r2(v["left"]), "auth": r2(v["auth"])} for k, v in sorted(techs.items())},
        "unassignedHours": r2(un),
        "unassignedAuthHours": r2(un_auth),
    }


def done_lines(order_id: str, services: list[dict], tech_for: dict[str, str], fallback: str = "",
               work_done: bool = False) -> dict[str, list]:
    """Every labor line on the order that is done: {line key: [tech or "", hours]}.

    The key is ShopMonkey's labor id when there is one. `work_done` counts every
    line, as in labor_summary.
    """
    out = {}
    for si, li, _, line in _labor_lines(services):
        if not (work_done or line.get("completed")):
            continue
        tid = line.get("technicianId")
        name = (tech_for.get(tid) if tid else fallback) or ""
        out[str(line.get("id") or f"{order_id}:{si}:{li}")] = [name, r2(float(line.get("hours") or 0))]
    return out


ADVISOR_KEY = re.compile(r"writer|advisor", re.I)


def order_advisor(order: dict | None, user_names: dict[str, str]) -> str:
    """The order's service advisor ("Kim S."), from ShopMonkey's service writer id field."""
    for k, v in (order or {}).items():
        if ADVISOR_KEY.search(k) and isinstance(v, str) and v in user_names:
            return user_names[v]
    return ""


def advisor_fields(orders: list[dict]) -> list[str]:
    """Names of order fields that look like a service advisor, for checking what ShopMonkey sends."""
    return sorted({k for o in orders for k in o if ADVISOR_KEY.search(k)})


def order_techs(order: dict, tech_for: dict[str, str]) -> list[str]:
    return [tech_for[i] for i in order.get("assignedTechnicianIds") or [] if i in tech_for]


def sole_tech(order: dict | None, tech_for: dict[str, str]) -> str:
    """The order's tech when exactly one person is assigned and they're on the board."""
    ids = (order or {}).get("assignedTechnicianIds") or []
    return tech_for.get(ids[0], "") if len(ids) == 1 else ""


def primary_tech(summary: dict, order_tech_names: list[str]) -> str:
    """The tech with the most hours left, else the first assigned on the order."""
    th = summary["techHours"]
    if th:
        return max(th, key=lambda k: (th[k]["left"], k))
    return order_tech_names[0] if order_tech_names else ""


def customer_label(c: dict | None, fallback: str = "") -> str:
    if not c:
        return norm(fallback)
    return norm(c.get("companyName")) or norm(c.get("lastName")) or norm(c.get("firstName")) or norm(fallback)


TAG_KEY = re.compile(r"tag|label", re.I)


def order_tags(o: dict | None) -> list[dict]:
    """Tags (ShopMonkey also calls them labels) on an order, as [{"name", "color"}].

    Reads any list field whose name mentions tag or label. Items may be plain
    strings or objects with a name and maybe a color.
    """
    out, seen = [], set()
    for k, v in (o or {}).items():
        if not TAG_KEY.search(k) or not isinstance(v, list):
            continue
        for item in v:
            if isinstance(item, dict):
                name = norm(item.get("name") or item.get("label") or item.get("title") or item.get("text"))
                color = norm(item.get("color") or item.get("colorHex") or item.get("hexColor"))
            else:
                name, color = norm(item), ""
            if name and name.lower() not in seen:
                seen.add(name.lower())
                out.append({"name": name, "color": color})
    return out


def tag_fields(orders: list[dict]) -> list[str]:
    """Names of order fields that look like tags, with their value type, for checking what ShopMonkey sends."""
    found = set()
    for o in orders:
        for k, v in o.items():
            if TAG_KEY.search(k):
                found.add(f"{k}:{type(v).__name__}")
    return sorted(found)


def vehicle_fields(v: dict | None) -> dict:
    v = v or {}
    return {
        "year": str(v.get("year") or ""),
        "make": norm(v.get("make")),
        "model": norm(v.get("model")),
        "color": norm(v.get("color")),
    }


# ---------------------------------------------------------------- desired state

def desired_state(sm: dict, cfg: dict) -> dict:
    tz = ZoneInfo(cfg["timezone"])
    status_name = {s["id"]: s["name"] for s in sm["statuses"]}
    wanted_techs = {norm(t).lower(): t for t in cfg["techs"]}
    tech_for = {}
    for u in sm["users"]:
        label = user_label(u)
        if label.lower() in wanted_techs:
            tech_for[u["id"]] = wanted_techs[label.lower()]
    user_names = {u["id"]: user_label(u) for u in sm["users"]}
    vehicles = {v["id"]: v for v in sm["vehicles"]}
    customers = {c["id"]: c for c in sm["customers"]}
    in_shop = set(cfg["in_shop_statuses"])
    upcoming = set(cfg["upcoming_statuses"])
    work_done = set(cfg.get("work_done_statuses") or [])
    done: dict[str, list] = {}  # every done labor line the snapshot holds, for the daily tally

    # When each order's car was booked to arrive (latest live appointment), so the lobby
    # board can list today's drop-offs after they turn into cars in the shop.
    booked: dict[str, str] = {}
    for a in sm["appointments"]:
        oid, start = a.get("orderId"), a.get("startDate")
        if oid and start and not a.get("cancellationNote"):
            if oid not in booked or parse_ts(start) > parse_ts(booked[oid]):
                booked[oid] = start

    out_v: dict[str, dict] = {}
    for o in sm["orders"]:
        stage = status_name.get(o.get("workflowStatusId"))
        if stage not in in_shop or o.get("archived") or o.get("deleted"):
            continue
        svcs, fb, wd = sm["services"].get(o["id"], []), sole_tech(o, tech_for), stage in work_done
        lab = labor_summary(svcs, tech_for, fb, wd)
        done.update(done_lines(o["id"], svcs, tech_for, fb, wd))
        names = order_techs(o, tech_for)
        out_v[f"sm-o-{o['id']}"] = {
            "source": SOURCE,
            "smOrderId": o["id"],
            "ro": str(o.get("number") or ""),
            **vehicle_fields(vehicles.get(o.get("vehicleId"))),
            "customer": customer_label(customers.get(o.get("customerId")), o.get("generatedCustomerName")),
            "service": norm(o.get("name") or o.get("complaint"))[:80],
            "stage": stage,
            "stageSince": o.get("workflowStatusDate") or o.get("updatedDate"),
            "promised": o.get("dueDate"),
            "tech": primary_tech(lab, names),
            "orderTechs": names,
            "authorized": bool(o.get("authorized")),
            "apptStart": booked.get(o["id"]),
            "tags": order_tags(o),
            "advisor": order_advisor(o, user_names),
            **lab,
            **parts_summary(svcs),
            **service_summary(svcs),
        }

    out_a: dict[str, dict] = {}
    pool: list[dict] = []  # every non-cancelled appointment, for matching pencilled jobs
    for a in sm["appointments"]:
        o = a.get("order") or None
        if not a.get("cancellationNote"):
            pool.append({"id": a["id"], "start": a.get("startDate"), "customer": customer_label(a.get("customer"))})
        if o:
            if o.get("archived") or o.get("deleted"):
                continue
            stage = status_name.get(o.get("workflowStatusId"))
            if stage not in upcoming:
                continue  # already in the shop (counted as a vehicle) or past it
        if a.get("cancellationNote"):
            continue
        lab = labor_summary(sm["services"].get(a.get("orderId") or "", []), tech_for, sole_tech(o, tech_for)) if o else labor_summary([], {})
        if o:
            done.update(done_lines(a["orderId"], sm["services"].get(a["orderId"], []), tech_for, sole_tech(o, tech_for)))
        names = order_techs(o, tech_for) if o else []
        v = a.get("vehicle") or {}
        vf = vehicle_fields(v)
        out_a[f"sm-a-{a['id']}"] = {
            "source": SOURCE,
            "smAppointmentId": a["id"],
            "smOrderId": a.get("orderId"),
            "ro": str(o.get("number") or "") if o else "",
            "start": a.get("startDate"),
            "end": a.get("endDate"),
            "allDay": bool(a.get("allDay")),
            "day": str(local_day(a.get("startDate"), tz)),
            **vf,
            "vehicle": " ".join(x for x in (vf["year"], vf["make"], vf["model"]) if x),
            "customer": customer_label(a.get("customer")),
            "service": norm(a.get("name") or (o or {}).get("name"))[:80],
            "hours": lab["smHoursLeft"],
            "authHours": lab["smAuthHoursLeft"],
            "tech": primary_tech(lab, names),
            "orderTechs": names,
            "techHours": lab["techHours"],
            **parts_summary(sm["services"].get(a.get("orderId") or "", []) if o else []),
            "unassignedHours": lab["unassignedHours"],
            "unassignedAuthHours": lab["unassignedAuthHours"],
            "confirmed": a.get("confirmationStatus") == "Confirmed",
            "tags": order_tags(o),
            "advisor": order_advisor(o, user_names),
        }
    return {"vehicles": out_v, "appointments": out_a, "matchPool": pool, "doneLines": done, "tagFields": tag_fields(sm["orders"]), "advisorFields": advisor_fields(sm["orders"]), "partFields": part_fields(sm["services"]), "authValues": auth_values(sm["services"]), "techLabels": sorted(set(tech_for.values()))}


# ---------------------------------------------------------------- matching pencilled jobs

def _cust_key(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", norm(s).lower())


def pencil_matches(pencil: dict, appt: dict, tz: ZoneInfo) -> bool:
    """Same customer (last name or company) on the same local day."""
    pd, ad = local_day(pencil.get("start"), tz), local_day(appt.get("start"), tz)
    if not pd or pd != ad:
        return False
    p, a = _cust_key(pencil.get("customer")), _cust_key(appt.get("customer"))
    return bool(p) and bool(a) and (p == a or (len(p) >= 3 and (p in a or a in p)))


# ---------------------------------------------------------------- hours done today

def done_today(prev: dict | None, lines: dict[str, list], today: str) -> dict:
    """The config/done document: labor hours each tech finished today.

    ShopMonkey doesn't give a reliable time a labor line was completed, so the
    sync notices it instead: a line that is done now but wasn't done (or wasn't
    known) at the previous run counts for today. `known` holds every done line
    from this run so the next run can tell what's new; it only lists lines still
    on open orders, so it doesn't grow forever. The first run ever only records
    what's already done. Counted lines are kept by key, so a line is never
    counted twice in a day, and a car that leaves the board later in the day
    keeps its hours in the tally.
    """
    if prev is None:
        counted: dict[str, list] = {}
    else:
        known = set(prev.get("known") or [])
        counted = dict(prev.get("lines") or {}) if prev.get("day") == today else {}
        for k, v in lines.items():
            if k not in known and k not in counted:
                counted[k] = v
    techs: dict[str, float] = {}
    for name, h in counted.values():
        techs[name] = techs.get(name, 0.0) + h
    return {"day": today, "techs": {k: r2(v) for k, v in sorted(techs.items())},
            "lines": dict(sorted(counted.items())), "known": sorted(lines)}


# ---------------------------------------------------------------- plan

def _changed(old: dict, new: dict) -> dict:
    return {k: v for k, v in new.items() if old.get(k) != v}


def plan_writes(desired: dict, board: dict, versions: dict, cfg: dict, now: datetime) -> dict:
    """board = {"vehicles": {id: data}, "appointments": {id: data}, "config": {"shop": data}}
    versions = {"vehicles/<id>": n, ...} for every existing document."""
    tz = ZoneInfo(cfg["timezone"])
    today = now.astimezone(tz).date()
    writes, notes = [], []
    summary = {k: 0 for k in ("vehicles_added", "vehicles_updated", "vehicles_removed",
                              "appointments_added", "appointments_updated", "appointments_removed",
                              "pencilled_removed", "sample_removed", "config_updated")}

    def ver(coll, doc_id):
        v = versions.get(f"{coll}/{doc_id}")
        if v is None:
            raise ValueError(f"no version recorded for existing document {coll}/{doc_id}")
        return v

    def put(op, coll, doc_id, data=None):
        w = {"op": op, "collection": coll, "doc_id": doc_id}
        if data is not None:
            w["data"] = data
        if doc_id in board.get(coll, {}):
            w["if_version"] = ver(coll, doc_id)
        writes.append(w)

    live = bool(desired["vehicles"] or desired["appointments"])

    for coll, kind in (("vehicles", "vehicles"), ("appointments", "appointments")):
        have = board.get(coll, {})
        want = desired[coll]
        for doc_id, data in sorted(want.items()):
            if doc_id in have:
                delta = _changed(have[doc_id], data)
                if delta:
                    put("update", coll, doc_id, delta)
                    summary[f"{kind}_updated"] += 1
            else:
                put("set", coll, doc_id, data)
                summary[f"{kind}_added"] += 1
        for doc_id, data in sorted(have.items()):
            if data.get("source") == SOURCE and doc_id not in want:
                put("delete", coll, doc_id)
                summary[f"{kind}_removed"] += 1
            elif data.get("sample") and live:
                put("delete", coll, doc_id)
                summary["sample_removed"] += 1

    # Pencilled jobs: matched by a real appointment, or already arrived as an in-shop car.
    sm_appts = desired.get("matchPool", [])
    for doc_id, p in sorted(board.get("appointments", {}).items()):
        if not p.get("tentative") or p.get("sample"):
            continue
        hit = next((a for a in sm_appts if pencil_matches(p, a, tz)), None)
        if hit:
            put("delete", "appointments", doc_id)
            summary["pencilled_removed"] += 1
            notes.append(f"pencilled job {doc_id} matched ShopMonkey appointment {hit['id']}")
        else:
            d = local_day(p.get("start"), tz)
            if d and d < today:
                notes.append(f"pencilled job {doc_id} is from {d} and never matched an appointment; left in place")

    shop = (board.get("config") or {}).get("shop")
    if live and (shop is None or shop.get("sample")):
        h = cfg["default_tech_hours"]
        data = {**(shop or {}), "techs": [{"name": t, "hours": {str(d): h for d in range(1, 6)}} for t in cfg["techs"]]}
        data.pop("sample", None)
        for k, v in (("open", "08:00"), ("close", "17:00"), ("lunchStart", "12:00"), ("lunchHours", 1)):
            data.setdefault(k, v)
        put("set", "config", "shop", data)
        summary["config_updated"] = 1

    if live:
        prev = (board.get("config") or {}).get("done")
        data = done_today(prev, desired.get("doneLines", {}), str(today))
        if data != prev:
            put("set", "config", "done", data)

    if live:
        status = {"lastRun": now.astimezone(tz).isoformat(timespec="seconds"),
                  "cars": len(desired["vehicles"]), "appointments": len(desired["appointments"]),
                  "tagFields": desired.get("tagFields", []),
                  "advisorFields": desired.get("advisorFields", []),
                  "partFields": desired.get("partFields", {}),
                  "authValues": desired.get("authValues", [])}
        put("set", "config", "sync", status)

    missing = sorted(set(cfg["techs"]) - set(desired["techLabels"]))
    if missing:
        notes.append("no ShopMonkey user matched tech " + ", ".join(missing))

    size = cfg["max_writes_per_batch"]
    return {"summary": summary, "notes": notes, "batches": [writes[i:i + size] for i in range(0, len(writes), size)]}
