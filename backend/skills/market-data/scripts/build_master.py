# -*- coding: utf-8 -*-
"""合并生成主表 + 月末面板 + 分项 CSV + XLSX + 校验统计（写入本地行情库）。

输入：raw/tencent/quotes_all.csv、raw/tencent_qfq/quotes_qfq_all.csv、
      raw/ifind/sbs_ifind_long.csv、raw/ifind/ahp_ifind_long.csv、
      raw/southbound_em_all.csv、raw/fx_currency_boc_safe.csv
输出：ah_daily_master.csv（股票-日）、ah_monthly_monthend.csv（股票-月，月末对齐）、
      ah_quotes_daily.csv、sbs_daily.csv、ah_premium_daily.csv、AH日序列.xlsx、
      meta/validation_summary.json、meta/validation_panel_sbs.csv、meta/jump_flags.csv
"""
import json
import os
import sys

import warnings

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore", category=FutureWarning)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import LIB, META, RAW, STOCKS  # noqa: E402

START = "2024-01-02"
ORDER = ["date", "name", "code_a", "code_h", "group", "a_traded", "h_traded", "both_traded",
         "sbs_pct", "sbs_src", "sbs_ifind", "sbs_em", "sbs_em_total_ratio", "sbs_hold_shares",
         "ah_premium_pct", "prem_calc_pct", "prem_gap_pp", "prem_valid", "ahp_ifind_raw", "hkd_cny", "fx_implied_med",
         "a_open", "a_high", "a_low", "a_close", "a_volume", "a_amount", "a_turnover_pct", "ret_a_pct",
         "h_open", "h_high", "h_low", "h_close", "h_volume", "ret_h_pct",
         "d_sbs_pp", "d_prem_pp", "a_close_ifind", "a_close_qfq", "h_close_qfq"]
CODE = {n: (v[0], v[1]) for n, v in STOCKS.items()}
GROUP = {n: v[2] for n, v in STOCKS.items()}


def _read_csv(path, **kw):
    return pd.read_csv(path, dtype={"date": str}, **kw)


