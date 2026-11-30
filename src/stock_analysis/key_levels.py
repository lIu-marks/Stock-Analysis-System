"""从已确认日 K 生成带证据的实际价格区间。"""

from dataclasses import asdict, dataclass
from math import isfinite
from statistics import mean, median

from .models import MARKET_TZ, DataError, validate_prices

VERSION = "1.0.0"


@dataclass(frozen=True)
class LevelConfig:
    bars: int = 250
    minimum_bars: int = 11
    swing_windows: tuple = (3, 5, 10, 20)
    platform_windows: tuple = (10, 20, 30)
    platform_amplitude: float = .08
    platform_edge_fraction: float = .20
    platform_drift_fraction: float = .65
    platform_atr_width: float = 8
    platform_tests: int = 2
    breakout_atr: float = .2
    breakout_volume: float = 1.3
    breakout_confirm_days: int = 2
    high_volume: float = 1.5
    volume_days: int = 20
    tick: float = .01
    cluster_atr: float = .25
    touch_reset_atr: float = .25
    reaction_days: int = 3
    reaction_atr_target: float = 2
    scoring_weights: tuple = (25, 25, 20, 15, 10, 5)
    points_per_touch: float = 5
    points_per_source: float = 5
    age_schedule: tuple = ((10, 10), (30, 7), (60, 4))
    older_points: float = 1
    cycle_points: tuple = (1, 3, 5)
    strength_thresholds: tuple = (80, 60, 40)
    minimum_score: float = 40
    volatility_multiples: tuple = (.5, 1., 1.5, 2.)
    validation_days: tuple = (1, 3, 5, 10, 20)

    def __post_init__(self):
        lengths = (self.bars, self.minimum_bars, self.volume_days, self.platform_tests,
                   self.breakout_confirm_days, self.reaction_days, *self.swing_windows,
                   *self.platform_windows, *self.validation_days)
        if (any(type(x) is not int or x <= 0 for x in lengths)
                or not self.swing_windows or not self.platform_windows or not self.validation_days
                or min(self.platform_windows) < 2 or len(self.scoring_weights) != 6
                or sum(self.scoring_weights) != 100 or any(x < 0 for x in self.scoring_weights)
                or len(self.volatility_multiples) != 4 or len(self.cycle_points) != 3
                or len(self.strength_thresholds) != 3 or self.tick <= 0 or self.reaction_atr_target <= 0
                or not 0 <= self.minimum_score <= 100
                or any(not isfinite(x) or x < 0 for x in (
                    self.platform_amplitude,self.platform_edge_fraction,self.platform_drift_fraction,
                    self.platform_atr_width,self.breakout_atr,self.breakout_volume,self.high_volume,
                    self.tick,self.cluster_atr,self.touch_reset_atr,*self.volatility_multiples,
                    self.points_per_touch,self.points_per_source,self.reaction_atr_target,self.older_points,
                )) or self.high_volume == 0):
            raise DataError("关键价位算法配置不合法")


def _candidate(bars, i, price, origin, period, confirmed=None, **details):
    return dict(price=price, source=origin, date=bars[i]["trade_date"], period=period,
                confirmed_on=bars[i if confirmed is None else confirmed]["trade_date"], **details)


def swings(bars, windows):
    found = {}
    for w in sorted(windows):
        for i in range(w, len(bars) - w):
            neighbors = bars[i-w:i] + bars[i+1:i+w+1]
            for field, compare in (("high", max), ("low", min)):
                price = bars[i][field]
                boundary = compare(x[field] for x in neighbors)
                if (price > boundary if field == "high" else price < boundary):
                    key = (i, field)
                    if key not in found:
                        found[key] = _candidate(bars, i, price, "swing", w, i+w,
                                                extreme=field, windows=[])
                    found[key]["windows"].append(w)
                    found[key]["period"] = w
    return list(found.values())


def _runs(flags):
    return sum(flag and (i == 0 or not flags[i-1]) for i, flag in enumerate(flags))


