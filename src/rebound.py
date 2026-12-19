"""Modul REBOUND: saham jenuh jual yang mulai menunjukkan dasar (beli saat pantulan, bukan saat meluncur).

Berbeda dari mesin skor tren (signals.py), modul ini mencari saham yang sudah turun tajam lalu
menunjukkan tanda pembalikan. Satu sinyal = semua syarat terpenuhi pada penutupan hari itu:

  1. Jenuh jual   : RSI14 pernah <= `rsi_max` dalam 5 hari terakhir DAN harga pernah >= `stretch_atr` ATR
                    di bawah EMA20 dalam 3 hari terakhir DAN turun >= `min_dd20` dari puncak 20 hari
  2. Konfirmasi   : `confirm` = "hi"   -> close di atas high hari sebelumnya (pembalikan jelas)
                               "soft" -> candle hijau, close naik, RSI naik
                               "none" -> tanpa konfirmasi (hanya untuk pembanding)
  3. Volume       : `cap_vol_min` > 0 -> ada hari turun berlonjak volume (capitulation) dalam 5 hari
  4. Bukan "pisau jatuh": harga tidak lebih dari `max_below_sma200` di bawah SMA200 (uptrend primer
                    belum rusak) dan tidak ada penurunan sehari >= `max_drop_1d` dalam 5 hari (berita buruk)
  5. Pasar        : `market_filter` none | sma200 (IHSG di atas SMA200)

Rencana trading: beli T+1 di pembukaan (batas kejar), cut loss di bawah dasar 5 hari, TP berdasarkan
kelipatan risiko (R), time-stop pendek. Backtest memakai simulator yang sama dengan horizon lain
(slippage, antrean limit, ARB, biaya, universe per tanggal).
Filter fundamental (ROE, pertumbuhan laba) hanya dipakai pada sinyal harian: arsip fundamental historis
belum ada, jadi tidak ikut backtest.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .sim import simulate_arr
from .utils import fnum, round_tick, tick_size

DEFAULTS = {
    "rsi_max": 35, "stretch_atr": 1.5, "min_dd20": 0.08,
    "confirm": "hi", "cap_vol_min": 0.0,
    "max_below_sma200": 0.30, "max_drop_1d": 0.09, "market_filter": "none",
    "chase_atr": 0.3, "sl_pad_atr": 0.25, "max_sl_pct": 0.08,
    "rr": [1.5, 2.5], "hold_max_days": 10,
}
MASK_KEYS = ("rsi_max", "stretch_atr", "min_dd20", "confirm", "cap_vol_min", "max_below_sma200",
             "max_drop_1d", "market_filter")


def params(cfg: dict, over: dict | None = None) -> dict:
    p = {**DEFAULTS, **((cfg.get("rebound") or {}).get("params") or {})}
    if over:
        p.update(over)
    return p


# =============================================================== fitur & sinyal (vektor per tanggal)
def features(d: pd.DataFrame) -> pd.DataFrame:
    c, o, h, l = d["Close"], d["Open"], d["High"], d["Low"]
    f = pd.DataFrame(index=d.index)
    f["rsi_min5"] = d["RSI14"].rolling(5, min_periods=5).min()
    f["stretch"] = ((d["EMA20"] - c) / d["ATR14"]).rolling(3, min_periods=3).max()
    f["dd20"] = c / h.rolling(20, min_periods=20).max() - 1
    down_vol = d["VOL_RATIO"].where(c < c.shift())
    f["cap_vol"] = down_vol.rolling(5, min_periods=1).max()
    f["confirm_hi"] = (c > h.shift()).astype(float)
    f["confirm_soft"] = ((c > o) & (c > c.shift()) & (d["RSI14"] > d["RSI14"].shift())).astype(float)
    f["low5"] = l.rolling(5, min_periods=5).min()
    f["worst1d5"] = d["CHG_1D"].rolling(5, min_periods=5).min()
    f["sma200_gap"] = c / d["SMA200"] - 1
    for m in ("ema20", "sma50", "sma200"):
        f[f"mkt_{m}"] = d[f"MKT_{m}"] if f"MKT_{m}" in d else np.nan
    return f


def entry_mask(f: pd.DataFrame, p: dict) -> pd.Series:
    ok = (f["rsi_min5"] <= p["rsi_max"]) & (f["stretch"] >= p["stretch_atr"]) & (f["dd20"] <= -p["min_dd20"])
    cf = p.get("confirm", "hi")
    if cf == "hi":
        ok &= f["confirm_hi"] > 0.5
    elif cf == "soft":
        ok &= f["confirm_soft"] > 0.5
    if (p.get("cap_vol_min") or 0) > 0:
        ok &= f["cap_vol"] >= p["cap_vol_min"]
    if p.get("max_below_sma200") is not None:
        ok &= f["sma200_gap"] >= -float(p["max_below_sma200"])
    if p.get("max_drop_1d"):
        ok &= f["worst1d5"] > -float(p["max_drop_1d"])
    mf = p.get("market_filter") or "none"
    if mf != "none":
        ok &= f[f"mkt_{mf}"] > 0.5
    return ok.fillna(False)


def rank_score(f: pd.DataFrame, p: dict) -> pd.Series:
    """0-100: makin jenuh, makin teregang dari EMA20, dan makin besar volume capitulation = makin tinggi."""
    a = ((p["rsi_max"] + 10 - f["rsi_min5"]) / 25).clip(0, 1)
    b = (f["stretch"] / 3).clip(0, 1)
    v = (f["cap_vol"].fillna(0) / 3).clip(0, 1)
    return (40 * a + 30 * b + 30 * v).round(1)


# =============================================================== rencana trading
def make_plan(row: dict, p: dict, fees: dict, texts: bool = True) -> dict | None:
    close, atr, low5 = fnum(row["Close"]), fnum(row["ATR14"]), fnum(row.get("low5"))
    if not close or not atr:
        return None
    entry = round_tick(close)
    entry_high = max(round_tick(close + p["chase_atr"] * atr, "down"), entry)
    base = min(low5, close - atr) if low5 else close - atr
    sl_raw = max(base - p["sl_pad_atr"] * atr, entry * (1 - p["max_sl_pct"]))
    sl = round_tick(sl_raw, "down")
    if sl > entry - 2 * tick_size(entry):
        sl = round_tick(entry - 2 * tick_size(entry), "down")
    risk = entry - sl
    rr1, rr2 = p["rr"]
    tp1 = round_tick(entry + rr1 * risk)
    tp2 = round_tick(entry + rr2 * risk)
    fb, fs = fees["buy"], fees["sell"]
    cost_in = entry * (1 + fb)
    loss = cost_in - sl * (1 - fs)

    def net_rr(tp):
        return (tp * (1 - fs) - cost_in) / loss if loss > 0 else float("nan")

    plan = {"entry": entry, "entry_low": entry, "entry_high": entry_high, "tp1": tp1, "tp2": tp2, "sl": sl,
            "tp1_pct": tp1 / entry - 1, "tp2_pct": tp2 / entry - 1, "sl_pct": sl / entry - 1,
            "rr1": net_rr(tp1), "rr2": net_rr(tp2), "max_hold_days": int(p["hold_max_days"]),
            "entry_mode": "open", "limit_days": 1, "trail_ma": 0, "market_exit": "none",
            "market_exit_ma": "sma50", "market_exit_confirm": 1}
    if texts:
        rp = lambda x: f"{x:,.0f}".replace(",", ".")  # noqa: E731
        plan.update({
            "hold": f"3-{int(p['hold_max_days'])} hari bursa",
            "when_buy": (f"Beli T+1 di sesi 1 (harga pembukaan), maksimal {rp(entry_high)}. Batal bila dibuka "
                         "di atas batas itu atau di bawah cut loss. Jangan menambah posisi saat harga turun."),
            "when_sell": (f"Jual 50% di TP1 lalu naikkan cut loss ke harga beli; sisanya di TP2. Cut loss di "
                          f"{rp(sl)} (di bawah dasar 5 hari). Time-stop: jual sisa setelah "
                          f"{int(p['hold_max_days'])} hari bursa. Ini perdagangan pantulan: jangan ditahan "
                          "sebagai investasi bila pantulan gagal."),
        })
    return plan


# =============================================================== backtest
def prepare(ind: dict[str, pd.DataFrame], prep: dict) -> dict:
    """Tambahkan fitur rebound ke `prep` hasil backtest.prepare (array harga sudah ada di sana)."""
    for t, it in prep.items():
        f = features(ind[t])
        it["rb_f"] = f
        it["rb_low5"] = f["low5"].to_numpy(dtype=float)
        it["rb_mask"] = {}
    return prep


def trades_for(prep: dict, p: dict, cfg: dict, detail: bool = False, baseline: bool = False) -> pd.DataFrame:
    from .backtest import realism
    fees = cfg["fees"]
    pit, exe = realism(cfg)
    rows = []
    for t, it in prep.items():
        if not pit and not it["current"]:
            continue
        ex = None
        if exe:
            ex = {"slip": exe["slip"], "slip_auction": exe["slip_auction"], "through": exe["through"]}
            if exe["arb"]:
                ex["lock_close"], ex["lock_open"] = it["lock_c"], it["lock_o"]
        n = len(it["Close"])
        if baseline:                                    # pembanding: beli tanpa syarat apa pun tiap 7 hari bursa
            okv = np.zeros(n, bool)
            okv[::7] = True
            score = np.zeros(n)
        else:
            key = tuple((k, str(p.get(k))) for k in MASK_KEYS)
            if key not in it["rb_mask"]:
                it["rb_mask"][key] = (entry_mask(it["rb_f"], p).to_numpy(),
                                      rank_score(it["rb_f"], p).fillna(0).to_numpy())
            okv, score = it["rb_mask"][key]
        if pit and it["elig"] is not None:
            okv = okv & it["elig"]
        prev = np.r_[False, okv[:-1]]
        events = np.where(okv & ~prev)[0]
        next_free = 0
        for pos in events:
            if pos < next_free or pos >= n - 1:
                continue
            row = {"Close": it["Close"][pos], "ATR14": it["ATR14"][pos], "low5": it["rb_low5"][pos]}
            plan = make_plan(row, p, fees, texts=False)
            if plan is None:
                continue
            res = simulate_arr(it["Open"], it["High"], it["Low"], it["Close"], int(pos), plan, fees, None, None, ex)
            next_free = res["exit_pos"] + 1
            if res["filled"] and "OPEN" not in res["outcome"]:
                r_ = {"ticker": t, "date": it["dates"][pos], "score": float(score[pos]), "ret": res["ret"],
                      "days": res["days"], "outcome": res["outcome"], "arb": res.get("arb_blocked", 0),
                      "current": it["current"]}
                if detail:
                    d_ = it["dates"]
                    r_.update({"entry_date": d_[res["entry_pos"]], "exit_date": d_[res["exit_pos"]],
                               "tp1_date": d_[res["tp1_pos"]] if res["tp1_pos"] is not None else pd.NaT,
                               "entry_px": res["entry_px"], "exit_px": res["exit_px"], "tp1_px": res["tp1_px"],
                               "sl": plan["sl"], "atr_pct": it["ATR14"][pos] / it["Close"][pos]})
                rows.append(r_)
            elif not res["filled"] and res["outcome"] == "BATAL":
                rows.append({"ticker": t, "date": it["dates"][pos], "score": float(score[pos]), "ret": np.nan,
                             "days": 0, "outcome": "BATAL", "arb": 0, "current": it["current"]})
    cols = ["ticker", "date", "score", "ret", "days", "outcome", "arb", "current"]
    if detail:
        cols += ["entry_date", "exit_date", "tp1_date", "entry_px", "exit_px", "tp1_px", "sl", "atr_pct"]
    return pd.DataFrame(rows, columns=cols)


# =============================================================== sinyal harian
def reasons(r: pd.Series, f: pd.Series, p: dict) -> list[str]:
    out = [f"RSI terendah 5 hari terakhir {f['rsi_min5']:.0f} (jenuh jual)",
           f"Harga sempat {f['stretch']:.1f} ATR di bawah EMA20 dan turun {abs(f['dd20']) * 100:.0f}% dari puncak 20 hari"]
    if f["confirm_hi"] > 0.5:
        out.append("Close di atas high kemarin (pembalikan terkonfirmasi)")
    elif f["confirm_soft"] > 0.5:
        out.append("Candle hijau, close naik & RSI naik (pembalikan awal)")
    if pd.notna(f["cap_vol"]) and f["cap_vol"] >= 1.5:
        out.append(f"Volume hari turun {f['cap_vol']:.1f}x rata-rata (kemungkinan capitulation)")
    return out


def fundamental_veto(fund: dict | None) -> str | None:
    """Hanya sinyal harian (tidak ikut backtest). None = lolos."""
    f = fund or {}
    roe, g = f.get("roe"), f.get("eps_growth")
    if roe is not None and roe <= 0:
        return "ROE negatif / nol"
    if g is not None and g < -0.5:
        return f"laba turun {abs(g) * 100:.0f}% YoY"
    return None


def scan(ind: dict[str, pd.DataFrame], funds: dict, names: dict, cfg: dict) -> list[dict]:
    """Kandidat rebound pada bar terakhir. Daftar kosong bila modul tidak aktif / tidak ada yang lolos."""
    rc = cfg.get("rebound") or {}
    if not rc.get("enabled", False):
        return []
    p = params(cfg)
    out = []
    for t, d in ind.items():
        if len(d) < 220:
            continue
        f = features(d)
        ok = entry_mask(f, p)
        if not bool(ok.iloc[-1]):
            continue
        last = d.iloc[-1]
        row = {"Close": last["Close"], "ATR14": last["ATR14"], "low5": f["low5"].iloc[-1]}
        plan = make_plan(row, p, cfg["fees"])
        if plan is None:
            continue
        veto = fundamental_veto((funds or {}).get(t))
        sc = float(rank_score(f, p).iloc[-1])
        out.append({"ticker": t, "code": t.replace(".JK", ""), "name": (names or {}).get(t),
                    "score": sc, "close": float(last["Close"]), "plan": plan,
                    "reasons": reasons(last, f.iloc[-1], p), "veto": veto,
                    "atr_pct": float(last["ATR14"] / last["Close"])})
    out.sort(key=lambda x: (x["veto"] is not None, -x["score"]))
    return out[: int(rc.get("max_listed", 15))]


# =============================================================== uji imbal hasil ke depan (tanpa aturan keluar)
FWD_DAYS = (5, 10, 20)


def forward_study(prep: dict, cfg: dict, variants: dict[str, dict], split: str) -> dict:
    """Mengisolasi sinyalnya: rata-rata return dari pembukaan T+1 ke close T+k (k = 5/10/20), tanpa TP/SL.
    Dibandingkan dengan semua hari yang memenuhi syarat universe (dipilih tiap 5 hari bursa).
    Hanya hari sinyal pertama (tepi naik). Dipisah in-sample / out-of-sample dan menurut posisi IHSG vs SMA200."""
    from .backtest import realism
    pit, _ = realism(cfg)
    cut = pd.Timestamp(split)
    base_p = params(cfg)

    def collect(maskfn):
        rows = []
        for t, it in prep.items():
            if not pit and not it["current"]:
                continue
            okv = maskfn(t, it)
            if pit and it["elig"] is not None:
                okv = okv & it["elig"]
            prev = np.r_[False, okv[:-1]]
            ev = np.where(okv & ~prev)[0]
            o, c = it["Open"], it["Close"]
            mk = it["rb_f"]["mkt_sma200"].to_numpy()
            for pos in ev:
                if pos + 1 >= len(o) or not np.isfinite(o[pos + 1]):
                    continue
                r = {"date": it["dates"][pos], "mkt_up": bool(mk[pos] > 0.5) if np.isfinite(mk[pos]) else None}
                for k in FWD_DAYS:
                    j = pos + 1 + k - 1
                    r[k] = c[j] / o[pos + 1] - 1 if j < len(c) and np.isfinite(c[j]) else np.nan
                rows.append(r)
        return pd.DataFrame(rows)

    def summarize(df: pd.DataFrame) -> dict:
        out = {}
        for name, sub in (("semua", df), ("in_sample", df[df["date"] < cut]), ("out_sample", df[df["date"] >= cut]),
                          ("ihsg_di_atas_sma200", df[df["mkt_up"] == True]),    # noqa: E712
                          ("ihsg_di_bawah_sma200", df[df["mkt_up"] == False])):  # noqa: E712
            row = {"n": int(len(sub))}
            for k in FWD_DAYS:
                x = sub[k].dropna()
                row[f"d{k}"] = ({"mean": float(x.mean()), "median": float(x.median()), "hit": float((x > 0).mean())}
                                if len(x) else None)
            out[name] = row
        return out

    res = {"semua_hari_layak": summarize(collect(lambda t, it: np.isin(np.arange(len(it["Close"])) % 5, 0)))}
    for name, over in variants.items():
        p = {**base_p, **over}

        def mf(t, it, p=p):
            key = tuple((k, str(p.get(k))) for k in MASK_KEYS)
            if key not in it["rb_mask"]:
                it["rb_mask"][key] = (entry_mask(it["rb_f"], p).to_numpy(), rank_score(it["rb_f"], p).fillna(0).to_numpy())
            return it["rb_mask"][key][0]
        res[name] = summarize(collect(mf))
    return res
