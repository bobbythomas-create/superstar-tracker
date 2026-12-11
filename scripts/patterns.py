#!/usr/bin/env python3
"""Detect patterns and compute conviction scores from a v2 snapshot.

Usage: python patterns.py snapshot.json -o patterns.json
Methodology: references/conviction.md. Change weights there and in CONFIG together.
"""
import argparse
import json
import sys
from collections import defaultdict

CONFIG = {
    "crowding": {1: 5, 2: 12, 3: 18, 4: 25},          # owners -> pts (4 means 4+)
    "weight": [(8, 20), (5, 15), (3, 10), (1, 5)],     # portfolio weight % thresholds
    "streak": {3: 20, 2: 14, 1: 7},                    # consecutive add quarters (3 means 3+)
    "stake": [(5, 15), (3, 11), (2, 8), (1, 4)],       # company stake % thresholds
    "duration": [(6, 10), (4, 7), (2, 4)],             # tenure quarters
    "overlap_pts": 10,
    "trim_penalty": -10,
    "exit_penalty": -15,
    "bands": [(70, "HIGH"), (45, "WATCH"), (0, "LOW")],
}


def tiered(value, tiers):
    for thresh, pts in tiers:
        if value >= thresh:
            return pts
    return 0


def streak_len(history, direction=1):
    """Consecutive quarters of increase (direction=1) or decrease (-1), ending at latest known."""
    vals = [v for v in (history or []) if v is not None]
    if len(vals) < 2:
        return 0
    n = 0
    for a, b in zip(reversed(vals[:-1]), reversed(vals[1:])):
        if (b - a) * direction > 1e-9:
            n += 1
        else:
            break
    return n


def tenure(history):
    vals = [v for v in (history or []) if v is not None and v > 0]
    return len(vals)


MCAP_BANDS = [(1000, "micro"), (25000, "small"), (float("inf"), "midlarge")]


def mcap_band(mcap_cr):
    if mcap_cr is None:
        return None
    for hi, name in MCAP_BANDS:
        if mcap_cr < hi:
            return name
    return "midlarge"


def compute_winrate(snap, stock_owners, stock_name):
    """Forward return of disclosed entries. Uses stocks[tk].prices: {quarter_label: close}.
    An 'entry' = a holding whose signal was 'new' in some quarter (detected via history
    going 0/None -> positive). Return measured 2Q and 4Q after the entry quarter."""
    quarters = snap.get("meta", {}).get("quarters", [])
    prices = {tk: (snap.get("stocks", {}).get(tk, {}) or {}).get("prices", {}) for tk in stock_owners}
    per_investor = defaultdict(lambda: {"entries": 0, "ret2_sum": 0.0, "ret2_n": 0, "ret4_sum": 0.0, "ret4_n": 0, "detail": []})

    for inv in snap["investors"]:
        for h in inv.get("holdings", []):
            tk = h.get("ticker") or h.get("stock", "").upper().replace(" ", "-")
            hist = h.get("history") or []
            px = prices.get(tk, {})
            for qi in range(len(hist)):
                prev = hist[qi - 1] if qi > 0 else None
                # entry: went from absent (0/None) to present (>0)
                if hist[qi] and (prev is None or prev == 0):
                    eq = quarters[qi] if qi < len(quarters) else None
                    rec = {"investor": inv["id"], "ticker": tk, "stock": stock_name.get(tk, tk), "entry_quarter": eq}
                    base = px.get(eq) if eq else None
                    for horizon, key in ((2, "ret2"), (4, "ret4")):
                        tgt_i = qi + horizon
                        tq = quarters[tgt_i] if tgt_i < len(quarters) else None
                        tgt = px.get(tq) if tq else None
                        if base and tgt:
                            r = round((tgt - base) / base * 100, 1)
                            rec[key] = r
                            per_investor[inv["id"]][f"{key}_sum"] += r
                            per_investor[inv["id"]][f"{key}_n"] += 1
                    per_investor[inv["id"]]["entries"] += 1
                    per_investor[inv["id"]]["detail"].append(rec)

    out = []
    for iid, d in per_investor.items():
        out.append({
            "investor": iid,
            "entries": d["entries"],
            "avg_ret_2q": round(d["ret2_sum"] / d["ret2_n"], 1) if d["ret2_n"] else None,
            "avg_ret_4q": round(d["ret4_sum"] / d["ret4_n"], 1) if d["ret4_n"] else None,
            "win_rate_2q": round(100 * sum(1 for r in d["detail"] if r.get("ret2", 0) > 0) / d["ret2_n"], 0) if d["ret2_n"] else None,
            "win_rate_4q": round(100 * sum(1 for r in d["detail"] if r.get("ret4", 0) > 0) / d["ret4_n"], 0) if d["ret4_n"] else None,
            "priced_entries": d["ret2_n"],
            "detail": sorted(d["detail"], key=lambda x: -(x.get("ret4") or x.get("ret2") or -999)),
        })
    return sorted(out, key=lambda x: -(x["avg_ret_4q"] if x["avg_ret_4q"] is not None else -999))


