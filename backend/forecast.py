"""預測各站各時段人數（DFD 3.0）

3.1 計算各站車上人數（匯入時已算好，存在 records.onboard）
3.2 依日期類型與 15 分鐘時段彙總（到站時間基準供預測曲線；發車時間基準供排班），再做相鄰時段平滑
3.3 加權平均（越近權重越高）＋ 線性趨勢，各占一半
3.4 產生預測曲線圖的資料
"""
import json
import math
from typing import Any
import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from statistics import pstdev

from .db import batch_queries
from .repo import NotFound
from .timeslots import (
    DAY_END, DAY_START, DAY_TYPES, HISTORY_DAYS, SLOT_COUNT, SLOT_MIN,
    check_day_type, day_type_of, fmt_minutes, slot_labels,
)

Z80 = 1.28   # 約 80% 預測區間

# 統計基準：
# - arrival：依「公車到達該站的時間」歸時段 → 站點看到的人潮（預測曲線頁）
# - departure：把每站的到站曲線往前平移「起站開到該站的實測行駛時間」→ 這個時間從起站發的車，
#   開到各站時會遇到多少人（排班用，已含行駛時間）
BASES = ("arrival", "departure")

TRAVEL_WINDOW_SLOTS = 2   # 估某發車時段到各站的行駛時間時，取前後各 2 格（共 75 分鐘）內的完整觀測班次

# 平滑權重：前一格、本格、後一格（15 分鐘時段 → 相當於 45 分鐘加權移動平均）
SMOOTH_WEIGHTS = (1, 2, 1)


def _m_expr(col: str) -> str:
    """時間欄位換成「營運日第幾分鐘」：凌晨 00:00～03:59 視為前一營運日 24:00 之後"""
    h = f"CAST(substr({col}, 12, 2) AS INTEGER)"
    return f"({h} * 60 + CAST(substr({col}, 15, 2) AS INTEGER) + CASE WHEN {h} < 4 THEN 1440 ELSE 0 END)"


# 即時蒐集日：某時段前後 COVERAGE_WINDOW 格（含本格）內，有效人數紀錄占比低於此值，視為該時段缺資料
# （正常時段約 60%～100%）。用前後一段時間判斷，是因為 15 分鐘一格時，班距較長的時段本來就會有沒發車的空格
MIN_OBSERVED_RATIO = 0.25
COVERAGE_WINDOW = 2   # 前後各 2 格 → 共 75 分鐘

# 單一（站, 時段）格子：有效筆數至少 MIN_CELL_VALID 筆，或占比至少 MIN_CELL_RATIO，才用有效值推估整格人數
MIN_CELL_VALID = 2
MIN_CELL_RATIO = 0.5


def _source_sql(extra: str = "") -> str:
    """每筆紀錄加上歸時段用的到站分鐘數 m；extra 條件一律以 r. 開頭"""
    return f"""
            SELECT r.service_date, r.stop_seq, r.boarding, r.alighting, r.onboard, r.quality, r.source,
                   {_m_expr("r.arrival_time")} AS m
            FROM records r
            WHERE r.route_id = ? {extra}"""


def _slot_sql(extra: str = "") -> str:
    return f"""
    SELECT service_date, stop_seq, (m - {DAY_START}) / {SLOT_MIN} AS slot,
           COUNT(*) AS total_n,
           SUM(CASE WHEN quality > 0 THEN 1 ELSE 0 END) AS onboard_n,
           SUM(CASE WHEN quality IN (1, 2) THEN 1 ELSE 0 END) AS flow_n,
           SUM(CASE WHEN quality IN (1, 2) THEN boarding ELSE 0 END) AS boarding,
           SUM(CASE WHEN quality IN (1, 2) THEN alighting ELSE 0 END) AS alighting,
           SUM(CASE WHEN quality > 0 THEN onboard ELSE 0 END) AS onboard,
           SUM(CASE WHEN source = 'taipei_live' OR quality <> 1 THEN 1 ELSE 0 END) AS live_n
    FROM ({_source_sql(extra)})
    WHERE m >= {DAY_START} AND m < {DAY_END}
    GROUP BY service_date, stop_seq, slot
"""