def volume_ratios(bars, days):
    out = [None] * len(bars)
    for i in range(days, len(bars)):
        avg = mean(b["volume"] for b in bars[i-days:i])
        if avg > 0:
            out[i] = bars[i]["volume"] / avg
    return out


def breakout(bars, start, lower, upper, atr, volume, p):
    for i in range(start, len(bars)):
        price = bars[i]["close"]
        sign = 1 if price > upper else (-1 if price < lower else 0)
        if not sign or atr[i] is None or volume[i] is None:
            continue
        edge = upper if sign > 0 else lower
        if sign * (price-edge) < p.breakout_atr * atr[i] or volume[i] < p.breakout_volume:
            continue
        after = bars[i+1:]
        failed = next((j for j, b in enumerate(after, i+1) if sign * (b["close"]-edge) <= 0), None)
        confirmed = i + p.breakout_confirm_days
        status = ("failed" if failed is not None else "effective" if confirmed < len(bars)
                  else "pending" if after else "initial")
        return dict(direction="up" if sign > 0 else "down", status=status, edge=edge,
                    date=bars[i]["trade_date"], position=i, volume_ratio=volume[i],
                    confirmed_on=bars[confirmed]["trade_date"] if confirmed < len(bars) and
                    (failed is None or confirmed < failed) else None,
                    failed_on=bars[failed]["trade_date"] if failed is not None else None,
                    retested=any(b["low"] <= edge <= b["high"] and sign * (b["close"]-edge) > 0 for b in after))
    return None


def platforms(bars, atr, volume, p):
    result = []
    for w in p.platform_windows:
        for i in range(w-1, len(bars)):
            part = bars[i-w+1:i+1]
            lower, upper = min(b["low"] for b in part), max(b["high"] for b in part)
            width = upper-lower
            if (not width or width/lower > p.platform_amplitude or atr[i] is None
                    or width > p.platform_atr_width * atr[i]
                    or abs(part[-1]["close"]-part[0]["close"]) > p.platform_drift_fraction*width):
                continue
            band = max(p.tick, p.platform_edge_fraction*width)
            top = _runs([b["high"] >= upper-band for b in part])
            bottom = _runs([b["low"] <= lower+band for b in part])
            if min(top, bottom) >= p.platform_tests:
                result.append(dict(lower=lower, upper=upper, days=w, upper_tests=top, lower_tests=bottom,
                                   start=part[0]["trade_date"], formed_on=part[-1]["trade_date"], position=i,
                                   breakout=breakout(bars, i+1, lower, upper, atr, volume, p)))
    return result


def cluster(candidates, tolerance):
    groups = []
    for candidate in sorted(candidates, key=lambda c: c["price"]):
        if not groups or candidate["price"] - groups[-1][0]["price"] > tolerance + 1e-10:
            groups.append([])
        groups[-1].append(candidate)
    return groups


