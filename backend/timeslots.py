"""時段與日期類型的共用設定"""
from datetime import date

DAY_START = 5 * 60        # 05:00 開始
DAY_END = 25 * 60         # 隔天 01:00 結束（凌晨時間以 24:00 之後計）
SLOT_MIN = 15             # 每 15 分鐘一個時段
SLOT_COUNT = (DAY_END - DAY_START) // SLOT_MIN   # 80 個時段

DAY_TYPES = {"weekday": "平日", "saturday": "週六", "sunday": "週日"}

# 預測時，每種日期類型取最近幾天的資料
HISTORY_DAYS = {"weekday": 20, "saturday": 6, "sunday": 6}


def fmt_minutes(m: int) -> str:
    """把「一天中的第幾分鐘」轉成 HH:MM"""
    return f"{(m // 60) % 24:02d}:{m % 60:02d}"


def slot_label(i: int) -> str:
    return fmt_minutes(DAY_START + i * SLOT_MIN)


def slot_labels() -> list[str]:
    return [slot_label(i) for i in range(SLOT_COUNT)]


def minutes_to_slot(m: int) -> int | None:
    if m < DAY_START or m >= DAY_END:
        return None
    return (m - DAY_START) // SLOT_MIN


def day_type_of(d: date) -> str:
    wd = d.weekday()
    if wd == 5:
        return "saturday"
    if wd == 6:
        return "sunday"
    return "weekday"


def check_day_type(day_type: str) -> str:
    if day_type not in DAY_TYPES:
        raise ValueError(f"日期類型必須是 {', '.join(DAY_TYPES)} 其中之一")
    return day_type
