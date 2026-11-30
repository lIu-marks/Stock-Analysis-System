from datetime import date, datetime, time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from stock_analysis.key_levels import (
    LevelConfig, breakout, cluster, generate_trade_plan, platforms, score, swings, volume_ratios,
)
from stock_analysis.models import MARKET_TZ, DataError
from stock_analysis.plan_history import _grade, read_plan, render_chapter, save_plan, validate_plan


SYMBOL = "002709.SZ"


def bars(closes, adjust="none"):
    day = date(2026, 1, 5)
    out = []
    for close in closes:
        stamp = datetime.combine(day, time(15), MARKET_TZ)
        out.append(dict(symbol=SYMBOL, trade_date=day, trade_time=stamp, updated_at=stamp,
                        adjust=adjust, currency="CNY", open=close, close=close,
                        high=close+.2, low=close-.2, volume=1000, turnover=10000, source="hithink"))
        day += timedelta(days=1)
        while day.weekday() >= 5:
            day += timedelta(days=1)
    return out


def indicator_rows(rows, atr=1.0):
    return {"daily":{"rows":[{"trade_date":r["trade_date"], "values":{"atr14":atr,"expma12":10}}
                              for r in rows]}}


class KeyLevelTests(TestCase):
    def test_swings_confirm_late_and_deduplicate(self):
        rows = bars([10, 11, 12, 16, 12, 11, 10])
        self.assertEqual(swings(rows[:6], (3,)), [])
        high = swings(rows, (2,3))[0]
        self.assertEqual(high["windows"], [2,3])
        self.assertEqual(high["confirmed_on"], rows[5]["trade_date"])
        low = swings(bars([16, 14, 10, 14, 16]), (2,))[0]
        self.assertEqual(low["extreme"], "low")

    def test_platform_and_directional_breakouts(self):
        p = LevelConfig(platform_windows=(10,))
        rows = bars([10,10.35,10,10.35,10,10.35,10,10.35,10,10.1,11.2,11.3,11.4])
        vol = [2] * len(rows)
        atr = [1] * len(rows)
        candidate = platforms(rows,atr,vol,p)[0]
        self.assertEqual(candidate["breakout"]["status"], "effective")
        self.assertEqual(breakout(rows[:11],10,9.8,10.55,atr,vol,p)["status"], "initial")
        self.assertEqual(breakout(rows[:12],10,9.8,10.55,atr,vol,p)["status"], "pending")
        down = bars([10,9,8.9,8.8,10])
        signal = breakout(down,1,9.8,10.55,[1]*5,[2]*5,p)
        self.assertEqual((signal["direction"],signal["status"]),("down","failed"))
        self.assertEqual(platforms(bars([10+x*.03 for x in range(10)]),atr,vol,p), [])
        self.assertEqual(volume_ratios(rows, 2)[2], 1)

    def test_cluster_score_width_and_event_dedup(self):
        rows = bars([10,10,12,12,10,12,12,12])
        day = rows[0]["trade_date"]
        sources = [{"price":10+x,"source":source,"date":day,"confirmed_on":day,"period":5}
                   for x,source in ((0,"swing"),(.2,"high_volume"),(.4,"platform"))]
        groups = cluster(sources,.25)
        self.assertEqual([len(g) for g in groups],[2,1])
        data = score(groups[0],rows,[1]*len(rows),[None]*len(rows),1,LevelConfig())
        self.assertEqual(data["touch_count"],2)
        self.assertEqual(data["score_components"]["confluence"],5)
        self.assertIsNone(data["score_components"]["volume"])
        self.assertLess(data["available_weight"],100)

    def test_levels_sorted_and_n_a_without_evidence(self):
        rows = bars([10, 12, 9, 12, 9, 12, 9, 12, 9, 12, 10, 11, 10, 11, 10.5])
        adjusted = bars([r["close"] for r in rows], "forward")
        end = rows[-1]["trade_date"]
        result = generate_trade_plan(SYMBOL,end,rows,adjusted,indicator_rows(adjusted),
                                     config=LevelConfig(swing_windows=(1,),minimum_score=40),
                                     action_dates=set(),calendar_missing=set(),entry=10.5)
        for side in ("support","resistance"):
            prices = [abs(x["price"]-result["close"]) for x in result[side] if x]
            self.assertTrue(prices)
            self.assertEqual(prices, sorted(prices))
        self.assertIsNotNone(result["risk_metrics"]["reward_risk"])
        self.assertEqual(len(result["support"]),3)
        strict = generate_trade_plan(SYMBOL,end,rows,adjusted,indicator_rows(adjusted),
                                     config=LevelConfig(swing_windows=(1,),minimum_score=100),
                                     action_dates=set(),calendar_missing=set())
        self.assertEqual(strict["support"]+strict["resistance"],[None]*6)

    def test_adjustment_atr_and_future_dates(self):
        rows = bars([10]*20 + [12]*10)
        adjusted = bars([10]*20 + [12]*10,"forward")
        end = rows[21]["trade_date"]
        event = rows[20]["trade_date"]
        opts = dict(action_dates={event},calendar_missing=set())
        cropped = generate_trade_plan(SYMBOL,end,rows[:22],adjusted[:22],indicator_rows(adjusted[:22]),**opts)
        full = generate_trade_plan(SYMBOL,end,rows,adjusted,indicator_rows(adjusted),**opts)
        self.assertEqual(full,cropped)
        self.assertEqual(full["volatility_range"]["normal"], [11,13])
        self.assertEqual(full["structural_start"],event)
        self.assertEqual(full["support"],[None]*3)
        adjusted[21]["close"] = 11.8
        rejected = generate_trade_plan(SYMBOL,end,rows,adjusted,indicator_rows(adjusted),**opts)
        self.assertIsNone(rejected["atr14"])
        self.assertFalse(rejected["adjusted_anchor_verified"])

    def test_suspension_and_anomalous_target(self):
        rows = bars([10]*14)
        rows[8]["volume"] = 0
        end = rows[-1]["trade_date"]
        plan = generate_trade_plan(SYMBOL,end,rows,[],{},calendar_missing={rows[10]["trade_date"]})
        self.assertEqual(plan["structural_bars"],3)
        self.assertEqual(plan["data_quality"],"C")
        rows[-1]["high"] = -1
        plan = generate_trade_plan(SYMBOL,end,rows,[],{})
        self.assertEqual(plan["data_quality"],"D")

    def test_true_gap_and_corporate_action_exclusion(self):
        actual = bars([10]*13 + [12]*13)
        adjusted = bars([r["close"] for r in actual], "forward")
        date_ = actual[-1]["trade_date"]
        event = actual[13]["trade_date"]
        ordinary = generate_trade_plan(SYMBOL,date_,actual,adjusted,indicator_rows(adjusted),
                                       action_dates=set(),calendar_missing=set())
        self.assertTrue(any(c["source"]=="gap" for group in ordinary["candidate_details"] for c in group["sources"]))
        ex_rights = generate_trade_plan(SYMBOL,date_,actual,adjusted,indicator_rows(adjusted),
                                        action_dates={event},calendar_missing=set())
        self.assertFalse(any(c["source"]=="gap" for group in ex_rights["candidate_details"] for c in group["sources"]))

    def test_validation_no_intraday_order_and_frozen_snapshot(self):
        rows = bars([10,10.25,10.6,10.7])
        level = dict(low=9.9,high=10.1,price=10,strength="中",score=65,sources=[{"source":"swing"}])
        ambiguous = {**rows[0],"low":9.8,"high":10.2,"close":9.8}
        self.assertEqual(_grade("support",level,[ambiguous])["state"],"无法验证")
        plan = generate_trade_plan(SYMBOL,rows[0]["trade_date"],rows[:1],[],{},action_dates=set())
        plan["support"][0] = level
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/"plan.json"
            save_plan(path,plan)
            with self.assertRaises(DataError):
                save_plan(path,plan)
            frozen = read_plan(path)
            outcomes = validate_plan(frozen,[r["trade_date"] for r in rows[1:]],rows[1:],set())
            self.assertEqual(outcomes["3"]["levels"]["S1"]["state"], "有效")
            self.assertEqual(outcomes["5"]["state"], "数据不足")
            gap = validate_plan(frozen,[r["trade_date"] for r in rows[1:]],rows[2:],set())
            self.assertEqual(gap["1"]["state"], "数据不足")
            action = validate_plan(frozen,[r["trade_date"] for r in rows[1:]],rows[1:],{rows[2]["trade_date"]})
            self.assertEqual(action["3"]["state"], "无法验证")
            revised_text = path.read_text(encoding="utf-8").replace("65", "99")
            path.write_text(revised_text,encoding="utf-8")
            with self.assertRaises(DataError):
                read_plan(path)
        template = Path("skill/盘后研判模版 V3.0.md").read_text(encoding="utf-8")
        self.assertIn("| S1 第一支撑位 | 9.90–10.10",render_chapter(plan,template))
