"""V2 request-time intent and bounded freshness adjustment."""
from datetime import date, timedelta
import re

# The date of the request, the corpus cutoff and post timestamps are independent.
REALTIME = re.compile(r"实时|今天|今日|明天|明日|后天|现在|当前|此刻|当天还有|有货|库存|现货|余票|到手价|还剩|最[新近]|这周|本周")
VOLATILE = re.compile(r"票价|门票|预约|营业|开放时间|闭园|停运|列车时刻|班次|放票|收费|价格|售价|政策|规定|限行|停车费")
STABLE = re.compile(r"食谱|配方|做法|烘焙|面粉|吐司|烤箱|空气炸锅|食材|腌|焯|几克|用量|调温|炒|蛋糕|"
                    r"上妆|色调|色号|质地|显色|收纳|陪伴|习惯|共读|作业|游戏|早教|玩具|清洁")
PENALTY = {"stable": 0.02, "general": 0.08, "volatile": 0.24}


def freshness_policy(query):
    if REALTIME.search(query) or VOLATILE.search(query):
        return "volatile"
    if STABLE.search(query):
        return "stable"
    return "general"


def request_dates(query, snapshot, *, as_of=None):
    if as_of is None:
        today = date.today()
    elif isinstance(as_of, date):
        today = as_of
    else:
        today = date.fromisoformat(str(as_of))
    return dict(current_date=today.isoformat(), tomorrow=(today+timedelta(days=1)).isoformat(),
                snapshot=snapshot, realtime_requested=bool(REALTIME.search(query)))


def realtime_notice(ctx):
    if not ctx.get("realtime_requested"):
        return ""
    return (f"今天是 {ctx['current_date']}，手头的本地笔记快照截至 {ctx['snapshot']}，"
            "没法确认今天的实时价格、库存或最新安排，最新情况还请以官方当日为准。")


def confuses_dates(text, ctx):
    for m in re.finditer(r"(今天|今日|当前日期|现在|明天|明日)[（(是为：:\s]*(\d{4})[-年/.](\d{1,2})[-月/.](\d{1,2})日?", text):
        expected = ctx["tomorrow"] if m[1] in ("明天", "明日") else ctx["current_date"]
        if f"{m[2]}-{int(m[3]):02}-{int(m[4]):02}" != expected:
            return True
    return False
