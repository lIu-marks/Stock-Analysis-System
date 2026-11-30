"""冻结预案、回读日K验证，并填充 V3.0 第十章。"""

import hashlib
import json
from datetime import date, datetime, timedelta
from pathlib import Path

from .key_levels import _valid
from .models import MARKET_TZ, DataError, stock_code
from .storage import _query_json


def save_plan(path, plan):
    if plan.get("data_quality") == "D":
        raise DataError("D 级数据不能归档预案")
    payload = _query_json(plan)
    try:
        with Path(path).open("x", encoding="utf-8") as out:
            json.dump({"sha256": hashlib.sha256(payload.encode()).hexdigest(),
                       "plan": json.loads(payload)}, out, ensure_ascii=False, indent=2)
    except FileExistsError:
        raise DataError("原始预案已存在，请使用新路径") from None


def read_plan(path):
    try:
        record = json.loads(Path(path).read_text(encoding="utf-8"))
        plan = record["plan"]
        if hashlib.sha256(_query_json(plan).encode()).hexdigest() != record["sha256"]:
            raise DataError("原始预案摘要不匹配")
        return plan
    except (ValueError, TypeError, KeyError):
        raise DataError("原始预案格式错误") from None


def _grade(side, level, bars):
    lower, upper = level["low"], level["high"]
    touches = [i for i,b in enumerate(bars) if b["low"] <= upper and b["high"] >= lower]
    breached = [i for i,b in enumerate(bars) if
                (b["close"] < lower if side == "support" else b["close"] > upper)]
    if not touches:
        return dict(state="失效" if breached else "未触发", touched=False)
    first = touches[0]
    bar = bars[first]
    ambiguous = bar["low"] < lower and bar["high"] > upper and first in breached
    if ambiguous:
        return dict(state="无法验证", touched=True, reason="同日跨越区间并收盘失效，日 K 无法恢复事件先后")
    prior_breach = any(i < first for i in breached)
    after = bars[first:]
    favorable = max((b["high"] - upper if side == "support" else lower - b["low"] for b in after[1:]),default=0)
    adverse = max((lower - b["low"] if side == "support" else b["high"] - upper for b in after[1:]),default=0)
    invalid = bool(breached)
    state = "失效" if invalid else "有效" if any(
        (b["close"] > upper if side == "support" else b["close"] < lower) for b in after[1:]
    ) else "触发"
    return dict(state=state, touched=True, mfe=None if prior_breach or len(after)==1 else max(0, favorable),
                mae=None if prior_breach or len(after)==1 else max(0, adverse))