def _live_dates_from_cells(cell_rows) -> set[str]:
    """即時蒐集日（或有缺站紀錄的日期）：直接由時段彙總算出，不必再掃一次紀錄"""
    return {r["service_date"] for r in cell_rows if int(r["live_n"] or 0) > 0}


def _stop_date_windows(cell_rows, dates: list[str], seqs: list[int], live_dates: set[str]) -> tuple[
    dict[tuple[str, int], tuple[int, int]],
    dict[tuple[str, int], tuple[int, int]],
]:
    """依（日期, 站序）各自計算有效觀測時段範圍 [min_slot, max_slot]：
    - 一般完整匯入日（CSV / 範例）：全天 (0, SLOT_COUNT - 1)
    - 即時蒐集日：每一站各自依實際已入庫之有效觀測範圍判斷，避免剛開機時後段半途車先入庫、導致前段站點被誤填 0 人
    """
    ob_win: dict[tuple[str, int], tuple[int, int]] = {}
    fl_win: dict[tuple[str, int], tuple[int, int]] = {}
    for d in dates:
        if d not in live_dates:
            for seq in seqs:
                ob_win[(d, seq)] = (0, SLOT_COUNT - 1)
                fl_win[(d, seq)] = (0, SLOT_COUNT - 1)
    # 有效觀測範圍＝該（日期, 站）有車上人數（quality > 0）／有上下車（quality 1、2）的最早與最晚時段
    for r in cell_rows:
        d, seq, slot = r["service_date"], int(r["stop_seq"]), int(r["slot"])
        if d not in live_dates:
            continue
        if int(r["onboard_n"] or 0) > 0:
            lo, hi = ob_win.get((d, seq), (slot, slot))
            ob_win[(d, seq)] = (min(lo, slot), max(hi, slot))
        if int(r["flow_n"] or 0) > 0:
            lo, hi = fl_win.get((d, seq), (slot, slot))
            fl_win[(d, seq)] = (min(lo, slot), max(hi, slot))
    return ob_win, fl_win


def _scale_cell(r) -> dict[str, float | None] | None:
    total_n = int(r["total_n"] or 0)
    onboard_n = int(r["onboard_n"] or 0)
    flow_n = int(r["flow_n"] or 0)
    if onboard_n == 0:
        return None
    if onboard_n < MIN_CELL_VALID and onboard_n / total_n < MIN_CELL_RATIO:
        # 只有零星一筆有效、其餘多為未觀測：放大倍數不可靠（例如斷訊後半途接上的班次反推發車時間擠在一起），視為未知
        return None
    ob_factor = total_n / onboard_n
    if flow_n > 0:
        fl_factor = total_n / flow_n
        b_val: float | None = (r["boarding"] or 0) * fl_factor
        a_val: float | None = (r["alighting"] or 0) * fl_factor
    else:
        # 該時段僅有 quality=3（半途接上首站）：車上人數有效，但上下車差額未知不當成 0
        b_val, a_val = None, None
    return {
        "boarding": b_val,
        "alighting": a_val,
        "onboard": (r["onboard"] or 0) * ob_factor,
    }


DATES_LOOKBACK_DAYS = 70   # 平日取最近 20 天、週六日各 6 天，往回看 70 天就夠（週六日 6 週＝42 天）


def _dates_used(conn, route_id: str, day_type: str) -> list[str]:
    # 只掃最近 70 天的紀錄找日期，避免每次重算都把整條路線的歷史紀錄全掃一遍（Turso 依掃描列數計費）
    latest = conn.execute("SELECT MAX(service_date) FROM records WHERE route_id = ?", (route_id,)).fetchone()[0]
    if not latest:
        return []
    since = (date.fromisoformat(latest) - timedelta(days=DATES_LOOKBACK_DAYS)).isoformat()
    dates = [r[0] for r in conn.execute(
        "SELECT DISTINCT service_date FROM records WHERE route_id = ? AND service_date >= ? ORDER BY service_date",
        (route_id, since))]
    dates = [d for d in dates if day_type_of(date.fromisoformat(d)) == day_type]
    return dates[-HISTORY_DAYS[day_type]:]