def compute_overlap(snap, stock_owners):
    """Jaccard similarity of holdings between every pair of full-depth investors."""
    holdings = {}
    for inv in snap["investors"]:
        if inv.get("holdings"):
            holdings[inv["id"]] = {
                (h.get("ticker") or h.get("stock", "").upper().replace(" ", "-"))
                for h in inv["holdings"] if h.get("stock")
            }
    ids = sorted(holdings)
    matrix = []
    for a in ids:
        row = []
        for b in ids:
            if a == b:
                row.append(None)
            else:
                inter = holdings[a] & holdings[b]
                union = holdings[a] | holdings[b]
                row.append(round(100 * len(inter) / len(union), 1) if union else 0.0)
        matrix.append(row)
    # top overlapping pairs with shared names
    pairs = []
    for i, a in enumerate(ids):
        for j in range(i + 1, len(ids)):
            b = ids[j]
            shared = sorted(holdings[a] & holdings[b])
            if shared:
                union = holdings[a] | holdings[b]
                pairs.append({"a": a, "b": b, "similarity": round(100 * len(shared) / len(union), 1),
                              "shared_count": len(shared), "shared": shared})
    return {"ids": ids, "matrix": matrix, "pairs": sorted(pairs, key=lambda p: -p["similarity"])[:20]}


NE_WINDOW = 3          # trailing quarters the radar covers
NE_MIN_AGG_MOVE = 1.0  # min |net aggregate superstar stake %| over window to flag added/reduced

def compute_new_entrants(snap, stock_owners, stock_name, stock_sector):
    """Trailing-3-quarter activity radar. Surfaces, over the last NE_WINDOW quarters:
      - NEW names: first appeared in ANY superstar portfolio within the window
        (no superstar held them in the quarter just before the window).
      - ADDED / REDUCED names: existing holdings where the aggregate superstar
        stake (sum of holding % across all superstar owners) moved materially
        (>= NE_MIN_AGG_MOVE pp net, or a change in the number of owners) over the
        window. Deviation is measured AGGREGATE across superstars; the per-investor
        movers are listed for drill-down. Needs >= NE_WINDOW+1 quarters of history."""
    quarters = snap.get("meta", {}).get("quarters", [])
    N = len(quarters)
    if N < NE_WINDOW + 1:
        return []
    i_now = N - 1                 # latest quarter
    i_base = N - 1 - NE_WINDOW    # quarter immediately BEFORE the window
    # gather per-stock trajectories from full holdings
    agg = {}  # tk -> {"now":float,"base":float,"own_now":set,"own_base":set,"ever_before":bool,"movers":{id:delta}}
    for inv in snap.get("investors", []):
        iid = inv["id"]
        for h in inv.get("holdings", []):
            hist = h.get("history") or []
            if len(hist) < N:
                hist = hist + [None] * (N - len(hist))
            tk = h.get("ticker") or h.get("stock", "").upper().replace(" ", "-")
            a = agg.setdefault(tk, {"now": 0.0, "base": 0.0, "own_now": set(),
                                    "own_base": set(), "ever_before": False, "movers": {}})
            now = hist[i_now]; base = hist[i_base]
            if now is not None:
                a["now"] += now; a["own_now"].add(iid)
            if base is not None:
                a["base"] += base; a["own_base"].add(iid)
            if any(hist[q] is not None for q in range(0, i_base + 1)):
                a["ever_before"] = True
            d = (now or 0) - (base or 0)
            if abs(d) > 1e-9:
                a["movers"][iid] = round(d, 2)
    out = []
    for tk, a in agg.items():
        if not a["own_now"]:
            continue
        net = round(a["now"] - a["base"], 2)
        own_delta = len(a["own_now"]) - len(a["own_base"])
        is_new = (not a["ever_before"])
        if is_new:
            kind = "new"
        elif net >= NE_MIN_AGG_MOVE or (own_delta >= 1 and net >= 0.3):
            kind = "added"
        elif net <= -NE_MIN_AGG_MOVE or (own_delta <= -1 and net <= -0.3):
            kind = "reduced"
        else:
            continue
        movers = sorted(a["movers"].items(), key=lambda x: -abs(x[1]))
        out.append({
            "ticker": tk, "stock": stock_name.get(tk, tk), "sector": stock_sector.get(tk),
            "quarter": quarters[-1], "window_quarters": quarters[-NE_WINDOW:],
            "kind": kind, "owner_count": len(a["own_now"]),
            "agg_now": round(a["now"], 2), "agg_base": round(a["base"], 2),
            "net_change": net, "owner_delta": own_delta,
            "added_by": [m for m, d in movers if d > 0],
            "reduced_by": [m for m, d in movers if d < 0],
            "investors": sorted(a["own_now"]),
        })
    order = {"new": 0, "added": 1, "reduced": 2}
    out.sort(key=lambda x: (order[x["kind"]], -abs(x["net_change"]), -x["owner_count"]))
    return out


