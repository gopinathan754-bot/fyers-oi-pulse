import asyncio
import hashlib
import os
import random
from datetime import datetime, timedelta
from typing import Dict, List, Optional
from urllib.parse import urlencode
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

app = FastAPI(title="Fyers OI Pulse Dashboard")

CREDENTIALS = {
    "client_id": os.getenv("FYERS_APP_ID", ""),
    "secret_id": os.getenv("FYERS_SECRET_ID", ""),
    "redirect_uri": os.getenv("FYERS_REDIRECT_URI", "https://fyers-oi-pulse.onrender.com/fyers-callback"),
    "access_token": os.getenv("FYERS_ACCESS_TOKEN", ""),
}

SUPABASE_URL = os.getenv("SUPABASE_URL", "").rstrip("/")
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "")

INDICES = {
    "NIFTY": {"symbol": "NSE:NIFTY50-INDEX", "step": 50},
    "BANKNIFTY": {"symbol": "NSE:NIFTYBANK-INDEX", "step": 100},
    "FINNIFTY": {"symbol": "NSE:FINNIFTY-INDEX", "step": 50},
    "SENSEX": {"symbol": "BSE:SENSEX-INDEX", "step": 100},
}

EXPIRY_MAP: Dict[str, Dict[str, str]] = {k: {} for k in INDICES}
TRENDING_HISTORY: Dict[str, List[dict]] = {k: [] for k in INDICES}
LAST_SAVED_MIN: Dict[str, str] = {}
LOADED_TODAY: set = set()
PREV_VOLUMES: Dict[str, Dict[str, int]] = {}
CPR_CACHE: Dict[str, dict] = {}
CPR_IN_PROGRESS = set()
LIVE_SYM_MAP: Dict[str, Dict[str, tuple]] = {}


class TokenUpdate(BaseModel):
    client_id: str
    access_token: str


def sb_headers() -> dict:
    return {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
    }


async def _save_to_supabase(row: dict):
    if not SUPABASE_URL or not SUPABASE_KEY:
        return
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            await client.post(
                f"{SUPABASE_URL}/rest/v1/trending_oi",
                headers={**sb_headers(), "Prefer": "return=minimal"},
                json=row,
            )
    except Exception:
        pass


async def _load_from_supabase(symbol: str, trade_date: str) -> List[dict]:
    if not SUPABASE_URL or not SUPABASE_KEY:
        return []
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                f"{SUPABASE_URL}/rest/v1/trending_oi",
                headers=sb_headers(),
                params={
                    "symbol": f"eq.{symbol}",
                    "trade_date": f"eq.{trade_date}",
                    "order": "id.asc",
                    "limit": "1000",
                },
            )
            if r.status_code == 200:
                return [
                    {
                        "time": x.get("ist_time", ""),
                        "spot": float(x.get("spot") or 0),
                        "ce_chg": float(x.get("ce_chg") or 0),
                        "pe_chg": float(x.get("pe_chg") or 0),
                        "diff": float(x.get("diff") or 0),
                        "diff_pct": float(x.get("diff_pct") or 0),
                        "pcr": float(x.get("pcr") or 0),
                    }
                    for x in r.json()
                ]
    except Exception:
        pass
    return []


def get_buildup(price_chg: float, oi_chg: int) -> str:
    if price_chg > 0 and oi_chg > 0:
        return "Long Buildup"
    elif price_chg < 0 and oi_chg > 0:
        return "Short Buildup"
    elif price_chg > 0 and oi_chg < 0:
        return "Short Covering"
    elif price_chg < 0 and oi_chg < 0:
        return "Long Unwinding"
    return "Neutral"


def get_oh_ol(o: float, h: float, l: float, tol: float = 0.05) -> str:
    if o <= 0 or h <= l:
        return ""
    if abs(o - h) <= tol:
        return "O=H"
    if abs(o - l) <= tol:
        return "O=L"
    return ""


def calc_oi_pct(oi: int, chg_oi: int) -> float:
    prev_oi = oi - chg_oi
    if prev_oi > 0:
        return round((chg_oi / prev_oi) * 100, 1)
    return 100.0 if chg_oi > 0 else 0.0