def validate_plan(plan, expected_days, rows, actions=None):
    result = {}
    by_day = {b["trade_date"]: b for b in rows}
    expected = sorted(set(expected_days or []))
    day0 = date.fromisoformat(plan["trade_date"]) if isinstance(plan["trade_date"],str) else plan["trade_date"]
    expected = [day for day in expected if day > day0]
    for horizon in plan["calculation_parameters"]["validation_days"]:
        days = expected[:horizon]
        if expected_days is None or actions is None:
            result[str(horizon)] = {"state":"无法验证","reason":"缺少经核验的交易日历或公司行动"}
            continue
        if len(days) < horizon or any(day not in by_day or not _valid(by_day[day],plan["symbol"],"none") for day in days):
            result[str(horizon)] = {"state":"数据不足"}
            continue
        if any(day0 < date_ <= days[-1] for date_ in actions):
            result[str(horizon)] = {"state":"无法验证","reason":"期间发生除权，原始价位留存"}
            continue
        bars = [by_day[day] for day in days]
        levels = {}
        for side, label in (("support","S"),("resistance","R")):
            for i,level in enumerate(plan[side],1):
                if level is not None:
                    grade = _grade(side,level,bars)
                    levels[f"{label}{i}"] = {**grade,"side":side,"strength":level["strength"],
                                            "score":level["score"]}
        interval = plan["volatility_range"].get("normal")
        covered = sum(interval[0]<=b["low"] and b["high"]<=interval[1] for b in bars) / horizon if interval else None
        strong = plan["scenarios"].get("strong",{})
        threshold = strong.get("close_above")
        baselines = plan.get("risk_metrics",{}).get("volume_baseline",[])
        triggers = []
        incomplete_volume = False
        if threshold:
            for i,b in enumerate(bars):
                recent = (baselines + [prior["volume"] for prior in bars[:i]])[-plan["calculation_parameters"]["volume_days"]:]
                if b["close"] <= threshold:
                    continue
                if len(recent) < plan["calculation_parameters"]["volume_days"]:
                    incomplete_volume = True
                elif b["volume"] >= sum(recent)/len(recent)*strong["volume_multiple"]:
                    triggers.append(i)
            first = triggers[0] if triggers else None
            if first is None:
                state = "数据不足" if incomplete_volume else "未触发"
            elif any(b["close"] < strong["failure_close_below"] for b in bars[first+1:]):
                state = "失效"
            else:
                days_needed = strong["confirmation_days"]
                confirmed = False
                streak = 0
                for bar in bars[first+1:]:
                    streak = streak+1 if bar["close"] > threshold else 0
                    confirmed |= streak >= days_needed
                state = "有效" if confirmed else "触发"
        else:
            state = "无法验证"
        stop = plan["scenarios"].get("weak",{}).get("close_below")
        neutral = plan["scenarios"].get("neutral",{}).get("close_range")
        result[str(horizon)] = dict(state="已验证",through=days[-1],levels=levels,
                                    strength_results=summarize_levels(levels.values()),
                                    normal_range_coverage=covered,strong_breakout=state,
                                    fake_breakout_rate=(float(state=="失效") if state in ("有效","失效") else None),
                                    breakout_confirmation_rate=(float(state=="有效") if state in ("有效","失效") else None),
                                    weak_triggered=any(b["close"]<stop for b in bars) if stop else None,
                                    neutral_closes=sum(neutral[0]<=b["close"]<=neutral[1] for b in bars) if neutral else None)
    return result


def summarize_levels(levels):
    groups = {}
    for level in levels:
        key = f"{level['side']}/{level['strength']}"
        row = groups.setdefault(key,{"total":0,"touched":0,"effective":0,"unverifiable":0})
        row["total"] += 1
        row["touched"] += int(level["touched"])
        row["effective"] += int(level["state"]=="有效")
        row["unverifiable"] += int(level["state"]=="无法验证")
    for row in groups.values():
        row["touch_rate"] = row["touched"]/row["total"]
        tested = row["touched"]-row["unverifiable"]
        row["effective_rate"] = row["effective"]/tested if tested else None
    return groups


def verify_saved_plan(market, plan, end):
    symbol = stock_code(plan["symbol"])
    start = date.fromisoformat(plan["trade_date"])+timedelta(days=1)
    if type(end) is not date:
        raise DataError("验证截止日无效")
    now = datetime.now(MARKET_TZ)
    if end > now.date():
        raise DataError("验证截止日不能晚于当前日期")
    if start > end:
        return {str(h):{"state":"数据不足"} for h in plan["calculation_parameters"]["validation_days"]}
    if end == now.date() and now.hour < 15:
        end -= timedelta(days=1)
    if start > end:
        return {str(h):{"state":"数据不足"} for h in plan["calculation_parameters"]["validation_days"]}
    expected, actions, observed_at = market.key_level_context(symbol,start,end,now)
    if observed_at is None or observed_at.date() < end:
        actions = None
    rows = market.daily_as_of(symbol,start,end,"none",now)
    return validate_plan(plan,expected,rows,actions)


def _format(value):
    if value is None:
        return "N/A"
    if isinstance(value,(list,tuple)):
        return "–".join(_format(x) for x in value)
    return f"{value:.2f}" if isinstance(value,(int,float)) else str(value)