def compute_shadow(snap, stock_name, stock_sector):
    """Shadow/clone layer. Classifies investors (baked invclass), scores active pickers
    on shadow-worthiness, builds a consensus clone basket with lag-adjusted return and
    replicability (ADV), and flags promoter own-stake changes over the last 3 quarters."""
    quarters = snap.get("meta", {}).get("quarters", [])
    N = len(quarters)
    if N == 0:
        return {}
    latest = quarters[-1]
    stocks = snap.get("stocks", {})
    def price(tk, q):
        return (stocks.get(tk, {}).get("prices", {}) or {}).get(q)
    def liq(tk):
        return (stocks.get(tk, {}).get("liquidity", {}) or {})

    # ---- per-investor shadow score (active + promoter only) ----
    # Marquee aces: proven, widely-followed, long track record. These float to the top;
    # among them, concentration / tenure / AUM order them.
    MARQUEE = ['jhunjhunwala','radhakishan-damani','ramesh-damani','kacholia','kedia',
               'mukul-agrawal','dolly-khanna','sunil-singhania','madhusudan-kela','ashish-dhawan',
               'anil-kumar-goel','porinju','dilipkumar-lakhi','nemish','bhavook-tripathi',
               'akash-bhanshali','gqg','nalanda','amansa','mohnish-pabrai','steadview','malabar']
    inv_rows = []
    active_ids = set()
    for inv in snap["investors"]:
        cls = inv.get("invclass", "active")
        hold = inv.get("holdings", [])
        if cls == "active":
            active_ids.add(inv["id"])
        is_ace = any(k in inv["id"] for k in MARQUEE)
        if cls not in ("active", "promoter") or not hold:
            inv_rows.append({"id": inv["id"], "name": inv.get("name"), "type": inv.get("type"),
                             "invclass": cls, "shadow_score": None, "n_holdings": len(hold),
                             "marquee": is_ace})
            continue
        n = len(hold)
        tenures = [sum(1 for v in (h.get("history") or []) if v is not None) for h in hold]
        avg_ten = sum(tenures) / n if n else 0
        easy = sum(1 for h in hold if liq(h.get("ticker")).get("tier") in ("easy", "moderate"))
        repl = easy / n if n else 0
        conc = 0.3 if n < 4 else (1.0 if n <= 15 else 0.7 if n <= 30 else 0.4)
        aum = min((inv.get("portfolio_value_cr") or 0) / 20000.0, 1.0)
        score = round(100*(0.25*conc + 0.18*min(avg_ten/12, 1) + 0.17*repl
                           + 0.10*aum + 0.30*(1 if is_ace else 0)))
        inv_rows.append({"id": inv["id"], "name": inv.get("name"), "type": inv.get("type"),
                         "invclass": cls, "shadow_score": score, "n_holdings": n, "marquee": is_ace,
                         "avg_tenure_q": round(avg_ten, 1), "replicable_pct": round(100*repl),
                         "aum_cr": inv.get("portfolio_value_cr")})
    inv_rows.sort(key=lambda r: (r["shadow_score"] is not None, r.get("marquee", False),
                                 r["shadow_score"] or 0), reverse=True)

    # ---- clone basket: stocks held by active pickers, by consensus then recency ----
    agg = {}
    for inv in snap["investors"]:
        if inv.get("invclass") != "active":
            continue
        for h in inv.get("holdings", []):
            tk = h.get("ticker")
            if not tk:
                continue
            hist = h.get("history") or []
            a = agg.setdefault(tk, {"owners": set(), "agg_pct": 0.0, "entry_idx": N,
                                    "added3": 0, "name": h.get("stock", tk)})
            a["owners"].add(inv["id"])
            if h.get("holding_pct"):
                a["agg_pct"] += h["holding_pct"]
            fn = next((k for k in range(len(hist)) if hist[k] is not None), N)
            a["entry_idx"] = min(a["entry_idx"], fn)
            if N >= 4 and hist and len(hist) >= N:
                d = (hist[N-1] or 0) - (hist[N-4] or 0)
                if d > 0.01: a["added3"] += 1
                elif d < -0.01: a["added3"] -= 1
    basket = []
    for tk, a in agg.items():
        entry_q = quarters[a["entry_idx"]] if a["entry_idx"] < N else latest
        p_now, p_entry = price(tk, latest), price(tk, entry_q)
        lag = round((p_now/p_entry - 1)*100, 1) if (p_now and p_entry) else None
        p_1y = price(tk, quarters[N-5]) if N >= 5 else None
        ret1y = round((p_now/p_1y - 1)*100, 1) if (p_now and p_1y) else None
        L = liq(tk)
        basket.append({"ticker": tk, "stock": stock_name.get(tk, a["name"]),
                       "sector": stock_sector.get(tk), "consensus": len(a["owners"]),
                       "agg_holding_pct": round(a["agg_pct"], 2), "entry_quarter": entry_q,
                       "lag_return_pct": lag, "ret_1y_pct": ret1y,
                       "net_adds_3q": a["added3"], "adv_cr": L.get("adv_cr"),
                       "liquidity": L.get("tier"), "owners": sorted(a["owners"])})
    basket.sort(key=lambda x: (-x["consensus"], -(x["net_adds_3q"]), -(x["agg_holding_pct"])))

    # ---- promoter own-stake changes over last 3 quarters ----
    promo = []
    for inv in snap["investors"]:
        if inv.get("invclass") != "promoter":
            continue
        for h in inv.get("holdings", []):
            hist = h.get("history") or []
            if N >= 4 and len(hist) >= N and hist[N-1] is not None and hist[N-4] is not None:
                d = round(hist[N-1] - hist[N-4], 2)
                if abs(d) >= 0.05:
                    promo.append({"investor": inv["id"], "ticker": h.get("ticker"),
                                  "stock": h.get("stock"), "net_change_3q": d,
                                  "direction": "increasing" if d > 0 else "decreasing",
                                  "now_pct": hist[N-1]})
    promo.sort(key=lambda x: -abs(x["net_change_3q"]))
    return {"classes": snap.get("meta", {}).get("classes", {}),
            "investors": inv_rows, "clone_basket": basket[:30], "promoter_moves": promo}