def calc_cpr(h: float, l: float, c: float) -> dict:
    p = (h + l + c) / 3.0
    bc = (h + l) / 2.0
    tc = (p - bc) + p
    top_c, bot_c = max(tc, bc), min(tc, bc)
    width_pct = ((top_c - bot_c) / p) * 100 if p > 0 else 0
    w_type = "Narrow CPR" if width_pct < 0.25 else ("Wide CPR" if width_pct > 0.50 else "Normal CPR")
    return {"tc": round(top_c, 2), "pivot": round(p, 2), "bc": round(bot_c, 2), "width": w_type}


def cpr_pos(ltp: float, cpr: Optional[dict]) -> str:
    if not cpr or ltp <= 0:
        return ""
    if ltp > cpr["tc"]:
        return ">CPR"
    if ltp < cpr["bc"]:
        return "<CPR"
    return "CPR"


async def _bg_fetch_cpr(headers: dict, symbols: List[str], today_str: str, from_str: str):
    try:
        async with httpx.AsyncClient(timeout=15) as bg_client:
            for sym in symbols:
                key = f"{today_str}_{sym}"
                if CPR_CACHE.get(key):
                    continue
                for _ in range(2):
                    try:
                        await asyncio.sleep(0.35)
                        r = await bg_client.get(
                            "https://api-t1.fyers.in/data/history",
                            params={
                                "symbol": sym,
                                "resolution": "D",
                                "date_format": "1",
                                "range_from": from_str,
                                "range_to": today_str,
                                "cont_flag": "1",
                            },
                            headers=headers,
                        )
                        if r.status_code == 429:
                            await asyncio.sleep(1.5)
                            continue
                        data = r.json()
                        if data.get("code") == -429:
                            await asyncio.sleep(1.5)
                            continue
                        candles = data.get("candles", [])
                        if candles:
                            last_dt = datetime.fromtimestamp(candles[-1][0]).strftime("%Y-%m-%d")
                            prev = candles[-2] if (last_dt == today_str and len(candles) >= 2) else candles[-1]
                            CPR_CACHE[key] = calc_cpr(float(prev[2]), float(prev[3]), float(prev[4]))
                        break
                    except Exception:
                        await asyncio.sleep(0.5)
    finally:
        for sym in symbols:
            CPR_IN_PROGRESS.discard(f"{today_str}_{sym}")


async def fetch_cpr_for_symbols(client: httpx.AsyncClient, headers: dict, symbols: List[str]):
    today_str = datetime.now().strftime("%Y-%m-%d")
    from_str = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d")
    missing = [
        s for s in symbols
        if not CPR_CACHE.get(f"{today_str}_{s}") and f"{today_str}_{s}" not in CPR_IN_PROGRESS
    ]
    if not missing:
        return
    for s in missing:
        CPR_IN_PROGRESS.add(f"{today_str}_{s}")
    asyncio.create_task(_bg_fetch_cpr(dict(headers), missing, today_str, from_str))