def predict(ys: list[float]) -> tuple[float, float]:
    """回傳（預測值, 殘差標準差）"""
    n = len(ys)
    if n == 0:
        return 0.0, 0.0
    weights = range(1, n + 1)
    wavg = sum(w * y for w, y in zip(weights, ys)) / sum(weights)
    if n < 3:
        return max(0.0, wavg), (pstdev(ys) if n > 1 else 0.0)
    xs = range(n)
    mx, my = (n - 1) / 2, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    intercept = my - slope * mx
    projection = intercept + slope * n          # 推到下一個同類型日期
    residuals = [y - (intercept + slope * x) for x, y in zip(xs, ys)]
    return max(0.0, 0.5 * wavg + 0.5 * projection), pstdev(residuals)


def compute_forecast(conn: sqlite3.Connection, route_id: str, day_type: str) -> list[str]:
    """計算整條路線某日期類型的預測（到站基準與發車基準兩份），存進 D3，回傳使用的日期"""
    check_day_type(day_type)
    seqs = [r[0] for r in conn.execute("SELECT seq FROM stops WHERE route_id = ? ORDER BY seq", (route_id,))]
    if not seqs:
        raise NotFound(f"找不到路線 {route_id}")
    param = conn.execute("SELECT one_way_minutes FROM routes WHERE route_id = ?", (route_id,)).fetchone()
    dates = _dates_used(conn, route_id, day_type)

    cell_rows = []
    if dates:
        marks = ",".join("?" * len(dates))
        cell_rows = conn.execute(_slot_sql(f"AND r.service_date IN ({marks})"), (route_id, *dates)).fetchall()
    live_dates = _live_dates_from_cells(cell_rows)

    arrival = _forecast_rows(seqs, dates, live_dates, cell_rows)
    offsets = _travel_offsets(conn, route_id, dates, seqs, float(param[0]) if param else 0.0)
    departure = _shift_to_departure(arrival, offsets)
    travel = {"departure": offsets, "arrival": {seq: _inverse_offsets(offsets[seq]) for seq in seqs}}

    out = []
    for basis, table in (("arrival", arrival), ("departure", departure)):
        for seq in seqs:
            vals, anomalies = table[seq]
            pack = {k: [round(v[j], 2) for v in vals] for j, k in enumerate(_VALUE_KEYS)}
            pack["anomaly"] = [int(i in anomalies) for i in range(len(vals))]
            pack["travel_min"] = [round(x, 1) for x in travel[basis][seq]]
            out.append((route_id, day_type, basis, seq, json.dumps(pack, separators=(",", ":"))))

    marks = ",".join("?" * len(seqs))
    with conn:
        # 就地覆寫（upsert），不先整批刪除：Turso 計費的寫入列數只算一次
        conn.executemany(
            "INSERT INTO forecast_packs (route_id, day_type, basis, stop_seq, payload) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (route_id, day_type, basis, stop_seq) DO UPDATE SET payload = excluded.payload", out)
        # 路線站點若有變動，清掉已不存在的站（平常不會刪到任何列）
        conn.execute(f"DELETE FROM forecast_packs WHERE route_id = ? AND day_type = ? AND stop_seq NOT IN ({marks})",
                     (route_id, day_type, *seqs))
        conn.execute(
            "INSERT INTO forecast_meta (route_id, day_type, dates_used, computed_at, dirty) "
            "VALUES (?, ?, ?, datetime('now', '+8 hours'), 0) "
            "ON CONFLICT (route_id, day_type) DO UPDATE SET dates_used = excluded.dates_used, "
            "computed_at = excluded.computed_at, dirty = 0", (route_id, day_type, json.dumps(dates)))
    return dates


def mark_dirty(conn, route_id: str, day_type: str) -> None:
    """有新班次入庫：只標記待重算（1 列寫入），不立刻重算整條路線"""
    conn.execute("UPDATE forecast_meta SET dirty = 1 WHERE route_id = ? AND day_type = ? AND dirty = 0",
                 (route_id, day_type))