def main():
    os.makedirs(META, exist_ok=True)
    q = _read_csv(os.path.join(RAW, "tencent", "quotes_all.csv"))
    qq = _read_csv(os.path.join(RAW, "tencent_qfq", "quotes_qfq_all.csv")).rename(columns={"close": "close_qfq"})
    q = q.merge(qq[["leg", "code", "date", "close_qfq"]], on=["leg", "code", "date"], how="left")
    END = str(q["date"].max())

    a = q[q.leg == "A"].rename(columns={c: "a_" + c for c in ["open", "high", "low", "close", "volume", "close_qfq"]})
    h = q[q.leg == "H"].rename(columns={c: "h_" + c for c in ["open", "high", "low", "close", "volume", "close_qfq"]})
    a = a[["name", "date", "a_open", "a_high", "a_low", "a_close", "a_volume", "a_close_qfq"]].copy()
    h = h[["name", "date", "h_open", "h_high", "h_low", "h_close", "h_volume", "h_close_qfq"]].copy()
    a["a_traded"] = a["a_volume"].fillna(0) > 0
    h["h_traded"] = h["h_volume"].fillna(0) > 0

    sbs_if = _read_csv(os.path.join(RAW, "ifind", "sbs_ifind_long.csv")).dropna(subset=["sbs_ifind"])[["date", "name", "sbs_ifind"]]
    ahp_fp = os.path.join(RAW, "ifind", "ahp_ifind_long.csv")
    ahp_cols = ["date", "name", "ahp_ifind", "a_close_ifind", "a_volume_ifind", "a_amount_ifind", "a_turnover_ifind"]
    if os.path.exists(ahp_fp):
        ahp = _read_csv(ahp_fp).dropna(subset=["ahp_ifind"]).drop_duplicates(subset=["date", "name"], keep="last")[ahp_cols]
    else:
        ahp = pd.DataFrame(columns=ahp_cols)

    em = pd.read_csv(os.path.join(RAW, "southbound_em_all.csv"), dtype={"SECURITY_CODE": str})
    em["date"] = em["TRADE_DATE"].str[:10]
    em = em.rename(columns={"HOLD_SHARES": "sbs_hold_shares", "HOLD_SHARES_RATIO": "sbs_em",
                            "TOTAL_SHARES_RATIO": "sbs_em_total_ratio"})[["date", "name", "sbs_hold_shares", "sbs_em", "sbs_em_total_ratio"]]
    for c in ["sbs_hold_shares", "sbs_em", "sbs_em_total_ratio"]:
        em[c] = pd.to_numeric(em[c], errors="coerce")

    frames = []
    for name in STOCKS:
        da = a[a.name == name]
        dh = h[h.name == name]
        start = max(START, dh["date"].min()) if len(dh) else START
        dates = sorted(d for d in (set(da["date"]) | set(dh["date"])) if START <= d <= END and d >= start)
        df = pd.DataFrame({"date": dates, "name": name})
        df = df.merge(da.drop(columns=["name"]), on="date", how="left").merge(dh.drop(columns=["name"]), on="date", how="left")
        df["a_traded"] = df["a_traded"].fillna(False).astype(bool)
        df["h_traded"] = df["h_traded"].fillna(False).astype(bool)
        df["both_traded"] = df["a_traded"] & df["h_traded"]
        frames.append(df)
    p = pd.concat(frames, ignore_index=True)
    p = p.merge(sbs_if, on=["date", "name"], how="left").merge(em, on=["date", "name"], how="left").merge(ahp, on=["date", "name"], how="left")
    p = p.sort_values(["name", "date"]).reset_index(drop=True)

    # 前复权收益（各自交易日序列）
    p["ret_a_pct"] = np.nan
    p["ret_h_pct"] = np.nan
    for _name, idx in p.groupby("name").groups.items():
        sub = p.loc[idx]
        ra = sub.dropna(subset=["a_close_qfq"]).set_index("date")["a_close_qfq"].pct_change() * 100
        rh = sub.dropna(subset=["h_close_qfq"]).set_index("date")["h_close_qfq"].pct_change() * 100
        p.loc[idx, "ret_a_pct"] = sub["date"].map(ra).values
        p.loc[idx, "ret_h_pct"] = sub["date"].map(rh).values

    # 隐含汇率（诊断用）
    v = p[p.both_traded & p.ahp_ifind.notna() & p.h_close.notna() & (p.h_close > 0) & p.a_close_ifind.notna()].copy()
    v["fx_imp"] = v["a_close_ifind"] / (v["h_close"] * (1 + v["ahp_ifind"] / 100))
    v = v[(v.fx_imp > 0.80) & (v.fx_imp < 1.00)]
    fx = v.groupby("date")["fx_imp"].agg(fx_implied_med="median", fx_n="count").reset_index()
    p = p.merge(fx, on="date", how="left")
    p["fx_n"] = p["fx_n"].fillna(0).astype(int)

    # 官方汇率：央行人民币中间价「港元」（100 港元兑人民币）
    fxo = pd.read_csv(os.path.join(RAW, "fx_currency_boc_safe.csv"))
    fxo["date"] = fxo["日期"].astype(str).str[:10]
    fxo["hkd_cny"] = pd.to_numeric(fxo["港元"], errors="coerce") / 100.0
    fxo = fxo.dropna(subset=["hkd_cny"])[["date", "hkd_cny"]].drop_duplicates("date").sort_values("date")
    ad = pd.DataFrame({"date": sorted(p["date"].unique())}).merge(fxo, on="date", how="left")
    ad["hkd_cny"] = ad["hkd_cny"].ffill().bfill()
    p = p.merge(ad[["date", "hkd_cny"]], on="date", how="left")

    p["ahp_ifind_raw"] = p["ahp_ifind"]
    p["ah_premium_pct"] = np.where(p.both_traded, p["ahp_ifind"], np.nan)
    p["prem_calc_pct"] = np.where(p.both_traded & p.h_close.notna() & (p.h_close > 0),
                                   (p["a_close"] / (p["h_close"] * p["hkd_cny"]) - 1) * 100, np.nan)
    p["prem_gap_pp"] = p["ah_premium_pct"] - p["prem_calc_pct"]
    p["prem_valid"] = (p.both_traded & p["ahp_ifind"].notna()).astype(bool)
    p["sbs_pct"] = p["sbs_ifind"].where(p["sbs_ifind"].notna(), p["sbs_em"])
    p["sbs_src"] = np.where(p["sbs_ifind"].notna(), "ifind", np.where(p["sbs_em"].notna(), "em", ""))

    # A 股成交量统一为股（主板/创业板腾讯返回手×100；科创板 688 已是股）
    is_star = p["name"].isin(["中芯国际"])
    p["a_volume"] = p["a_volume"] * np.where(is_star, 1.0, 100.0)
    p["a_amount"] = p["a_amount_ifind"]
    p["a_turnover_pct"] = p["a_turnover_ifind"]
    _chk = p.dropna(subset=["a_volume", "a_volume_ifind"]).copy()
    _chk["_r"] = _chk["a_volume_ifind"] / _chk["a_volume"]

    # 差分（按各自非空序列，不跨缺口）
    p["d_sbs_pp"] = np.nan
    p["d_prem_pp"] = np.nan
    for _name, idx in p.groupby("name").groups.items():
        sub = p.loc[idx]
        s = sub.dropna(subset=["sbs_pct"]).set_index("date")["sbs_pct"].diff()
        r = sub.dropna(subset=["ah_premium_pct"]).set_index("date")["ah_premium_pct"].diff()
        p.loc[idx, "d_sbs_pp"] = sub["date"].map(s).values
        p.loc[idx, "d_prem_pp"] = sub["date"].map(r).values

    p["code_a"] = p["name"].map(lambda n: CODE[n][0])
    p["code_h"] = p["name"].map(lambda n: CODE[n][1])
    p["group"] = p["name"].map(GROUP)
    for c in ORDER:
        if c not in p.columns:
            p[c] = np.nan
    p = p[ORDER].sort_values(["name", "date"]).reset_index(drop=True)

    # 分母跳变检测
    p["sbs_base_implied"] = np.nan
    p["sbs_jump_flag"] = False
    for _name, idx in p.groupby("name").groups.items():
        sub = p.loc[idx].dropna(subset=["sbs_pct"]).copy()
        if sub.empty:
            continue
        sub["base"] = sub["sbs_hold_shares"] / (sub["sbs_pct"] / 100.0)
        sub["d_ratio"] = sub["sbs_pct"].diff().abs()
        sub["d_base_rel"] = (sub["base"] / sub["base"].shift(1) - 1).abs()
        sub["d_sh_rel"] = (sub["sbs_hold_shares"] / sub["sbs_hold_shares"].shift(1) - 1).abs()
        flag = (sub["d_base_rel"] > 0.05) & (sub["d_ratio"] > 1.0) & (sub["d_sh_rel"] < 0.05)
        p.loc[sub.index, "sbs_base_implied"] = sub["base"]
        p.loc[sub.index, "sbs_jump_flag"] = flag.fillna(False).astype(bool)

    # 月末对齐面板
    p["ym"] = p["date"].str[:7]
    me = p[p.both_traded].sort_values("date").groupby(["name", "ym"], as_index=False).tail(1).copy()
    me = me[["name", "ym", "date", "a_close", "h_close", "ah_premium_pct", "prem_calc_pct", "hkd_cny"]].rename(columns={"date": "prem_date"})
    sbsm = p.dropna(subset=["sbs_pct"]).sort_values("date").groupby(["name", "ym"], as_index=False).tail(1).copy()
    sbsm = sbsm[["name", "ym", "date", "sbs_pct", "sbs_hold_shares", "sbs_jump_flag"]].rename(
        columns={"date": "sbs_date", "sbs_pct": "sbs_pct_me", "sbs_hold_shares": "hold_shares_me"})
    mm = me.merge(sbsm, on=["name", "ym"], how="outer").sort_values(["name", "ym"])
    mm["d_sbs_pp"] = mm.groupby("name")["sbs_pct_me"].diff()
    mm["d_prem_pp"] = mm.groupby("name")["ah_premium_pct"].diff()
    mm["group"] = mm["name"].map(GROUP)
    mm = mm[["name", "group", "ym", "sbs_date", "sbs_pct_me", "d_sbs_pp", "prem_date", "ah_premium_pct", "d_prem_pp",
             "a_close", "h_close", "hkd_cny", "hold_shares_me", "sbs_jump_flag"]]

    # 写文件（原子替换）
    def _to_csv(df, name, **kw):
        tmp = os.path.join(LIB, name + ".tmp")
        df.to_csv(tmp, index=False, encoding="utf-8-sig", **kw)
        os.replace(tmp, os.path.join(LIB, name))

    _to_csv(mm, "ah_monthly_monthend.csv")
    _to_csv(p, "ah_daily_master.csv")
    _to_csv(p[["date", "name", "group", "a_open", "a_high", "a_low", "a_close", "a_volume", "a_close_qfq", "ret_a_pct",
               "h_open", "h_high", "h_low", "h_close", "h_volume", "h_close_qfq", "ret_h_pct"]], "ah_quotes_daily.csv")
    _to_csv(p[["date", "name", "sbs_pct", "sbs_src", "sbs_ifind", "sbs_em", "sbs_em_total_ratio", "sbs_hold_shares", "d_sbs_pp"]], "sbs_daily.csv")
    _to_csv(p[["date", "name", "ah_premium_pct", "prem_calc_pct", "prem_gap_pp", "prem_valid", "ahp_ifind_raw", "hkd_cny", "d_prem_pp"]], "ah_premium_daily.csv")

    xlsx_tmp = os.path.join(LIB, "AH日序列.tmp.xlsx")
    with pd.ExcelWriter(xlsx_tmp, engine="openpyxl") as xw:
        p.to_excel(xw, sheet_name="master", index=False)
        p.groupby("name").agg(首日=("date", "min"), 末日=("date", "max"), 行数=("date", "size"),
                              持股非空=("sbs_pct", lambda s: s.notna().sum()),
                              溢价非空=("ah_premium_pct", lambda s: s.notna().sum()),
                              双边交易=("both_traded", "sum")).reset_index().to_excel(xw, sheet_name="coverage", index=False)
    os.replace(xlsx_tmp, os.path.join(LIB, "AH日序列.xlsx"))

    # 校验统计
    val = {"generated_at": __import__("config").now_str(), "rows": int(len(p)), "date_min": str(p.date.min()), "date_max": END,
           "names": sorted(p.name.unique().tolist()),
           "coverage": p.groupby("name").agg(rows=("date", "size"), first=("date", "min"), last=("date", "max"),
                                             sbs=("sbs_pct", lambda s: int(s.notna().sum())),
                                             prem=("ah_premium_pct", lambda s: int(s.notna().sum())),
                                             both=("both_traded", "sum")).reset_index().to_dict("records"),
           "sbs_src": p.sbs_src.value_counts().to_dict(),
           "premium_check": {"n": int(p.prem_gap_pp.notna().sum()),
                             "gap_abs_median_pp": float(p.prem_gap_pp.abs().median()),
                             "gap_abs_p99_pp": float(p.prem_gap_pp.abs().quantile(0.99)),
                             "gap_abs_max_pp": float(p.prem_gap_pp.abs().max()),
                             "implied_fx_median": float(fx.fx_implied_med.median()),
                             "implied_fx_min": float(fx.fx_implied_med.min()),
                             "implied_fx_max": float(fx.fx_implied_med.max()), "fx_days": int(len(fx))},
           "volume_unit_check": {"n": int(len(_chk)), "ratio_median": round(float(_chk["_r"].median()), 4) if len(_chk) else None,
                                 "ratio_p1": round(float(_chk["_r"].quantile(0.01)), 3) if len(_chk) else None,
                                 "ratio_p99": round(float(_chk["_r"].quantile(0.99)), 3) if len(_chk) else None}}
    if "sbs_em" in p.columns and "sbs_ifind" in p.columns:
        ov = p.dropna(subset=["sbs_ifind", "sbs_em"])
        val["ifind_vs_em"] = {"n": int(len(ov)), "abs_diff_median": float((ov.sbs_ifind - ov.sbs_em).abs().median()),
                              "abs_diff_max": float((ov.sbs_ifind - ov.sbs_em).abs().max()),
                              "by_name": {k: {"n": int(len(g)), "max_abs": round(float((g.sbs_ifind - g.sbs_em).abs().max()), 3)}
                                          for k, g in ov.groupby("name")}}
    jf = p[p.sbs_jump_flag == True][["name", "date", "sbs_ifind", "sbs_em", "sbs_hold_shares", "sbs_base_implied"]]  # noqa: E712
    jf.to_csv(os.path.join(META, "jump_flags.csv"), index=False, encoding="utf-8-sig")
    val["jump_flags"] = jf.to_dict("records")
    with open(os.path.join(META, "validation_summary.json"), "w", encoding="utf-8") as f:
        json.dump(val, f, ensure_ascii=False, indent=1, default=str)
    print(json.dumps({k: val[k] for k in ("rows", "date_min", "date_max", "premium_check", "sbs_src")}, ensure_ascii=False))
    print(pd.DataFrame(val["coverage"]).to_string())
    return val


if __name__ == "__main__":
    main()