def generate_mock_data(symbol: str):
    base_map = {"NIFTY": 24800, "BANKNIFTY": 52500, "FINNIFTY": 23600, "SENSEX": 81500}
    base_spot = base_map.get(symbol, 24800)
    step = INDICES[symbol]["step"]
    spot = round(base_spot + random.uniform(-40, 40), 2)
    atm = round(spot / step) * step
    spot_cpr = calc_cpr(base_spot + 80, base_spot - 90, base_spot + 10)
    spot_cpr["pos"] = cpr_pos(spot, spot_cpr)
    rows = []
    tot_ce_oi = tot_pe_oi = tot_ce_chg = tot_pe_chg = 0
    for i in range(-6, 7):
        strike = atm + i * step
        dist = (strike - spot) / (step * 10)
        ce_delta = round(max(0.05, min(0.95, 0.5 - dist * 0.45)), 2)
        pe_delta = round(ce_delta - 1.0, 2)
        ce_oi, pe_oi = random.randint(200000, 3500000), random.randint(200000, 3500000)
        ce_chg, pe_chg = random.randint(-300000, 800000), random.randint(-300000, 950000)
        ce_vol, pe_vol = random.randint(500000, 9000000), random.randint(500000, 9000000)
        ce_vol_chg, pe_vol_chg = random.randint(10000, 250000), random.randint(10000, 250000)
        ce_ltp = round(max(5.0, (spot - strike) + 120 + random.uniform(-10, 10)), 2)
        pe_ltp = round(max(5.0, (strike - spot) + 120 + random.uniform(-10, 10)), 2)
        ce_p_chg, pe_p_chg = round(random.uniform(-25, 25), 2), round(random.uniform(-25, 25), 2)
        tot_ce_oi += ce_oi
        tot_pe_oi += pe_oi
        tot_ce_chg += ce_chg
        tot_pe_chg += pe_chg
        rows.append({
            "strike": strike,
            "is_atm": strike == atm,
            "ce": {
                "oi": ce_oi, "chg_oi": ce_chg, "chg_oi_pct": calc_oi_pct(ce_oi, ce_chg),
                "vol": ce_vol, "vol_chg": ce_vol_chg, "ltp": ce_ltp, "p_chg": ce_p_chg,
                "delta": ce_delta, "buildup": get_buildup(ce_p_chg, ce_chg),
                "is_surge": False, "is_high_prob": False,
                "oh_ol": random.choice(["", "", "O=H", "O=L"]),
                "cpr_pos": random.choice([">CPR", "CPR", "<CPR"]),
            },
            "pe": {
                "oi": pe_oi, "chg_oi": pe_chg, "chg_oi_pct": calc_oi_pct(pe_oi, pe_chg),
                "vol": pe_vol, "vol_chg": pe_vol_chg, "ltp": pe_ltp, "p_chg": pe_p_chg,
                "delta": pe_delta, "buildup": get_buildup(pe_p_chg, pe_chg),
                "is_surge": False, "is_high_prob": False,
                "oh_ol": random.choice(["", "", "O=H", "O=L"]),
                "cpr_pos": random.choice([">CPR", "CPR", "<CPR"]),
            },
        })
    spot_ohl = {"open": spot, "high": round(spot + 45, 2), "low": spot}
    return spot, atm, rows, tot_ce_oi, tot_pe_oi, tot_ce_chg, tot_pe_chg, "O=L", spot_ohl, spot_cpr


@app.get("/", response_class=HTMLResponse)
async def serve_dashboard():
    with open("index.html", "r", encoding="utf-8") as f:
        return f.read()


@app.get("/manifest.json")
async def serve_manifest():
    with open("manifest.json", "r", encoding="utf-8") as f:
        return HTMLResponse(content=f.read(), media_type="application/manifest+json")


@app.get("/login/fyers")
async def login_fyers():
    params = urlencode({
        "client_id": CREDENTIALS["client_id"],
        "redirect_uri": CREDENTIALS["redirect_uri"],
        "response_type": "code",
        "state": "oipulse",
    })
    return RedirectResponse(f"https://api-t1.fyers.in/api/v3/generate-authcode?{params}")


@app.get("/fyers-callback")
async def fyers_callback(request: Request):
    auth_code = request.query_params.get("auth_code")
    if not auth_code:
        return HTMLResponse("<h3>Login Failed: No auth_code received. <a href='/'>Go Back</a></h3>")
    raw = f"{CREDENTIALS['client_id']}:{CREDENTIALS['secret_id']}".encode("utf-8")
    payload = {
        "grant_type": "authorization_code",
        "appIdHash": hashlib.sha256(raw).hexdigest(),
        "code": auth_code,
    }
    async with httpx.AsyncClient(timeout=15) as client:
        res = (await client.post("https://api-t1.fyers.in/api/v3/validate-authcode", json=payload)).json()
    if res.get("access_token"):
        CREDENTIALS["access_token"] = res["access_token"]
        return RedirectResponse("/")
    return HTMLResponse(f"<h3>Fyers Auth Error: {res} <br><a href='/'>Go Back</a></h3>")


@app.post("/api/set-token")
async def set_token(data: TokenUpdate):
    CREDENTIALS["client_id"] = data.client_id.strip()
    CREDENTIALS["access_token"] = data.access_token.strip()
    return {"status": "ok"}


@app.get("/api/history/{symbol}")
async def get_history(symbol: str, date: Optional[str] = None):
    symbol = symbol.upper()
    if symbol not in INDICES:
        symbol = "NIFTY"
    ist_now = datetime.utcnow() + timedelta(hours=5, minutes=30)
    trade_date = date or ist_now.strftime("%Y-%m-%d")
    rows = await _load_from_supabase(symbol, trade_date)
    return {"symbol": symbol, "date": trade_date, "trending": rows}