def render_chapter(plan, template):
    if plan.get("data_quality") == "D":
        raise DataError("D 级数据不能生成第十章")
    lines = template.split("## 第十章：明日交易预案",1)[1].split("## 报告结束",1)[0]
    lines = ("## 第十章：明日交易预案" + lines).splitlines()
    levels = {f"{prefix}{i}": level for prefix, side in (("S","support"),("R","resistance"))
              for i,level in enumerate(plan[side],1)}
    risk = plan["risk_metrics"]
    strong, neutral, weak = (plan["scenarios"][x] for x in ("strong","neutral","weak"))
    facts = {
        "明日参考运行区间": (plan["volatility_range"].get("normal"), "实际收盘价 ± ATR14，历史波动参考"),
        "强势观察区间": (strong["close_above"], "收盘突破 R1 上沿后观察"),
        "弱势观察区间": (weak["close_below"], "收盘跌破 S1 下沿后观察"),
        "多空转换参考位置": (risk["pivot"], "争夺区间代表价"),
        "趋势失效位置": (risk["swing_invalid"], "波段风险观察参考"),
        "潜在上行空间": (f"{_format(risk['upside_pct'])}%" if risk["upside_pct"] is not None else None, "相对实际收盘价"),
        "潜在下行风险": (f"{_format(risk['downside_pct'])}%" if risk["downside_pct"] is not None else None, "相对实际收盘价"),
        "参考风险收益比": (risk["reward_risk"], "使用明确参考价、目标价和失效价"),
    }
    s = lambda x: _format(levels[x]["price"] if levels[x] else None)
    condition = lambda value, word: f"收盘{word} {_format(value)} 元" if value is not None else "N/A，缺有效结构"
    bullets = iter([
        condition(strong["close_above"],"高于"),
        f"达到前 {plan['calculation_parameters']['volume_days']} 日均量的 {_format(strong['volume_multiple'])} 倍",
        _format(strong["close_above"]), _format(strong["next_level"]),
        condition(strong["failure_close_below"],"低于"),
        f"按后续 {strong['confirmation_days']} 个交易日收盘确认",
        _format(neutral["close_range"]), s("S1"),s("R1"),"观察成交量较前期是否收缩",
        "确认收盘离开观察区间的方向","收盘离开区间后重新核验",
        condition(weak["close_below"],"低于"),s("S2"),s("S3"),"N/A，下一段结构待确认",
        "观察日线 EXPMA12、EXPMA50 方向及量价变化", condition(risk["swing_invalid"],"低于"),
        "按已核验结构观察收盘与失效位置",
    ])
    checklist = iter(["观察收盘相对 S1 与 R1 的位置。","用前期均量核对量能。","结合可验证的日 K 量价。",
                      "从报告资金章节核对可用资金证据。","从报告消息章节核对披露事项。"])
    source_labels = {"swing":"波段","platform":"平台","breakout":"确认突破/跌破","gap":"缺口",
                     "high_volume":"高成交量日K","expma":"EXPMA"}
    for i,line in enumerate(lines):
        if line.startswith("| ") and "[ ]" in line:
            label = line.split("|")[1].strip()
            code = label.split()[0]
            if code in levels:
                level = levels[code]
                values = ["N/A","N/A","暂无达到阈值的结构","N/A"]
                if level:
                    values = [_format([level["low"],level["high"]]),
                              f"{(level['price']/plan['close']-1)*100:+.2f}%",
                              "、".join(sorted({source_labels[x["source"]] for x in level["sources"]})),
                              f"{level['strength']}，{level['score']:.2f} 分"]
            elif code == "P":
                values = [_format(plan["close"]),"0%","实际收盘价","基准"]
            else:
                value, note = facts[label]
                values = [_format(value),note]
            lines[i] = "| " + " | ".join([label,*values]) + " |"
        elif line.startswith("- ") and "：[填写]" in line:
            lines[i] = line.replace("[填写]", next(bullets))
        elif line[:3] in ("1. ","2. ","3. ","4. ","5. ") and line[3:4] == "[":
            lines[i] = line[:3] + next(checklist)
    lines.insert(2, f"> 关键价位算法 {plan['algorithm_version']}，基准日 {plan['trade_date']}，使用实际交易价格口径。")
    return "\n".join(lines).rstrip() + "\n"
