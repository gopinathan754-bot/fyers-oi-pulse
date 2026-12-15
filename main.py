import hashlib
import os
import random
from datetime import datetime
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

INDICES = {
    "NIFTY": {"symbol": "NSE:NIFTY50-INDEX", "step": 50},
    "BANKNIFTY": {"symbol": "NSE:NIFTYBANK-INDEX", "step": 100},
    "FINNIFTY": {"symbol": "NSE:FINNIFTY-INDEX", "step": 50},
}

EXPIRY_MAP: Dict[str, Dict[str, str]] = {k: {} for k in INDICES}
TRENDING_HISTORY: Dict[str, List[dict]] = {k: [] for k in INDICES}
PREV_VOLUMES: Dict[str, Dict[str, int]] = {}


class TokenUpdate(BaseModel):
    client_id: str
    access_token: str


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


def generate_mock_data(symbol: str):
    base_spot = 24800 if symbol == "NIFTY" else (52500 if symbol == "BANKNIFTY" else 23600)
    step = INDICES[symbol]["step"]
    spot = round(base_spot + random.uniform(-40, 40), 2)
    atm = round(spot / step) * step

    rows = []
    tot_ce_oi = tot_pe_oi = tot_ce_chg = tot_pe_chg = 0

    for i in range(-10, 11):
        strike = atm + i * step
        dist = (strike - spot) / (step * 10)
        ce_delta = round(max(0.05, min(0.95, 0.5 - dist * 0.45)), 2)
        pe_delta = round(ce_delta - 1.0, 2)

        ce_oi = random.randint(200000, 3500000)
        pe_oi = random.randint(200000, 3500000)
        ce_chg = random.randint(-300000, 800000)
        pe_chg = random.randint(-300000, 950000)
        ce_vol = random.randint(500000, 9000000)
        pe_vol = random.randint(500000, 9000000)
        ce_vol_chg = random.randint(10000, 250000)
        pe_vol_chg = random.randint(10000, 250000)

        ce_ltp = round(max(5.0, (spot - strike) + 120 + random.uniform(-10, 10)), 2)
        pe_ltp = round(max(5.0, (strike - spot) + 120 + random.uniform(-10, 10)), 2)
        ce_p_chg = round(random.uniform(-25, 25), 2)
        pe_p_chg = round(random.uniform(-25, 25), 2)

        tot_ce_oi += ce_oi
        tot_pe_oi += pe_oi
        tot_ce_chg += ce_chg
        tot_pe_chg += pe_chg

        rows.append({
            "strike": strike,
            "is_atm": strike == atm,
            "ce": {
                "oi": ce_oi, "chg_oi": ce_chg, "vol": ce_vol, "vol_chg": ce_vol_chg,
                "ltp": ce_ltp, "p_chg": ce_p_chg, "delta": ce_delta,
                "buildup": get_buildup(ce_p_chg, ce_chg), "is_surge": False
            },
            "pe": {
                "oi": pe_oi, "chg_oi": pe_chg, "vol": pe_vol, "vol_chg": pe_vol_chg,
                "ltp": pe_ltp, "p_chg": pe_p_chg, "delta": pe_delta,
                "buildup": get_buildup(pe_p_chg, pe_chg), "is_surge": False
            }
        })

    return spot, atm, rows, tot_ce_oi, tot_pe_oi, tot_ce_chg, tot_pe_chg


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
    app_id_hash = hashlib.sha256(raw).hexdigest()

    payload = {
        "grant_type": "authorization_code",
        "appIdHash": app_id_hash,
        "code": auth_code,
    }
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.post("https://api-t1.fyers.in/api/v3/validate-authcode", json=payload)
        res = r.json()

    if res.get("access_token"):
        CREDENTIALS["access_token"] = res["access_token"]
        return RedirectResponse("/")
    return HTMLResponse(f"<h3>Fyers Auth Error: {res} <br><a href='/'>Go Back</a></h3>")


@app.post("/api/set-token")
async def set_token(data: TokenUpdate):
    CREDENTIALS["client_id"] = data.client_id.strip()
    CREDENTIALS["access_token"] = data.access_token.strip()
    return {"status": "ok", "message": "Fyers API credentials updated!"}


@app.get("/api/expiries/{symbol}")
async def get_expiries(symbol: str):
    symbol = symbol.upper()
    if not CREDENTIALS["client_id"] or not CREDENTIALS["access_token"]:
        return {"mode": "DEMO", "expiries": ["DEMO-EXPIRY"]}

    url = "https://api-t1.fyers.in/data/options-chain-v3"
    headers = {"Authorization": f"{CREDENTIALS['client_id']}:{CREDENTIALS['access_token']}"}
    params = {"symbol": INDICES[symbol]["symbol"], "strikecount": 1, "timestamp": ""}

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(url, params=params, headers=headers)
            res = r.json()
            exp_list = res.get("data", {}).get("expiryData", [])
            if exp_list:
                EXPIRY_MAP[symbol] = {item["date"]: str(item["expiry"]) for item in exp_list}
                return {"mode": "LIVE", "expiries": [item["date"] for item in exp_list[:6]]}
    except Exception:
        pass
    return {"mode": "DEMO", "expiries": ["DEMO-EXPIRY"]}