@app.get("/api/expiries/{symbol}")
async def get_expiries(symbol: str):
    symbol = symbol.upper()
    if symbol not in INDICES or not CREDENTIALS["client_id"] or not CREDENTIALS["access_token"]:
        return {"mode": "DEMO", "expiries": ["DEMO-EXPIRY"]}
    headers = {"Authorization": f"{CREDENTIALS['client_id']}:{CREDENTIALS['access_token']}"}
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                "https://api-t1.fyers.in/data/options-chain-v3",
                params={"symbol": INDICES[symbol]["symbol"], "strikecount": 1, "timestamp": ""},
                headers=headers,
            )
            exp_list = r.json().get("data", {}).get("expiryData", [])
            if exp_list:
                EXPIRY_MAP[symbol] = {item["date"]: str(item["expiry"]) for item in exp_list}
                return {"mode": "LIVE", "expiries": [item["date"] for item in exp_list[:6]]}
    except Exception:
        pass
    return {"mode": "DEMO", "expiries": ["DEMO-EXPIRY"]}


@app.get("/api/live-ltp/{symbol}")
async def get_live_ltp(symbol: str):
    symbol = symbol.upper()
    sym_map = LIVE_SYM_MAP.get(symbol)
    if not sym_map or not CREDENTIALS["client_id"] or not CREDENTIALS["access_token"]:
        return {"spot": None, "ticks": {}}
    headers = {"Authorization": f"{CREDENTIALS['client_id']}:{CREDENTIALS['access_token']}"}
    spot_sym = INDICES[symbol]["symbol"]
    all_syms = [spot_sym] + list(sym_map.keys())
    today_str = datetime.now().strftime("%Y-%m-%d")
    new_spot = None
    ticks = {}
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            qr = await client.get(
                "https://api-t1.fyers.in/data/quotes",
                params={"symbols": ",".join(all_syms[:50])},
                headers=headers,
            )
            for q in qr.json().get("d", []):
                n, v = q.get("n", ""), q.get("v", {})
                lp = round(float(v.get("lp", 0)), 2)
                if lp <= 0:
                    continue
                if n == spot_sym:
                    new_spot = lp
                elif n in sym_map:
                    st, side = sym_map[n]
                    oc = CPR_CACHE.get(f"{today_str}_{n}")
                    ticks[f"{st}_{side}"] = {"ltp": lp, "cpr_pos": cpr_pos(lp, oc)}
    except Exception:
        pass
    return {"spot": new_spot, "ticks": ticks}