def refresh_dirty(conn) -> int:
    """把所有待重算的預測算完（夜間收班時段呼叫一次即可），回傳重算幾組"""
    todo = conn.execute("SELECT route_id, day_type FROM forecast_meta WHERE dirty = 1").fetchall()
    for r in todo:
        compute_forecast(conn, r["route_id"], r["day_type"])
    return len(todo)


def _travel_offsets(conn, route_id: str, dates: list[str], seqs: list[int], param_one_way: float) -> dict[int, list[float]]:
    """各站、各發車時段：從起站開到該站的行駛分鐘數。
    取起站與該站都有實際觀測的班次，依發車時段前後一段時間平均；不足時用該站全日平均，
    再沒有就在相鄰站之間內插，整條路線都沒有則依路線設定的單程時間按站序比例分配"""
    n_slots = SLOT_COUNT
    by_stop: dict[int, dict[int, tuple[int, float]]] = defaultdict(dict)   # 站序 -> {發車時段: (班數, 平均分鐘)}
    if dates:
        marks = ",".join("?" * len(dates))
        rows = conn.execute(f"""
            SELECT stop_seq, (dep_m - {DAY_START}) / {SLOT_MIN} AS s, COUNT(*) AS n, AVG(arr_m - dep_m) AS tt
            FROM (
                SELECT r.stop_seq, {_m_expr("f.arrival_time")} AS dep_m, {_m_expr("r.arrival_time")} AS arr_m
                FROM records r
                JOIN records f ON f.route_id = r.route_id AND f.service_date = r.service_date
                              AND f.trip_id = r.trip_id AND f.stop_seq = 1
                WHERE r.route_id = ? AND r.quality > 0 AND f.quality > 0 AND r.service_date IN ({marks})
            )
            WHERE dep_m >= {DAY_START} AND dep_m < {DAY_END} AND arr_m >= dep_m AND arr_m - dep_m <= 300
            GROUP BY stop_seq, s""", (route_id, *dates)).fetchall()
        for r in rows:
            by_stop[int(r["stop_seq"])][int(r["s"])] = (int(r["n"]), float(r["tt"]))

    # 各站全日平均
    overall: dict[int, float] = {}
    for seq, cells in by_stop.items():
        n = sum(c[0] for c in cells.values())
        if n:
            overall[seq] = sum(c[0] * c[1] for c in cells.values()) / n
    overall[seqs[0]] = 0.0
    known = sorted(overall)
    last = seqs[-1]
    if len(known) == 1 and last != seqs[0]:
        overall[last] = param_one_way          # 完全沒有觀測：終點用路線設定值，中間各站按站序比例
        known = sorted(overall)
    for seq in seqs:
        if seq in overall:
            continue
        lo = max((k for k in known if k < seq), default=None)
        hi = min((k for k in known if k > seq), default=None)
        if lo is not None and hi is not None:
            overall[seq] = overall[lo] + (overall[hi] - overall[lo]) * (seq - lo) / (hi - lo)
        elif lo is not None:
            overall[seq] = overall[lo]

    out: dict[int, list[float]] = {}
    for seq in seqs:
        cells = by_stop.get(seq, {})
        per = []
        for i in range(n_slots):
            near = [cells[k] for k in range(i - TRAVEL_WINDOW_SLOTS, i + TRAVEL_WINDOW_SLOTS + 1) if k in cells]
            n = sum(c[0] for c in near)
            per.append(sum(c[0] * c[1] for c in near) / n if n >= 2 else overall[seq])
        out[seq] = per
    return out


def _inverse_offsets(dep_offsets: list[float]) -> list[float]:
    """到站時段 j 的車，是幾分鐘前從起站發的：解 發車 ＋ 行駛時間(發車) ＝ 到站（行駛時間隨時段變化，迭代逼近）"""
    n = len(dep_offsets)
    out = []
    for j in range(n):
        d = float(j)
        for _ in range(4):
            k = min(n - 1, max(0, int(round(d))))
            d = j - dep_offsets[k] / SLOT_MIN
        out.append(dep_offsets[min(n - 1, max(0, int(round(d))))])
    return out