def score(group, bars, atr, volume, direction, p):
    lo, hi = group[0]["price"], group[-1]["price"]
    touches, ready = [], True
    final_atr = atr[-1] if atr else None
    reset = max(p.tick, (final_atr or 0) * p.touch_reset_atr)
    for i, b in enumerate(bars):
        if b["low"] <= hi and b["high"] >= lo:
            if ready:
                touches.append(i)
                ready = False
        elif b["low"] > hi+reset or b["high"] < lo-reset:
            ready = True
    reactions, volumes = [], []
    for i in touches:
        if i+p.reaction_days >= len(bars) or not atr[i]:
            continue
        after = bars[i+1:i+p.reaction_days+1]
        move = (max(b["high"] for b in after)-hi if direction > 0
                else lo-min(b["low"] for b in after))
        reactions.append(max(0, move/atr[i]))
        if volume[i] is not None:
            defended = direction*(bars[i]["close"]-(hi if direction > 0 else lo)) >= 0
            volumes.append(min(1., volume[i]/p.high_volume) if defended and move > 0 else 0.)
    independent = {}
    for c in group:
        # 同一事件即使同时命中多种结构，也只占一个证据位置。
        independent.setdefault(c.get("event", c["date"]), set()).add(c["source"])
    matched = {}
    def assign(event, seen):
        for source in sorted(independent[event] - seen):
            seen.add(source)
            if source not in matched or assign(matched[source], seen):
                matched[source] = event
                return True
        return False
    for event in independent:
        assign(event, set())
    w = p.scoring_weights
    last = max([bars[i]["trade_date"] for i in touches] + [c["confirmed_on"] for c in group])
    age = sum(b["trade_date"] > last for b in bars)
    period = max(c["period"] for c in group)
    volume_points = volumes + [min(1., c["volume_ratio"]/p.high_volume) for c in group
                               if c.get("volume_ratio") and c["source"] == "breakout"]
    parts = dict(touches=min(w[0], len(touches)*p.points_per_touch),
                 reaction=min(w[1], mean(reactions)/p.reaction_atr_target*w[1]) if reactions else None,
                 confluence=min(w[2], len(matched)*p.points_per_source),
                 volume=mean(volume_points)*w[3] if volume_points else None,
                 recency=min(w[4], next((points for days, points in p.age_schedule if age < days), p.older_points)),
                 cycle=min(w[5], p.cycle_points[2 if period >= 20 else 1 if period >= 5 else 0]))
    earned = round(sum(x for x in parts.values() if x is not None), 2)
    missing = [k for k,v in parts.items() if v is None]
    a,b,c = p.strength_thresholds
    return dict(low=lo, high=hi, price=median(x["price"] for x in group),
                score=earned, strength="强" if earned >= a else "中" if earned >= b else "弱" if earned >= c else "不足",
                score_components=parts, missing_score_components=missing,
                available_weight=100-sum(weight for (key, _), weight in zip(parts.items(), w) if key in missing),
                sources=group, touch_count=len(touches), last_test=bars[touches[-1]]["trade_date"] if touches else None,
                last_evidence=last, period=period, valid_while="收盘不跌破区间下沿" if direction > 0 else "收盘不突破区间上沿")


def _align(actual, adjusted, tick):
    return all(abs(actual[k]-adjusted[k]) < tick/2 for k in ("open","high","low","close"))


def _valid(bar, symbol, adjust):
    try:
        validate_prices(*(bar[k] for k in ("open","high","low","close","volume","turnover")))
        return (bar["symbol"] == symbol and bar["adjust"] == adjust and bar["currency"] == "CNY"
                and bar["trade_time"].utcoffset() is not None and bar["updated_at"].utcoffset() is not None
                and bar["trade_time"].astimezone(MARKET_TZ).date() == bar["trade_date"]
                and min(bar[k] for k in ("open","high","low","close","volume","turnover")) > 0)
    except (KeyError, TypeError, AttributeError, ValueError, DataError):
        return False