@app.get("/api/oi-data/{symbol}")
async def get_oi_data(symbol: str, expiry: Optional[str] = None):
    symbol = symbol.upper()
    if symbol not in INDICES:
        symbol = "NIFTY"
    mode = "DEMO"
    rows = []
    spot = atm = tot_ce_oi = tot_pe_oi = tot_ce_chg = tot_pe_chg = 0
    spot_oh_ol = ""
    spot_ohl = {"open": 0, "high": 0, "low": 0}
    spot_cpr = {"tc": 0, "pivot": 0, "bc": 0, "width": "", "pos": ""}
    today_str = datetime.now().strftime("%Y-%m-%d")
    vol_key = f"{symbol}_{expiry or 'default'}"
    if vol_key not in PREV_VOLUMES:
        PREV_VOLUMES[vol_key] = {}

    if CREDENTIALS["client_id"] and CREDENTIALS["access_token"] and expiry != "DEMO-EXPIRY":
        headers = {"Authorization": f"{CREDENTIALS['client_id']}:{CREDENTIALS['access_token']}"}
        ts = EXPIRY_MAP.get(symbol, {}).get(expiry, "") if expiry else ""
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                r = await client.get(
                    "https://api-t1.fyers.in/data/options-chain-v3",
                    params={"symbol": INDICES[symbol]["symbol"], "strikecount": 6, "timestamp": ts, "greeks": "1"},
                    headers=headers,
                )
                oc_list = r.json().get("data", {}).get("optionsChain", [])
                if oc_list:
                    mode = "LIVE"
                    step = INDICES[symbol]["step"]
                    strikes_dict: Dict[int, dict] = {}
                    sym_to_leg: Dict[str, tuple] = {}
                    quote_symbols = [INDICES[symbol]["symbol"]]
                    for item in oc_list:
                        sp = item.get("strike_price", -1)
                        opt_type = item.get("option_type", "")
                        if sp == -1 or not opt_type:
                            spot = round(float(item.get("ltp", 0)), 2)
                            continue
                        strike_val = int(float(sp))
                        if strike_val not in strikes_dict:
                            strikes_dict[strike_val] = {"ce": {}, "pe": {}}
                        oi, chg_oi, vol = int(item.get("oi", 0)), int(item.get("oich", 0)), int(item.get("volume", 0))
                        ltp, p_chg = round(float(item.get("ltp", 0)), 2), round(float(item.get("ltpch", 0)), 2)
                        delta = round(float(item.get("greeks", {}).get("delta", 0)), 2)
                        cache_id = f"{strike_val}_{opt_type}"
                        prev_v = PREV_VOLUMES[vol_key].get(cache_id)
                        vol_chg = max(0, vol - prev_v) if prev_v is not None else 0
                        PREV_VOLUMES[vol_key][cache_id] = vol
                        leg = {
                            "oi": oi, "chg_oi": chg_oi, "chg_oi_pct": calc_oi_pct(oi, chg_oi),
                            "vol": vol, "vol_chg": vol_chg, "ltp": ltp, "p_chg": p_chg,
                            "delta": delta, "buildup": get_buildup(p_chg, chg_oi),
                            "is_surge": False, "is_high_prob": False, "oh_ol": "", "cpr_pos": "",
                        }
                        opt_sym = item.get("symbol", "")
                        if opt_sym and len(quote_symbols) < 50:
                            quote_symbols.append(opt_sym)
                            sym_to_leg[opt_sym] = (strike_val, opt_type.lower())
                        if opt_type == "CE":
                            strikes_dict[strike_val]["ce"] = leg
                            tot_ce_oi += oi
                            tot_ce_chg += chg_oi
                        elif opt_type == "PE":
                            strikes_dict[strike_val]["pe"] = leg
                            tot_pe_oi += oi
                            tot_pe_chg += chg_oi
                    LIVE_SYM_MAP[symbol] = sym_to_leg
                    try:
                        qr = await client.get(
                            "https://api-t1.fyers.in/data/quotes",
                            params={"symbols": ",".join(quote_symbols)},
                            headers=headers,
                        )
                        for q in qr.json().get("d", []):
                            n, v = q.get("n", ""), q.get("v", {})
                            o, h, l = float(v.get("open_price", 0)), float(v.get("high_price", 0)), float(v.get("low_price", 0))
                            if n == INDICES[symbol]["symbol"]:
                                spot_ohl = {"open": round(o, 2), "high": round(h, 2), "low": round(l, 2)}
                                spot_oh_ol = get_oh_ol(o, h, l, tol=0.5)
                            elif n in sym_to_leg:
                                st, side = sym_to_leg[n]
                                strikes_dict[st][side]["oh_ol"] = get_oh_ol(o, h, l, tol=0.05)
                    except Exception:
                        pass
                    await fetch_cpr_for_symbols(client, headers, quote_symbols)
                    sc = CPR_CACHE.get(f"{today_str}_{INDICES[symbol]['symbol']}")
                    if sc:
                        spot_cpr = {**sc, "pos": cpr_pos(spot, sc)}
                    for opt_sym, (st, side) in sym_to_leg.items():
                        oc = CPR_CACHE.get(f"{today_str}_{opt_sym}")
                        if oc:
                            strikes_dict[st][side]["cpr_pos"] = cpr_pos(strikes_dict[st][side]["ltp"], oc)
                    atm = round(spot / step) * step
                    default_leg = {
                        "oi": 0, "chg_oi": 0, "chg_oi_pct": 0.0, "vol": 0, "vol_chg": 0,
                                                "ltp": 0, "p_chg": 0, "delta": 0, "buildup": "Neutral",
                        "is_surge": False, "is_high_prob": False, "oh_ol": "", "cpr_pos": "",
                    }
                    for s in sorted(strikes_dict.keys()):
                        rows.append({
                            "strike": s,
                            "is_atm": s == atm,
                            "ce": strikes_dict[s]["ce"] or default_leg,
                            "pe": strikes_dict[s]["pe"] or default_leg,
                        })
        except Exception:
            pass

    if mode == "DEMO":
        spot, atm, rows, tot_ce_oi, tot_pe_oi, tot_ce_chg, tot_pe_chg, spot_oh_ol, spot_ohl, spot_cpr = generate_mock_data(symbol)

    top_ce = top_pe = hp_ce = hp_pe = None
    if rows:
        ce_has_chg = any(r["ce"]["vol_chg"] > 0 for r in rows)
        pe_has_chg = any(r["pe"]["vol_chg"] > 0 for r in rows)
        best_ce = max(rows, key=lambda r: r["ce"]["vol_chg"] if ce_has_chg else r["ce"]["vol"])
        best_pe = max(rows, key=lambda r: r["pe"]["vol_chg"] if pe_has_chg else r["pe"]["vol"])
        if best_ce["ce"]["vol"] > 0:
            best_ce["ce"]["is_surge"] = True
            top_ce = {"strike": best_ce["strike"], "vol": best_ce["ce"]["vol"], "vol_chg": best_ce["ce"]["vol_chg"]}
        if best_pe["pe"]["vol"] > 0:
            best_pe["pe"]["is_surge"] = True
            top_pe = {"strike": best_pe["strike"], "vol": best_pe["pe"]["vol"], "vol_chg": best_pe["pe"]["vol_chg"]}

        avg_ce_vol = sum(r["ce"]["vol"] for r in rows) / len(rows)
        avg_pe_vol = sum(r["pe"]["vol"] for r in rows) / len(rows)

        def find_hp(side: str, has_chg: bool, avg_v: float):
            cands = []
            for r in rows:
                leg = r[side]
                vol_ok = (leg["vol_chg"] > 0) if has_chg else (leg["vol"] >= avg_v and leg["vol"] > 0)
                if leg["chg_oi"] > 0 and vol_ok and leg["buildup"] == "Long Buildup":
                    bonus = 2.0 if (0.30 <= abs(leg["delta"]) <= 0.50) else 1.0
                    cands.append(((leg["chg_oi"] + (leg["vol_chg"] if has_chg else leg["vol"])) * bonus, r))
            if not cands:
                return None
            cands.sort(key=lambda x: x[0], reverse=True)
            br = cands[0][1]
            br[side]["is_high_prob"] = True
            lg = br[side]
            return {"strike": br["strike"], "chg_oi": lg["chg_oi"], "vol": lg["vol"], "ltp": lg["ltp"]}

        hp_ce = find_hp("ce", ce_has_chg, avg_ce_vol)
        hp_pe = find_hp("pe", pe_has_chg, avg_pe_vol)

    pcr = round(tot_pe_oi / tot_ce_oi, 2) if tot_ce_oi > 0 else 0
    oi_diff = tot_pe_chg - tot_ce_chg
    tot_abs_chg = abs(tot_pe_chg) + abs(tot_ce_chg)
    oi_diff_pct = round((oi_diff / tot_abs_chg) * 100, 1) if tot_abs_chg > 0 else 0.0
    sentiment = "Bullish" if oi_diff > 0 and pcr >= 1.0 else ("Bearish" if oi_diff < 0 and pcr < 1.0 else "Sideways / Mixed")

    ist_now = datetime.utcnow() + timedelta(hours=5, minutes=30)
    ist_date = ist_now.strftime("%Y-%m-%d")
    ist_time = ist_now.strftime("%H:%M:%S")
    ist_min_key = f"{ist_date}_{ist_now.strftime('%H:%M')}"

    # Restore today's saved rows once if Render restarted
    load_key = f"{symbol}_{ist_date}"
    if mode == "LIVE" and not TRENDING_HISTORY[symbol] and load_key not in LOADED_TODAY:
        LOADED_TODAY.add(load_key)
        saved_rows = await _load_from_supabase(symbol, ist_date)
        if saved_rows:
            TRENDING_HISTORY[symbol] = saved_rows[-500:]

    entry = {
        "time": ist_time,
        "spot": spot,
        "ce_chg": tot_ce_chg,
        "pe_chg": tot_pe_chg,
        "diff": oi_diff,
        "diff_pct": oi_diff_pct,
        "pcr": pcr,
    }
    TRENDING_HISTORY[symbol].append(entry)
    TRENDING_HISTORY[symbol] = TRENDING_HISTORY[symbol][-500:]

    # Auto-save to Supabase once per minute in LIVE mode
    if mode == "LIVE" and LAST_SAVED_MIN.get(symbol) != ist_min_key:
        LAST_SAVED_MIN[symbol] = ist_min_key
        asyncio.create_task(_save_to_supabase({
            "trade_date": ist_date,
            "ist_time": ist_time,
            "symbol": symbol,
            "spot": spot,
            "ce_chg": tot_ce_chg,
            "pe_chg": tot_pe_chg,
            "diff": oi_diff,
            "diff_pct": oi_diff_pct,
            "pcr": pcr,
        }))

    return {
        "mode": mode,
        "symbol": symbol,
        "spot": spot,
        "spot_oh_ol": spot_oh_ol,
        "spot_ohl": spot_ohl,
        "spot_cpr": spot_cpr,
        "atm": atm,
        "pcr": pcr,
        "sentiment": sentiment,
        "volume_surge": {"ce": top_ce, "pe": top_pe},
        "high_prob": {"ce": hp_ce, "pe": hp_pe},
        "totals": {
            "ce_oi": tot_ce_oi,
            "pe_oi": tot_pe_oi,
            "ce_chg": tot_ce_chg,
            "pe_chg": tot_pe_chg,
            "diff": oi_diff,
            "diff_pct": oi_diff_pct,
        },
        "rows": rows,
        "trending": TRENDING_HISTORY[symbol],
    }