def _shift_to_departure(arrival: dict[int, tuple[list[list[float]], set[int]]],
                        offsets: dict[int, list[float]]) -> dict[int, tuple[list[list[float]], set[int]]]:
    """發車時段 i 的車開到第 k 站的時間 ＝ 發車時刻 ＋ 行駛時間；取第 k 站到站曲線在該時刻的值（相鄰時段線性內插）"""
    out = {}
    for seq, (vals, anomalies) in arrival.items():
        n = len(vals)
        dep_vals, dep_anom = [], set()
        for i in range(n):
            # 發車時段起點 ＋ 行駛時間 → 到站時段位置（以時段為單位，可為小數）
            x = i + offsets[seq][i] / SLOT_MIN
            lo = int(math.floor(x))
            t = x - lo
            if lo >= n - 1:
                v = vals[-1] if lo == n - 1 and t == 0 else [0.0] * 6
                dep_vals.append(list(v))
                continue
            dep_vals.append([a + (b - a) * t for a, b in zip(vals[lo], vals[lo + 1])])
            if lo in anomalies or (t > 0 and lo + 1 in anomalies):
                dep_anom.add(i)
        out[seq] = (dep_vals, dep_anom)
    return out


def _forecast_rows(seqs: list[int], dates: list[str], live_dates: set[str], cell_rows
                   ) -> dict[int, tuple[list[list[float]], set[int]]]:
    """到站基準：{站序: (各時段 [上車, 上車下界, 上車上界, 下車, 車上, 車上上界], 數據異常時段)}"""
    agg: dict[tuple[int, int], dict[str, dict[str, float | None] | None]] = defaultdict(dict)
    ob_windows, fl_windows = _stop_date_windows(cell_rows, dates, seqs, live_dates)
    # 即時蒐集日：該時段整條路線的紀錄中，有效人數（quality > 0）須達一定比例才算有觀測；
    # 否則（蒐集器斷線，或來源暫時沒給人數）視為缺資料，不把未觀測的站當成 0 人
    obs_cnt: dict[tuple[str, int], list[int]] = defaultdict(lambda: [0, 0])   # (日期, 時段) -> [有效筆數, 總筆數]
    for r in cell_rows:
        agg[(r["stop_seq"], r["slot"])][r["service_date"]] = _scale_cell(r)
        cnt = obs_cnt[(r["service_date"], r["slot"])]
        cnt[0] += int(r["onboard_n"] or 0)
        cnt[1] += int(r["total_n"] or 0)
    covered: dict[str, set[int]] = defaultdict(set)
    for d in dates:
        for slot in range(SLOT_COUNT):
            near = [obs_cnt.get((d, k)) for k in range(slot - COVERAGE_WINDOW, slot + COVERAGE_WINDOW + 1)]
            valid = sum(c[0] for c in near if c)
            total = sum(c[1] for c in near if c)
            if total and valid / total >= MIN_OBSERVED_RATIO:
                covered[d].add(slot)

    def _no_data(d: str, slot: int) -> bool:
        """整條路線該時段沒有足夠有效人數 → 視為缺資料，不可當成 0 人"""
        return d in live_dates and slot not in covered[d]

    live_used = [d for d in dates if d in live_dates]
    route_gap = [bool(live_used) and len(live_used) == len(dates) and all(_no_data(d, i) for d in dates)
                 for i in range(SLOT_COUNT)]

    out: dict[int, tuple[list[list[float]], set[int]]] = {}
    for seq in seqs:
        stop_rows: list[list[float] | None] = []
        for slot in range(SLOT_COUNT):
            cell = agg.get((seq, slot), {})
            series: dict[str, list[float]] = {"boarding": [], "alighting": [], "onboard": []}
            for d in dates:
                if _no_data(d, slot):
                    continue
                ob_w = ob_windows.get((d, seq))
                if ob_w is not None and (ob_w[0] <= slot <= ob_w[1]):
                    if d in cell:
                        val = cell[d]
                        if val is not None and val["onboard"] is not None:
                            series["onboard"].append(float(val["onboard"]))
                    else:
                        series["onboard"].append(0.0)

                fl_w = fl_windows.get((d, seq))
                if fl_w is not None and (fl_w[0] <= slot <= fl_w[1]):
                    if d in cell:
                        val = cell[d]
                        if val is not None and val["boarding"] is not None:
                            series["boarding"].append(float(val["boarding"]))
                            series["alighting"].append(float(val["alighting"] or 0.0))
                    else:
                        series["boarding"].append(0.0)
                        series["alighting"].append(0.0)
            # 所有日期在此時段都缺有效人數（整線斷訊，或這站的紀錄全是未觀測），稍後以前後時段內插
            if not series["onboard"] and not series["boarding"] and any(
                    _no_data(d, slot) or (d in cell and cell[d] is None) for d in dates):
                stop_rows.append(None)
                continue
            b, b_sd = predict(series["boarding"])
            a, _ = predict(series["alighting"])
            o, o_sd = predict(series["onboard"])
            stop_rows.append([b, max(0.0, b - Z80 * b_sd), b + Z80 * b_sd, a, o, o + Z80 * o_sd])
        # 只有「整條路線在所有同類型日期都斷訊」的時段才標數據異常；單站零星缺值只默默內插
        anomalies = {i for i in _interpolate_gaps(stop_rows) if route_gap[i]}
        out[seq] = (_smooth(stop_rows), anomalies)
    return out