@app.get("/api/oi-data/{symbol}")
async def get_oi_data(symbol: str, expiry: Optional[str] = None):
    symbol = symbol.upper()
    mode = "DEMO"
    rows = []
    spot = atm = tot_ce_oi = tot_pe_oi = tot_ce_chg = tot_pe_chg = 0
    vol_key = f"{symbol}_{expiry or 'default'}"
    if vol_key not in PREV_VOLUMES:
        PREV_VOLUMES[vol_key] = {}

    if CREDENTIALS["client_id"] and CREDENTIALS["access_token"] and expiry != "DEMO-EXPIRY":
        url = "https://api-t1.fyers.in/data/options-chain-v3"
        headers = {"Authorization": f"{CREDENTIALS['client_id']}:{CREDENTIALS['access_token']}"}
        ts = EXPIRY_MAP.get(symbol, {}).get(expiry, "") if expiry else ""
        params = {
            "symbol": INDICES[symbol]["symbol"],
            "strikecount": 10,
            "timestamp": ts,
            "greeks": "1",
        }
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                r = await client.get(url, params=params, headers=headers)
                res = r.json()
                oc_list = res.get("data", {}).get("optionsChain", [])

                if oc_list:
                    mode = "LIVE"
                    step = INDICES[symbol]["step"]
                    strikes_dict: Dict[int, dict] = {}

                    for item in oc_list:
                        sp = item.get("strike_price", -1)
                        opt_type = item.get("option_type", "")
                        if sp == -1 or not opt_type:
                            spot = round(float(item.get("ltp", 0)), 2)
                            continue

                        strike_val = int(float(sp))
                        if strike_val not in strikes_dict:
                            strikes_dict[strike_val] = {"ce": {}, "pe": {}}

                        oi = int(item.get("oi", 0))
                        chg_oi = int(item.get("oich", 0))
                        vol = int(item.get("volume", 0))
                        ltp = round(float(item.get("ltp", 0)), 2)
                        p_chg = round(float(item.get("ltpch", 0)), 2)
                        delta = round(float(item.get("greeks", {}).get("delta", 0)), 2)

                        cache_id = f"{strike_val}_{opt_type}"
                        prev_v = PREV_VOLUMES[vol_key].get(cache_id)
                        vol_chg = max(0, vol - prev_v) if prev_v is not None else 0
                        PREV_VOLUMES[vol_key][cache_id] = vol

                        leg = {
                            "oi": oi, "chg_oi": chg_oi, "vol": vol, "vol_chg": vol_chg,
                            "ltp": ltp, "p_chg": p_chg, "delta": delta,
                            "buildup": get_buildup(p_chg, chg_oi), "is_surge": False
                        }

                        if opt_type == "CE":
                            strikes_dict[strike_val]["ce"] = leg
                            tot_ce_oi += oi
                            tot_ce_chg += chg_oi
                        elif opt_type == "PE":
                            strikes_dict[strike_val]["pe"] = leg
                            tot_pe_oi += oi
                            tot_pe_chg += chg_oi

                    atm = round(spot / step) * step
                    default_leg = {
                        "oi": 0, "chg_oi": 0, "vol": 0, "vol_chg": 0,
                        "ltp": 0, "p_chg": 0, "delta": 0, "buildup": "Neutral", "is_surge": False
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
        spot, atm, rows, tot_ce_oi, tot_pe_oi, tot_ce_chg, tot_pe_chg = generate_mock_data(symbol)

    # Identify Top Volume Surge Strikes (by vol_chg, fallback to total vol on first load)
    top_ce = None
    top_pe = None
    if rows:
        ce_has_chg = any(r["ce"]["vol_chg"] > 0 for r in rows)
        pe_has_chg = any(r["pe"]["vol_chg"] > 0 for r in rows)
        best_ce_row = max(rows, key=lambda r: r["ce"]["vol_chg"] if ce_has_chg else r["ce"]["vol"])
        best_pe_row = max(rows, key=lambda r: r["pe"]["vol_chg"] if pe_has_chg else r["pe"]["vol"])

        if best_ce_row["ce"]["vol"] > 0:
            best_ce_row["ce"]["is_surge"] = True
            top_ce = {
                "strike": best_ce_row["strike"],
                "vol": best_ce_row["ce"]["vol"],
                "vol_chg": best_ce_row["ce"]["vol_chg"],
            }
        if best_pe_row["pe"]["vol"] > 0:
            best_pe_row["pe"]["is_surge"] = True
            top_pe = {
                "strike": best_pe_row["strike"],
                "vol": best_pe_row["pe"]["vol"],
                "vol_chg": best_pe_row["pe"]["vol_chg"],
            }

    pcr = round(tot_pe_oi / tot_ce_oi, 2) if tot_ce_oi > 0 else 0
    oi_diff = tot_pe_chg - tot_ce_chg
    sentiment = "Bullish" if oi_diff > 0 and pcr >= 1.0 else ("Bearish" if oi_diff < 0 and pcr < 1.0 else "Sideways / Mixed")

    now_str = datetime.now().strftime("%H:%M:%S")
    TRENDING_HISTORY[symbol].append({
        "time": now_str,
        "ce_chg": tot_ce_chg,
        "pe_chg": tot_pe_chg,
        "diff": oi_diff,
        "spot": spot
    })
    TRENDING_HISTORY[symbol] = TRENDING_HISTORY[symbol][-60:]

    return {
        "mode": mode,
        "symbol": symbol,
        "spot": spot,
        "atm": atm,
        "pcr": pcr,
        "sentiment": sentiment,
        "volume_surge": {"ce": top_ce, "pe": top_pe},
        "totals": {
            "ce_oi": tot_ce_oi,
            "pe_oi": tot_pe_oi,
            "ce_chg": tot_ce_chg,
            "pe_chg": tot_pe_chg,
            "diff": oi_diff,
        },
        "rows": rows,
        "trending": TRENDING_HISTORY[symbol],
                        }
            