AUTO_SAVE_SYMBOLS = ["NIFTY", "SENSEX"]
RENDER_URL = os.getenv("RENDER_EXTERNAL_URL", "https://fyers-oi-pulse.onrender.com").rstrip("/")


@app.get("/health")
async def health_check():
    return {"status": "ok", "logged_in": bool(CREDENTIALS["access_token"])}


async def _auto_save_worker():
    last_ping_min = ""
    while True:
        try:
            ist_now = datetime.utcnow() + timedelta(hours=5, minutes=30)
            is_weekday = ist_now.weekday() < 5
            hhmm = ist_now.hour * 100 + ist_now.minute

            # 9:00 AM - 3:35 PM: Keep Render awake (every 10 mins)
            min_key = ist_now.strftime("%H:%M")
            if is_weekday and 900 <= hhmm <= 1535 and ist_now.minute % 10 == 0 and last_ping_min != min_key:
                last_ping_min = min_key
                try:
                    async with httpx.AsyncClient(timeout=8) as c:
                        await c.get(f"{RENDER_URL}/health")
                except Exception:
                    pass

            # 9:15 AM - 3:30 PM: Auto-save OI to Supabase every 1 min
            if is_weekday and 915 <= hhmm <= 1530 and CREDENTIALS["client_id"] and CREDENTIALS["access_token"]:
                for sym in AUTO_SAVE_SYMBOLS:
                    await get_oi_data(sym)
                    await asyncio.sleep(2)
        except Exception:
            pass
        await asyncio.sleep(58)