def _smooth(rows: list[list[float]]) -> list[list[float]]:
    """相鄰時段加權移動平均（1-2-1），讓 15 分鐘時段不因班次多寡而鋸齒跳動；頭尾只用存在的鄰格"""
    n = len(rows)
    w_prev, w_mid, w_next = SMOOTH_WEIGHTS
    out = []
    for i in range(n):
        acc = [w_mid * x for x in rows[i]]
        wsum = w_mid
        if i > 0:
            acc = [a + w_prev * x for a, x in zip(acc, rows[i - 1])]
            wsum += w_prev
        if i < n - 1:
            acc = [a + w_next * x for a, x in zip(acc, rows[i + 1])]
            wsum += w_next
        out.append([a / wsum for a in acc])
    return out


def _interpolate_gaps(rows: list[list[float] | None]) -> set[int]:
    """缺資料的時段以前後最近有值的時段線性內插，回傳被內插的時段；
    頭尾（只有單側有值）多半是未營運，補 0 且不標異常"""
    interpolated: set[int] = set()
    known = [i for i, v in enumerate(rows) if v is not None]
    for i, v in enumerate(rows):
        if v is not None:
            continue
        lo = max((k for k in known if k < i), default=None)
        hi = min((k for k in known if k > i), default=None)
        if lo is not None and hi is not None:
            t = (i - lo) / (hi - lo)
            rows[i] = [a + (b - a) * t for a, b in zip(rows[lo], rows[hi])]
            interpolated.add(i)
        else:
            rows[i] = [0.0] * 6   # 頭尾缺口不外推，避免收班時段被憑空補上人數
    return interpolated


_VALUE_KEYS = ("boarding", "boarding_lo", "boarding_hi", "alighting", "onboard", "onboard_hi")

# 白天有新班次入庫時，距離上次計算滿這麼多分鐘、而且有人開頁面，才重算（夜間收班時段會再統一重算）
REFRESH_MIN = 60
_TW = timezone(timedelta(hours=8))


def _unpack(stop_seq: int, payload: str) -> list[dict]:
    """把一站的打包資料展開成逐時段的列（欄位名稱與舊版逐列表相同，下游程式不用改）"""
    p = json.loads(payload)
    n = len(p["onboard"])
    return [{"stop_seq": stop_seq, "slot": i, **{k: p[k][i] for k in p}} for i in range(n)]