def compute_promoter_alignment(snap, stock_owners, stock_name):
    """Stocks where promoters are buying (SAST) alongside superstars.
    Reads stocks[tk].sast: {'promoter_action': 'buy'|'sell'|None, 'detail': '...', 'date': '...'}."""
    out = []
    for tk, owners in stock_owners.items():
        sast = (snap.get("stocks", {}).get(tk, {}) or {}).get("sast")
        if not sast:
            continue
        superstars_buying = [o["id"] for o in owners if o.get("signal") in ("new", "added")]
        if sast.get("promoter_action") == "buy" and superstars_buying:
            out.append({
                "ticker": tk, "stock": stock_name.get(tk, tk),
                "superstars_buying": superstars_buying,
                "promoter_detail": sast.get("detail"), "date": sast.get("date"),
                "double_confirmation": True,
            })
        elif sast.get("promoter_action") == "sell" and superstars_buying:
            out.append({
                "ticker": tk, "stock": stock_name.get(tk, tk),
                "superstars_buying": superstars_buying,
                "promoter_detail": sast.get("detail"), "date": sast.get("date"),
                "divergence": True,  # promoter selling while superstars buy = caution
            })
    return out


def compute_mcap_lens(snap):
    """Per-investor split of portfolio value across micro/small/mid+large bands."""
    stocks = snap.get("stocks", {})
    out = []
    for inv in snap["investors"]:
        if not inv.get("holdings"):
            continue
        bands = {"micro": 0.0, "small": 0.0, "midlarge": 0.0, "unknown": 0.0}
        for h in inv["holdings"]:
            tk = h.get("ticker") or h.get("stock", "").upper().replace(" ", "-")
            mcap = ((stocks.get(tk, {}) or {}).get("fundamentals", {}) or {}).get("mcap_cr")
            band = mcap_band(mcap) or "unknown"
            bands[band] += h.get("value_cr") or 0
        total = sum(bands.values()) or 1
        out.append({
            "investor": inv["id"],
            "bands_cr": {k: round(v, 1) for k, v in bands.items()},
            "bands_pct": {k: round(100 * v / total, 1) for k, v in bands.items()},
        })
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("snapshot")
    ap.add_argument("-o", "--output", default="patterns.json")
    args = ap.parse_args()
    with open(args.snapshot) as f:
        snap = json.load(f)

    quarters = snap.get("meta", {}).get("quarters", [])
    latest_q = quarters[-1] if quarters else "latest"
    inv_type = {i["id"]: i.get("type", "individual") for i in snap["investors"]}

    # ---- gather per-stock ownership ----
    stock_owners = defaultdict(list)   # ticker -> [owner dict]
    stock_name = {}
    stock_sector = {}
    acc_streaks, dist_streaks = [], []
    cluster_entries = defaultdict(list)
    exit_clusters = defaultdict(list)
    sector_net = defaultdict(lambda: defaultdict(int))  # sector -> quarter idx -> net adds

    for inv in snap["investors"]:
        pv = inv.get("portfolio_value_cr") or 0
        holdings = inv.get("holdings")
        # Baseline fallback: no full holdings, synthesize from summary layer
        # (top_holdings give weight/value; recent_buys give signals).
        if not holdings:
            buy_names = {b.get("stock") for b in inv.get("recent_buys", [])}
            sell_names = {s.get("stock") for s in inv.get("recent_sells", [])}
            holdings = []
            for h in inv.get("top_holdings", []):
                nm = h.get("stock")
                sig = "added" if nm in buy_names else ("trimmed" if nm in sell_names else "hold")
                holdings.append({"stock": nm, "ticker": h.get("ticker"),
                                 "value_cr": h.get("value_cr"), "holding_pct": None,
                                 "signal": sig, "history": [], "sector": None})
            # recent_buys not already in top_holdings count as new entries
            for b in inv.get("recent_buys", []):
                if b.get("stock") not in {x["stock"] for x in holdings}:
                    holdings.append({"stock": b.get("stock"), "ticker": b.get("ticker"),
                                     "value_cr": None, "holding_pct": None,
                                     "signal": "new", "history": [], "sector": None})
        for h in holdings:
            tk = h.get("ticker") or h.get("stock", "").upper().replace(" ", "-")
            stock_name[tk] = h.get("stock", tk)
            if h.get("sector"):
                stock_sector[tk] = h["sector"]
            s_add = streak_len(h.get("history"), 1)
            s_dist = streak_len(h.get("history"), -1)
            owner = {
                "id": inv["id"],
                "type": inv_type[inv["id"]],
                "holding_pct": h.get("holding_pct"),
                "portfolio_weight_pct": round((h.get("value_cr") or 0) / pv * 100, 2) if pv else None,
                "qoq_change_pct": h.get("qoq_change_pct"),
                "signal": h.get("signal", "hold"),
                "streak": s_add,
                "tenure_q": tenure(h.get("history")),
            }
            stock_owners[tk].append(owner)
            if s_add >= 2:
                acc_streaks.append({"id": inv["id"], "ticker": tk, "stock": stock_name[tk], "quarters": s_add})
            if s_dist >= 2:
                dist_streaks.append({"id": inv["id"], "ticker": tk, "stock": stock_name[tk], "quarters": s_dist})
            if h.get("signal") == "new":
                cluster_entries[tk].append(inv["id"])
            if h.get("signal") == "exited":
                exit_clusters[tk].append(inv["id"])
            if h.get("sector") and h.get("history"):
                hist = h["history"]
                for qi in range(1, len(hist)):
                    if hist[qi] is not None and hist[qi - 1] is not None:
                        d = hist[qi] - hist[qi - 1]
                        if abs(d) > 1e-9:
                            sector_net[h["sector"]][qi] += 1 if d > 0 else -1

    # ---- conviction scores ----
    conviction = []
    for tk, owners in stock_owners.items():
        n = len(owners)
        crowding = CONFIG["crowding"][min(n, 4)]
        weight = tiered(max((o["portfolio_weight_pct"] or 0) for o in owners), CONFIG["weight"])
        best_streak = max(o["streak"] for o in owners)
        streak = CONFIG["streak"].get(min(best_streak, 3), 0) if best_streak else 0
        stake = tiered(max((o["holding_pct"] or 0) for o in owners), CONFIG["stake"])
        dur = tiered(max(o["tenure_q"] for o in owners), CONFIG["duration"])
        types = {o["type"] for o in owners}
        overlap = CONFIG["overlap_pts"] if {"individual", "fii"} <= types else 0
        deductions = 0
        if any(o["signal"] == "trimmed" for o in owners):
            deductions += CONFIG["trim_penalty"]
        if any(o["signal"] == "exited" for o in owners):
            deductions += CONFIG["exit_penalty"]
        score = max(0, crowding + weight + streak + stake + dur + overlap + deductions)
        band = next(b for t, b in CONFIG["bands"] if score >= t)
        conviction.append({
            "ticker": tk, "stock": stock_name[tk], "sector": stock_sector.get(tk),
            "score": score, "band": band,
            "components": {"crowding": crowding, "weight": weight, "streak": streak,
                           "stake": stake, "duration": dur, "overlap": overlap, "deductions": deductions},
            "owners": sorted(owners, key=lambda o: -(o["portfolio_weight_pct"] or 0)),
        })
    conviction.sort(key=lambda c: -c["score"])

    overlap_list = [
        {"ticker": tk, "stock": stock_name[tk],
         "individuals": [o["id"] for o in ow if o["type"] == "individual"],
         "fiis": [o["id"] for o in ow if o["type"] == "fii"]}
        for tk, ow in stock_owners.items()
        if {"individual", "fii"} <= {o["type"] for o in ow}
    ]

    out = {
        "conviction": conviction,
        "accumulation_streaks": sorted(acc_streaks, key=lambda x: -x["quarters"]),
        "distribution_streaks": sorted(dist_streaks, key=lambda x: -x["quarters"]),
        "cluster_entries": [
            {"ticker": tk, "stock": stock_name[tk], "quarter": latest_q, "investors": ids}
            for tk, ids in cluster_entries.items() if len(ids) >= 2
        ],
        "exit_clusters": [
            {"ticker": tk, "stock": stock_name[tk], "quarter": latest_q, "investors": ids}
            for tk, ids in exit_clusters.items() if len(ids) >= 2
        ],
        "cross_type_overlap": overlap_list,
        "sector_rotation": [
            {"sector": s, "net_adds_by_quarter": [q.get(i, 0) for i in range(1, len(quarters))]}
            for s, q in sorted(sector_net.items())
        ],
        "win_rate": compute_winrate(snap, stock_owners, stock_name),
        "overlap": compute_overlap(snap, stock_owners),
        "new_entrants": compute_new_entrants(snap, stock_owners, stock_name, stock_sector),
        "promoter_alignment": compute_promoter_alignment(snap, stock_owners, stock_name),
        "mcap_lens": compute_mcap_lens(snap),
        "shadow": compute_shadow(snap, stock_name, stock_sector),
    }
    with open(args.output, "w") as f:
        json.dump(out, f, indent=2)
    hi = sum(1 for c in conviction if c["band"] == "HIGH")
    wr_priced = sum(w["priced_entries"] for w in out["win_rate"])
    print(f"Wrote {args.output}: {len(conviction)} stocks scored ({hi} HIGH), "
          f"{len(acc_streaks)} accumulation streaks, {len(out['cluster_entries'])} cluster entries, "
          f"{len(overlap_list)} individual+FII overlaps | v3: {len(out['new_entrants'])} new entrants, "
          f"{len(out['promoter_alignment'])} promoter-aligned, {wr_priced} priced entries for win-rate, "
          f"{len(out['overlap']['pairs'])} overlap pairs, {len(out['mcap_lens'])} mcap profiles")


if __name__ == "__main__":
    sys.exit(main())
