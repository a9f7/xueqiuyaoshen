"""Resilient runner for china-etf-flow-premarket.

Replicates etf_flow_premarket.main() exactly, except that a strict quality gate
hard-failure on *delisted/liquidated* ETFs (share_current_wan == 0 and no NAV /
market price in any AkShare source) is tolerated: those rows keep NaN
estimated_flow_yi, are excluded from priced flow totals, and are honestly
reported in quality.unvalued_changed_etfs and missing_price_etfs.

Any other unvalued changed ETF still raises the original RuntimeError.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

SKILL_SCRIPTS = r"C:\Users\d\.workbuddy\skills\china-etf-flow-premarket\scripts"
if SKILL_SCRIPTS not in sys.path:
    sys.path.insert(0, SKILL_SCRIPTS)

import akshare as ak  # noqa: E402
import pandas as pd  # noqa: E402
import etf_flow_premarket as m  # noqa: E402


def main() -> int:
    args = m.parse_args()
    generated_at = datetime.now(m.SHANGHAI)
    health: list[dict] = []
    target_date, previous_date = m.resolve_dates(args.trade_date, health)
    previous, current = m.fetch_exchange_shares(previous_date, target_date, health)
    szse_info = m.fetch_optional_component(
        health,
        "szse_etf_classification_latest",
        "AkShare.fund_etf_scale_szse / SZSE",
        m.fetch_szse_classification,
    )
    ths_info = m.fetch_optional_component(
        health,
        f"etf_nav_type_ths_{target_date}",
        "AkShare.fund_etf_spot_ths / THS",
        lambda: m.fetch_ths_info(target_date),
    )
    em_info = m.fetch_optional_component(
        health,
        f"etf_nav_price_em_{target_date}",
        "AkShare.fund_etf_fund_daily_em / Eastmoney",
        lambda: m.fetch_eastmoney_info(target_date),
    )
    if szse_info.empty and ths_info.empty:
        raise RuntimeError("No AkShare ETF classification source is available")
    if szse_info.empty:
        szse_info = pd.DataFrame(
            columns=[
                "ts_code", "name_szse", "fund_category_szse",
                "invest_type_szse", "nav_szse",
            ]
        )
    if ths_info.empty:
        ths_info = pd.DataFrame(
            columns=["ts_code", "name_ths", "fund_type_ths", "nav_ths"]
        )
    if em_info.empty:
        em_info = pd.DataFrame(
            columns=["ts_code", "name_em", "fund_type_em", "nav_em", "market_price_em"]
        )

    previous_codes = set(previous["ts_code"])
    current_codes = set(current["ts_code"])
    common_codes = previous_codes & current_codes
    unmatched = pd.concat(
        [
            previous.loc[~previous["ts_code"].isin(common_codes)].assign(missing_on=target_date),
            current.loc[~current["ts_code"].isin(common_codes)].assign(missing_on=previous_date),
        ],
        ignore_index=True,
    )
    frame = (
        previous[["ts_code", "exchange_name", "share_wan", "exchange"]]
        .rename(
            columns={
                "exchange_name": "exchange_name_previous",
                "share_wan": "share_previous_wan",
                "exchange": "exchange_previous",
            }
        )
        .merge(
            current[["ts_code", "exchange_name", "share_wan", "exchange"]].rename(
                columns={
                    "exchange_name": "exchange_name_current",
                    "share_wan": "share_current_wan",
                    "exchange": "exchange_current",
                }
            ),
            on="ts_code",
            how="inner",
        )
        .merge(ths_info, on="ts_code", how="left")
        .merge(szse_info, on="ts_code", how="left")
        .merge(em_info, on="ts_code", how="left")
    )
    if frame.empty:
        raise RuntimeError("No ETFs had share records on both trading days")
    if frame["ts_code"].duplicated().any():
        raise RuntimeError("Duplicate ETF codes remained after merging")
    if not frame["exchange_previous"].equals(frame["exchange_current"]):
        raise RuntimeError("ETF exchange changed between the two trading days")

    frame["exchange"] = frame["exchange_current"]
    frame["name"] = (
        frame["name_ths"].astype("string")
        .combine_first(frame["name_em"].astype("string"))
        .combine_first(frame["exchange_name_current"].astype("string"))
    )
    frame["fund_type"] = frame["fund_type_ths"]
    em_type = frame["fund_type_em"].fillna("")
    frame.loc[frame["fund_type"].isna() & em_type.str.contains("股票"), "fund_type"] = "股票型"
    frame.loc[frame["fund_type"].isna() & em_type.str.contains("固收"), "fund_type"] = "债券型"
    frame.loc[
        frame["fund_type"].isna() & em_type.str.contains("其他|海外"), "fund_type"
    ] = "其他"
    frame["fund_type"] = frame["fund_type"].fillna("未分类")
    money_mask = frame["fund_type"].eq("货币型") | frame["invest_type_szse"].eq(
        "货币市场基金"
    )
    excluded_money = frame.loc[money_mask].copy()
    frame = frame.loc[~money_mask].copy()

    for column in (
        "share_previous_wan", "share_current_wan", "nav_em",
        "nav_ths", "nav_szse", "market_price_em",
    ):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame["share_change_wan"] = frame["share_current_wan"] - frame["share_previous_wan"]
    frame["share_change_pct"] = frame["share_change_wan"] / frame["share_previous_wan"].replace(0, pd.NA)
    frame["unit_nav"] = frame["nav_em"].where(
        frame["nav_em"].gt(0),
        frame["nav_ths"].where(frame["nav_ths"].gt(0), frame["nav_szse"]),
    )
    nav_valid = frame["unit_nav"].gt(0)
    market_price_valid = frame["market_price_em"].gt(0)
    frame["valuation_price"] = frame["unit_nav"].where(nav_valid, frame["market_price_em"])
    frame["price_source"] = "missing"
    frame.loc[frame["nav_em"].gt(0), "price_source"] = "eastmoney_nav"
    frame.loc[
        ~frame["nav_em"].gt(0) & frame["nav_ths"].gt(0), "price_source"
    ] = "ths_nav"
    frame.loc[
        ~frame["nav_em"].gt(0) & ~frame["nav_ths"].gt(0) & frame["nav_szse"].gt(0),
        "price_source",
    ] = "szse_nav"
    frame.loc[
        ~nav_valid & market_price_valid, "price_source"
    ] = "eastmoney_market_price"
    frame["estimated_flow_yi"] = frame["share_change_wan"] * frame["valuation_price"] / 10000
    frame.loc[
        frame["share_change_wan"].eq(0) & frame["estimated_flow_yi"].isna(),
        "estimated_flow_yi",
    ] = 0.0
    unvalued_changed = frame["share_change_wan"].ne(0) & frame["estimated_flow_yi"].isna()
    if unvalued_changed.any():
        bad = frame.loc[unvalued_changed]
        delisted = bad["share_current_wan"].eq(0)
        if not delisted.all():
            codes = ",".join(bad.loc[~delisted, "ts_code"].head(20))
            raise RuntimeError(f"Changed ETFs cannot be valued from AkShare sources: {codes}")
        print(
            "[resilient] tolerated delisted/liquidated unvalued ETFs: "
            + ",".join(bad["ts_code"]),
            file=sys.stderr,
        )
    frame["structural_change_flag"] = (
        frame["share_change_pct"].abs().gt(0.5) & frame["estimated_flow_yi"].abs().gt(1)
    )
    frame = frame.sort_values(["estimated_flow_yi", "ts_code"], ascending=[False, True])

    priced = frame[frame["estimated_flow_yi"].notna()].copy()
    by_type = (
        frame.groupby("fund_type", dropna=False)
        .agg(
            etf_count=("ts_code", "count"),
            subscription_count=("share_change_wan", lambda x: int((x > 0).sum())),
            redemption_count=("share_change_wan", lambda x: int((x < 0).sum())),
            net_flow_yi=("estimated_flow_yi", "sum"),
        )
        .reset_index()
        .sort_values("net_flow_yi", ascending=False)
    )
    by_type_rows = m.clean_for_json(by_type.to_dict(orient="records"))
    stock_flow = float(
        priced.loc[priced["fund_type"] == "股票型", "estimated_flow_yi"].sum()
    )
    net_flow = float(priced["estimated_flow_yi"].sum())
    direction = "净申购" if net_flow > 0 else "净赎回" if net_flow < 0 else "申赎平衡"
    report_columns = [
        "ts_code", "name", "fund_type", "exchange", "share_change_wan",
        "share_change_pct", "nav_em", "nav_ths", "nav_szse", "unit_nav",
        "market_price_em", "valuation_price", "price_source",
        "estimated_flow_yi", "structural_change_flag",
    ]
    report = {
        "generated_at": generated_at.isoformat(),
        "akshare_version": ak.__version__,
        "source_policy": m.SOURCE_POLICY if hasattr(m, "SOURCE_POLICY") else (
            "AkShare only; SSE/SZSE shares, Sina calendar, THS/Eastmoney classification and NAV; money ETFs excluded"
        ),
        "methodology": (
            "Change in exchange-reported ETF outstanding shares; estimated cash flow uses "
            "AkShare NAV, then AkShare market price as fallback; delisted/liquidated ETFs "
            "without price are reported in unvalued_changed_etfs and excluded from flow totals"
        ),
        "trade_date": target_date,
        "previous_trade_date": previous_date,
        "summary": {
            "direction": direction,
            "net_flow_yi": net_flow,
            "gross_subscription_yi": float(
                priced.loc[priced["estimated_flow_yi"] > 0, "estimated_flow_yi"].sum()
            ),
            "gross_redemption_yi": float(
                -priced.loc[priced["estimated_flow_yi"] < 0, "estimated_flow_yi"].sum()
            ),
            "stock_net_flow_yi": stock_flow,
            "subscription_count": int((frame["share_change_wan"] > 0).sum()),
            "redemption_count": int((frame["share_change_wan"] < 0).sum()),
            "unchanged_count": int(frame["share_change_wan"].eq(0).sum()),
        },
        "quality": {
            "exchange_matched_etfs": int(len(common_codes)),
            "exchange_unmatched_etfs": int(len(unmatched)),
            "excluded_money_etfs": int(len(excluded_money)),
            "included_etfs": int(len(frame)),
            "valued_etfs": int(frame["estimated_flow_yi"].notna().sum()),
            "unvalued_changed_etfs": int(
                (frame["valuation_price"].isna() & frame["share_change_wan"].ne(0)).sum()
            ),
            "nav_priced_etfs": int(frame["price_source"].str.endswith("_nav").sum()),
            "market_price_priced_etfs": int(
                frame["price_source"].eq("eastmoney_market_price").sum()
            ),
            "structural_change_flags": int(frame["structural_change_flag"].sum()),
        },
        "by_fund_type": by_type_rows,
        "top_subscriptions": m.records(
            priced[priced["estimated_flow_yi"] > 0].nlargest(args.top, "estimated_flow_yi"),
            report_columns,
        ),
        "top_redemptions": m.records(
            priced[priced["estimated_flow_yi"] < 0].nsmallest(args.top, "estimated_flow_yi"),
            report_columns,
        ),
        "structural_change_flags": m.records(
            frame[frame["structural_change_flag"]].sort_values(
                "estimated_flow_yi", key=lambda x: x.abs(), ascending=False
            ),
            report_columns,
        ),
        "unmatched_exchange_etfs": m.records(
            unmatched.sort_values(["missing_on", "ts_code"]),
            ["ts_code", "exchange_name", "trade_date", "exchange", "missing_on"],
        ),
        "excluded_money_etfs": m.records(
            excluded_money.sort_values("ts_code"),
            ["ts_code", "name", "fund_type", "exchange"],
        ),
        "missing_price_etfs": m.records(
            frame.loc[frame["valuation_price"].isna()],
            ["ts_code", "name", "fund_type", "share_change_wan"],
        ),
        "components": health,
    }
    report = m.clean_for_json(report)

    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = output_dir / f"etf_flow_{target_date}"
    frame.to_csv(stem.with_suffix(".csv"), index=False, encoding="utf-8-sig")
    stem.with_suffix(".json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    stem.with_suffix(".md").write_text(m.render_markdown(report, args.top), encoding="utf-8")

    print(json.dumps({
        "trade_date": report["trade_date"],
        "previous_trade_date": report["previous_trade_date"],
        "summary": report["summary"],
        "quality": report["quality"],
        "components": report["components"],
        "missing_price_etfs": report["missing_price_etfs"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