def _needs_refresh(meta, n_rows: int, expect_rows: int) -> bool:
    """沒算過、格式不符（例如時段設定改過），或有新資料且上次計算已超過 REFRESH_MIN 分鐘"""
    if meta is None or n_rows == 0 or n_rows != expect_rows:
        return True
    if int(_col(meta, "dirty", 0) or 0):
        try:
            computed = datetime.fromisoformat(meta["computed_at"]).replace(tzinfo=_TW)
        except (TypeError, ValueError):
            return True
        return datetime.now(_TW) - computed >= timedelta(minutes=REFRESH_MIN)
    return False


def _flag(row) -> bool:
    """預測列的數據異常標記（舊快取可能沒有此欄位）"""
    return bool(_col(row, "anomaly", 0))


def _travel(row) -> float:
    """預測列的行駛分鐘（起站 → 本站）"""
    return float(_col(row, "travel_min", 0) or 0)


def _col(row, name: str, default):
    try:
        return row[name]
    except (KeyError, IndexError):
        return default


def ensure_forecast(conn, route_id: str, day_type: str) -> list[str]:
    meta = conn.execute("SELECT dates_used FROM forecast_meta WHERE route_id = ? AND day_type = ?",
                        (route_id, day_type)).fetchone()
    if meta is None:
        return compute_forecast(conn, route_id, day_type)
    return json.loads(meta["dates_used"])


_META_SQL = "SELECT dates_used, computed_at, dirty FROM forecast_meta WHERE route_id = ? AND day_type = ?"
_PACK_SQL = ("SELECT stop_seq, payload FROM forecast_packs WHERE route_id = ? AND day_type = ? AND basis = ? "
             "ORDER BY stop_seq")


def load_forecast(conn, route_id: str, day_type: str, basis: str = "arrival") -> tuple[list[str], dict[int, list[Any]]]:
    """單趟讀取（dates_used, {站序: [各時段的預測列]}），沒算過、格式過期或待重算滿 60 分鐘時才計算"""
    c_meta, c_rows, c_n = batch_queries(conn, [
        (_META_SQL, (route_id, day_type)),
        (_PACK_SQL, (route_id, day_type, basis)),
        ("SELECT COUNT(*) FROM stops WHERE route_id = ?", (route_id,)),
    ])
    meta = c_meta.fetchone()
    rows = c_rows.fetchall()
    n_stops = int(c_n.fetchone()[0])
    if _needs_refresh(meta, len(rows), n_stops) or any(len(json.loads(r["payload"])["onboard"]) != SLOT_COUNT for r in rows[:1]):
        dates = compute_forecast(conn, route_id, day_type)
        rows = conn.execute(_PACK_SQL, (route_id, day_type, basis)).fetchall()
    else:
        dates = json.loads(meta["dates_used"])
    return dates, {int(r["stop_seq"]): _unpack(int(r["stop_seq"]), r["payload"]) for r in rows}


def route_curves(conn: sqlite3.Connection, route_id: str, day_type: str,
                 preloaded: tuple[list[str], dict[int, list[Any]]] | None = None,
                 stops_in: list[dict] | None = None, basis: str = "departure") -> dict:
    """整條路線每一站的預測曲線（給「排班對照」畫面用，預設以發車時間為基準，和排班同一條時間軸）"""
    check_day_type(day_type)
    stops = stops_in if stops_in is not None else conn.execute(
        "SELECT seq, stop_name FROM stops WHERE route_id = ? ORDER BY seq", (route_id,)
    ).fetchall()
    if not stops:
        raise NotFound(f"找不到路線 {route_id}")
    dates, fc = preloaded if preloaded is not None else load_forecast(conn, route_id, day_type, basis)
    return {
        "basis": basis,
        "slot_minutes": SLOT_MIN,
        "slots": slot_labels(),
        "dates_used": dates,
        "anomaly": [any(_flag(fc[s["seq"]][i]) for s in stops if i < len(fc[s["seq"]]))
                    for i in range(SLOT_COUNT)],
        "stops": [{
            "seq": s["seq"], "stop_name": s["stop_name"],
            "boarding": [r["boarding"] for r in fc[s["seq"]]],
            "alighting": [r["alighting"] for r in fc[s["seq"]]],
            "onboard": [r["onboard"] for r in fc[s["seq"]]],
            "onboard_hi": [r["onboard_hi"] for r in fc[s["seq"]]],
            # 發車基準：這個時段發的車預計抵達本站的時間；到站基準：抵達本站的車是幾點從起站發的
            "other_time": [fmt_minutes(round(DAY_START + i * SLOT_MIN + (1 if basis == "departure" else -1) * _travel(r)))
                           for i, r in enumerate(fc[s["seq"]])],
        } for s in stops],
    }