@app.on_event("startup")
async def start_auto_save():
    asyncio.create_task(_auto_save_worker())
async def _fetch_fut_vol(client, symbol: str, tf: str, d_from: str, d_to: str, headers: dict):
    exch = "BSE" if symbol == "SENSEX" else "NSE"
    ist_now = datetime.utcnow() + timedelta(hours=5, minutes=30)
    m2 = ist_now.replace(day=28) + timedelta(days=4)
    for dt in (ist_now, m2):
        fut_sym = f"{exch}:{symbol}{dt.strftime('%y%b').upper()}FUT"
        try:
            rf = await client.get(
                "https://api-t1.fyers.in/data/history",
                params={"symbol": fut_sym, "resolution": tf, "date_format": "1", "range_from": d_from, "range_to": d_to, "cont_flag": "1"},
                headers=headers,
            )
            cf = rf.json().get("candles", [])
            if len(cf) >= 22:
                vols = [float(x[5]) for x in cf]
                avg20 = sum(vols[-21:-1]) / 20.0
                eff_v = max(vols[-1], vols[-2])
                ratio = round(eff_v / avg20, 2) if avg20 > 0 else 0.0
                return {"ok": True, "sym": fut_sym, "vol": int(eff_v), "avg": int(avg20), "ratio": ratio, "spike": ratio >= 1.0}
        except Exception:
            pass
    return {"ok": False, "sym": "", "vol": 0, "avg": 0, "ratio": 0.0, "spike": False}