def generate_trade_plan(symbol, trade_date, actual, adjusted, technical, *, config=None,
                        action_dates=None, calendar_missing=None, entry=None):
    p = config or LevelConfig()
    if entry is not None and (type(entry) not in (int,float) or not isfinite(entry) or entry <= 0):
        raise DataError("参考入场价须为正的有限数值")
    base = dict(symbol=symbol, trade_date=trade_date, algorithm_version=VERSION, price_basis="actual_trade_price",
                calculation_parameters=asdict(p), data_warnings=[], support=[None]*3, resistance=[None]*3,
                close=None, atr14=None, volatility_range={}, risk_metrics={}, candidate_details=[], scenarios={})
    warnings = base["data_warnings"]
    valid, bad = [], []
    for row in actual:
        day = row["trade_date"]
        if day <= trade_date:
            (valid if _valid(row,symbol,"none") else bad).append(row)
    if not valid or valid[-1]["trade_date"] != trade_date or any(
        a["trade_date"] >= b["trade_date"] for a,b in zip(valid,valid[1:])
    ) or any(row["trade_date"] == trade_date for row in bad):
        return {**base, "data_quality":"D", "data_warnings":["目标日实际行情缺失、异常或顺序冲突"]}
    close = valid[-1]["close"]
    base["close"] = close
    if bad:
        warnings.append(f"排除异常或零成交日K {len(bad)} 根，结构窗口止于其后")
    bars = valid[-p.bars:]
    base["available_bars"] = len(bars)
    adjusted_map = {r["trade_date"]:r for r in adjusted if r["trade_date"] <= trade_date and _valid(r,symbol,"forward")}
    anchor = adjusted_map.get(trade_date)
    aligned = anchor is not None and _align(bars[-1], anchor, p.tick)
    if not aligned:
        warnings.append("基准日复权锚无法确认等价，停用前复权 ATR 和 EXPMA 价位")
    daily = {r["trade_date"]:r["values"] for r in technical.get("daily",{}).get("rows",[]) if r["trade_date"] <= trade_date}
    cuts = [r["trade_date"] for r in bad] + list(calendar_missing or []) + [
        d for d in (action_dates or []) if d <= trade_date
    ]
    if aligned:
        mismatches = [r["trade_date"] for r in bars if (r["trade_date"] not in adjusted_map or
                      not _align(r,adjusted_map[r["trade_date"]],p.tick))]
        cuts.extend(mismatches)
    if cuts:
        boundary = max(cuts)
        action_only = boundary in (action_dates or ()) and boundary not in (
            set(calendar_missing or ()) | {r["trade_date"] for r in bad} | set(mismatches if aligned else ())
        )
        bars = [r for r in bars if r["trade_date"] > boundary or action_only and r["trade_date"] == boundary]
        warnings.append(f"历史结构以 {boundary} 为连续可比价格的切分边界")
    if action_dates is None:
        warnings.append("公司行动记录不可核验，跳空候选停用")
    if calendar_missing is None:
        warnings.append("交易日历覆盖未核验，连续性待确认")
    elif calendar_missing:
        warnings.append(f"近端窗口缺少 {len(calendar_missing)} 个预期交易日，停牌状态待核验")
    if base["available_bars"] < p.bars:
        warnings.append(f"实际有效日K {base['available_bars']}/{p.bars}")
    base["structural_bars"] = len(bars)
    base["structural_start"] = bars[0]["trade_date"] if bars else None
    atr = [daily.get(b["trade_date"],{}).get("atr14") if aligned else None for b in bars]
    last_atr = daily.get(trade_date,{}).get("atr14") if aligned else None
    base["atr14"] = last_atr
    base["adjusted_anchor_verified"] = aligned
    names = ("narrow","normal","extended","extreme")
    base["volatility_range"] = {n: [max(p.tick,close-k*last_atr), close+k*last_atr]
                                for n,k in zip(names,p.volatility_multiples)} if last_atr else {}
    if len(bars) < p.minimum_bars:
        warnings.append("连续可比结构样本不足")
    else:
        volume = volume_ratios(bars,p.volume_days)
        candidates = swings(bars,p.swing_windows)
        ranges = platforms(bars,atr,volume,p)
        base["platforms"] = ranges
        for platform in ranges:
            i = platform["position"]
            event = platform["breakout"]
            if event is None:
                for edge in ("lower","upper"):
                    candidates.append(_candidate(bars,i,platform[edge],"platform",platform["days"],edge=edge))
            elif event["status"] == "effective":
                candidates.append(_candidate(bars,event["position"],event["edge"],"breakout",platform["days"],
                                             event["position"]+p.breakout_confirm_days,
                                             event=platform["formed_on"], direction=event["direction"],
                                             volume_ratio=event["volume_ratio"]))
        for i,b in enumerate(bars):
            if volume[i] is not None and volume[i] >= p.high_volume:
                for k in ("high","low"):
                    candidates.append(_candidate(bars,i,b[k],"high_volume",1,extreme=k))
            if i and action_dates is not None and calendar_missing is not None and b["trade_date"] not in action_dates:
                prior = bars[i-1]
                gap = ((prior["high"],b["low"],"up") if b["low"] > prior["high"] else
                       (b["high"],prior["low"],"down") if b["high"] < prior["low"] else None)
                if gap:
                    lower,upper,direction = gap
                    filled = any(x["low"] <= lower if direction=="up" else x["high"] >= upper for x in bars[i+1:])
                    if not filled:
                        for price in (lower,upper):
                            candidates.append(_candidate(bars,i,price,"gap",1,direction=direction))
        tolerance = max(p.tick,p.cluster_atr*(last_atr or 0))
        dynamic = []
        if aligned:
            for label, periods in (("daily",(5,12,20,50,120)),("weekly",(12,50))):
                series = [r for r in technical.get(label,{}).get("rows",[]) if r["trade_date"] <= trade_date]
                if len(series) < 2 or (label=="daily" and series[-1]["trade_date"] != trade_date):
                    continue
                for period in periods:
                    value = series[-1]["values"].get(f"expma{period}")
                    prior = series[-2]["values"].get(f"expma{period}")
                    if value is None or prior is None or value <= 0:
                        continue
                    slope = value-prior
                    overlaps = any(abs(value-c["price"]) <= tolerance for c in candidates)
                    usable = overlaps and (close-value)*slope >= 0
                    dynamic.append(dict(cycle=label,period=period,price=value,slope=slope,
                                        deviation_pct=(close/value-1)*100,usable=usable,
                                        observed_on=series[-1]["trade_date"]))
                    if usable:
                        quote_price = round(round(value/p.tick)*p.tick, 10)
                        candidates.append(_candidate(bars,len(bars)-1,quote_price,"expma",
                                                     period*5 if label=="weekly" else period,cycle=label,
                                                     expma_period=period,event=series[-1]["trade_date"],slope=slope))
        base["dynamic_levels"] = dynamic
        # 同一事件同一价格的重复平台、均线和量价标记不重复聚合。
        unique = {}
        for c in candidates:
            key = (c["source"],c["date"],c["price"])
            if key not in unique or c["period"] > unique[key]["period"]:
                unique[key] = c
        for group in cluster(unique.values(),tolerance):
            lower,upper = group[0]["price"],group[-1]["price"]
            sign = 1 if upper < close else -1 if lower > close else 0
            scored = score(group,bars,atr,volume,sign or 1,p)
            scored["side"] = "support" if sign > 0 else "resistance" if sign < 0 else "contested"
            if not sign:
                scored.update(score=None,strength=None,valid_while="观察收盘离开争夺区间的方向")
            base["candidate_details"].append(scored)
        for side in ("support","resistance"):
            valid_levels = [c for c in base["candidate_details"] if c["side"]==side and c["score"]>=p.minimum_score]
            valid_levels.sort(key=lambda c: abs(close-(c["high"] if side=="support" else c["low"])))
            base[side] = (valid_levels+[None]*3)[:3]
    base["data_quality"] = "C" if len(bars)<p.minimum_bars or not last_atr else "B" if warnings else "A"
    _risk(base, entry, p)
    base["risk_metrics"]["volume_baseline"] = [b["volume"] for b in bars[-p.volume_days:]]
    return base


def _risk(plan, entry, p):
    close = plan["close"]
    s1,s2,s3 = plan["support"]
    r1,r2,r3 = plan["resistance"]
    stop = s1["low"] if s1 else None
    target = r1["high"] if r1 else None
    contested = [c for c in plan["candidate_details"] if c["side"]=="contested"]
    ratio = (target-entry)/(entry-stop) if entry is not None and stop is not None and target is not None and stop<entry<target else None
    plan["risk_metrics"] = dict(reference_entry=entry,target=target,short_invalid=stop,
                                 swing_invalid=s2["low"] if s2 else None,
                                 pivot=contested[0]["price"] if contested else None,
                                 upside_pct=(target/close-1)*100 if target else None,
                                 downside_pct=(1-stop/close)*100 if stop else None,reward_risk=ratio)
    plan["scenarios"] = {
        "strong": dict(close_above=target, volume_multiple=p.breakout_volume, next_level=r2["low"] if r2 else None,
                       failure_close_below=r1["low"] if r1 else None, confirmation_days=p.breakout_confirm_days),
        "neutral": dict(close_range=[stop,target] if stop is not None and target is not None else None),
        "weak": dict(close_below=stop,next_levels=[s2["high"] if s2 else None,s3["high"] if s3 else None]),
    }