def stop_curve(conn: sqlite3.Connection, route_id: str, stop_seq: int, day_type: str) -> dict:
    """單一站點的預測曲線（快取命中時僅需 1～2 趟資料庫查詢）"""
    check_day_type(day_type)
    c_stop, c_meta, c_fc, c_net = batch_queries(conn, [
        ("SELECT stop_id, stop_name FROM stops WHERE route_id = ? AND seq = ?", (route_id, stop_seq)),
        (_META_SQL, (route_id, day_type)),
        ("SELECT payload FROM forecast_packs WHERE route_id = ? AND day_type = ? AND basis = 'arrival' AND stop_seq = ?",
         (route_id, day_type, stop_seq)),
        ("SELECT 1 WHERE EXISTS (SELECT 1 FROM collector_sources WHERE route_id = ?) "
         "OR EXISTS (SELECT 1 FROM records WHERE route_id = ? AND source = 'taipei_live')",
         (route_id, route_id)),
    ])
    stop = c_stop.fetchone()
    if stop is None:
        raise NotFound(f"路線 {route_id} 沒有第 {stop_seq} 站")
    meta = c_meta.fetchone()
    pack = c_fc.fetchone()
    is_net_flow = c_net.fetchone() is not None
    rows = _unpack(stop_seq, pack["payload"]) if pack else []

    if _needs_refresh(meta, len(rows), SLOT_COUNT):
        dates = compute_forecast(conn, route_id, day_type)
        pack = conn.execute(
            "SELECT payload FROM forecast_packs WHERE route_id = ? AND day_type = ? AND basis = 'arrival' "
            "AND stop_seq = ?", (route_id, day_type, stop_seq)).fetchone()
        rows = _unpack(stop_seq, pack["payload"]) if pack else []
    else:
        dates = json.loads(meta["dates_used"])

    actuals = []
    if dates:
        marks = ",".join("?" * len(dates))
        sql = _slot_sql(f"AND r.stop_seq = ? AND r.service_date IN ({marks})")
        for r in conn.execute(sql, (route_id, stop_seq, *dates)):
            scaled = _scale_cell(r)
            if scaled is not None and scaled["boarding"] is not None:
                actuals.append({
                    "date": r["service_date"], "slot": r["slot"],
                    "boarding": round(float(scaled["boarding"]), 1),
                    "alighting": round(float(scaled["alighting"] or 0.0), 1),
                    "onboard": round(float(scaled["onboard"] or 0.0), 1),
                })

    return {
        "route_id": route_id,
        "stop_seq": stop_seq,
        "stop_id": stop["stop_id"],
        "stop_name": stop["stop_name"],
        "day_type": day_type,
        "day_type_label": DAY_TYPES[day_type],
        "slot_minutes": SLOT_MIN,
        "slots": slot_labels(),
        "dates_used": dates,
        "boarding": [r["boarding"] for r in rows],
        "boarding_lo": [r["boarding_lo"] for r in rows],
        "boarding_hi": [r["boarding_hi"] for r in rows],
        "alighting": [r["alighting"] for r in rows],
        "onboard": [r["onboard"] for r in rows],
        "anomaly": [_flag(r) for r in rows],
        # 第二條時間線：抵達本站的車是幾點從起站發車的
        "travel_minutes": [round(_travel(r), 1) for r in rows],
        "departure_time": [fmt_minutes(round(DAY_START + i * SLOT_MIN - _travel(r))) for i, r in enumerate(rows)],
        "actuals": actuals,
        "is_net_flow": is_net_flow,
    }