@app.get("/api/strategy-signal/{symbol}")
async def get_strategy_signal(symbol: str, tf: str = "3"):
    symbol = symbol.upper()
    tf = tf if tf in ("3", "5") else "3"
    if symbol not in INDICES or not CREDENTIALS["client_id"] or not CREDENTIALS["access_token"]:
        return {"ok": False, "tf": tf, "signal": "WAIT", "reason": "Not in LIVE mode"}

    fyers_sym = INDICES[symbol]["symbol"]
    headers = {"Authorization": f"{CREDENTIALS['client_id']}:{CREDENTIALS['access_token']}"}
    ist_now = datetime.utcnow() + timedelta(hours=5, minutes=30)
    d_to = ist_now.strftime("%Y-%m-%d")
    d_from_intra = (ist_now - timedelta(days=7)).strftime("%Y-%m-%d")
    d_from_1d = (ist_now - timedelta(days=10)).strftime("%Y-%m-%d")

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            ri = await client.get(
                "https://api-t1.fyers.in/data/history",
                params={"symbol": fyers_sym, "resolution": tf, "date_format": "1", "range_from": d_from_intra, "range_to": d_to, "cont_flag": "1"},
                headers=headers,
            )
            rd = await client.get(
                "https://api-t1.fyers.in/data/history",
                params={"symbol": fyers_sym, "resolution": "D", "date_format": "1", "range_from": d_from_1d, "range_to": d_to, "cont_flag": "1"},
                headers=headers,
            )
            fvol = await _fetch_fut_vol(client, symbol, tf, d_from_intra, d_to, headers)

        ci = ri.json().get("candles", [])
        cd = rd.json().get("candles", [])
        if len(ci) < 25 or len(cd) < 2:
            return {"ok": False, "tf": tf, "signal": "WAIT", "reason": "Not enough candles"}

        # Daily CPR & Camarilla
        prev = cd[-2]
        ph, pl, pc = float(prev[2]), float(prev[3]), float(prev[4])
        rng = ph - pl
        r4, r3 = round(pc + rng * 1.1 / 2.0, 2), round(pc + rng * 1.1 / 4.0, 2)
        s3, s4 = round(pc - rng * 1.1 / 4.0, 2), round(pc - rng * 1.1 / 2.0, 2)
        piv = (ph + pl + pc) / 3.0
        bc_raw = (ph + pl) / 2.0
        tc_raw = (piv - bc_raw) + piv
        top_cpr, bot_cpr = round(max(tc_raw, bc_raw), 2), round(min(tc_raw, bc_raw), 2)

        # 10, 20, 50, 200 SMAs
        closes = [float(x[4]) for x in ci]
        sma = lambda n: round(sum(closes[-n:]) / n, 2) if len(closes) >= n else None
        s10, s20, s50, s200 = sma(10), sma(20), sma(50), sma(200)

        # Price Action Candle
        o, h, l, c = float(ci[-1][1]), float(ci[-1][2]), float(ci[-1][3]), float(ci[-1][4])
        prev_c = float(ci[-2][4])
        body, full = abs(c - o), max(h - l, 0.01)
        bull_c = c > o and (body / full) >= 0.35
        bear_c = c < o and (body / full) >= 0.35

        above_cpr, below_cpr = c > top_cpr, c < bot_cpr
        in_cpr = bot_cpr <= c <= top_cpr
        bull_tr = bool(s10 and s20 and s10 > s20)
        bear_tr = bool(s10 and s20 and s10 < s20)

        sig, tag = "WAIT", "Inside CPR (No Trade)" if in_cpr else "Waiting for PA"
        if above_cpr and bull_tr and bull_c:
            if (prev_c <= r3 < c) or (prev_c <= r4 < c):
                sig, tag = "BUY CE", "Cam R3/R4 BO"
            elif (l <= s10 or l <= s20) and c > s10:
                sig, tag = "BUY CE", "10/20 SMA PB"
        elif below_cpr and bear_tr and bear_c:
            if (prev_c >= s3 > c) or (prev_c >= s4 > c):
                sig, tag = "BUY PE", "Cam S3/S4 BO"
            elif (h >= s10 or h >= s20) and c < s10:
                sig, tag = "BUY PE", "10/20 SMA PB"
        elif (bull_tr and c < s20) or (bear_tr and c > s20):
            sig, tag = "EXIT", "20 SMA Reversal"

        return {
            "ok": True, "tf": tf, "signal": sig, "tag": tag, "fvol": fvol,
            "smas": {"10": s10, "20": s20, "50": s50, "200": s200},
            "cam": {"r4": r4, "r3": r3, "s3": s3, "s4": s4},
            "cpr": {"tc": top_cpr, "bc": bot_cpr},
        }
    except Exception as e:
        return {"ok": False, "tf": tf, "signal": "WAIT", "reason": str(e)}
