import os
import time
import uuid
from datetime import datetime, timezone, timedelta
import requests

BINANCE_URLS = [
    "https://" + "data-api.binance.vision" + "/api/v3/klines",
    "https://" + "api-gcp.binance.com" + "/api/v3/klines",
    "https://" + "api.binance.com" + "/api/v3/klines",
]
LINE_PUSH_URL = "https://" + "api.line.me" + "/v2/bot/message/push"
BINANCE_TRADE_URL = "https://" + "binance.com" + "/en/trade/BTC_USDT?type=spot"

SYMBOL = "BTCUSDT"
INTERVAL = "1d"
LIMIT = 300
TH_TZ = timezone(timedelta(hours=7))
DAY_MS = 24 * 60 * 60 * 1000  # ระยะห่างระหว่างแท่ง 1D
RETRY_DELAYS = (5, 10, 15)  # วินาทีที่หน่วงระหว่างรอบ retry
BINANCE_TIMEOUT = 10  # วินาทีต่อ request (3 URL x 4 รอบ ต้องจบก่อน timeout 5 นาทีของ workflow)
LINE_RETRY_DELAYS = (3, 6)  # วินาทีที่หน่วงก่อนส่ง LINE ซ้ำ
INTRADAY_AFTER_HOURS = 5  # หลังแท่งปิดเกินกี่ชั่วโมงจึงเป็นการ์ดระหว่างวัน (07:00 + 5 = 12:00 น.)
INTRADAY_COLOR = "#306FB7"  # สีหัวการ์ดระหว่างวัน
CONFIRM_DAYS = {2, 3}  # วันที่แจ้ง "ยืนยันสี" ของ Green / Red


def parse_kline(k):
    return {
        "open_time_ms": int(k[0]),
        "close_time_ms": int(k[6]),
        "high": float(k[2]),
        "low": float(k[3]),
        "close": float(k[4]),
    }


def validate_klines(closed, live, now_ms=None):
    """ตรวจความถูกต้องของข้อมูลแท่งเทียนก่อนนำไปคำนวณ (เกิดข้อผิดพลาด = ข้อมูลไม่น่าเชื่อถือ)"""
    if len(closed) < 60:
        raise ValueError(
            f"ข้อมูลแท่งเทียนไม่พอ: ได้รับแท่งปิด {len(closed)} แท่ง (ต้องการอย่างน้อย 60 แท่ง)"
        )
    times = [b["open_time_ms"] for b in closed] + [live["open_time_ms"]]
    for i in range(1, len(times)):
        if times[i] <= times[i - 1]:
            raise ValueError(
                f"ลำดับเวลาแท่งเทียนไม่ถูกต้อง: open_time_ms ไม่เรียงจากเก่าไปใหม่แบบเพิ่มขึ้นตลอด (ตำแหน่งที่ {i})"
            )
        if times[i] - times[i - 1] != DAY_MS:
            raise ValueError(
                f"แท่งเทียนไม่ต่อเนื่อง: ระยะห่างไม่เท่ากับ 1 วัน (ตำแหน่งที่ {i})"
            )
    # แท่งสุดท้ายต้องยังไม่ปิด ไม่เช่นนั้นข้อมูลเก่า หรือ Binance ยังไม่ขึ้นแท่งใหม่ตอน 07:00 น.
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    if live["close_time_ms"] < now_ms:
        raise ValueError("ข้อมูลไม่ล่าสุด: แท่งสุดท้ายปิดไปแล้ว ยังไม่ใช่แท่งที่กำลังวิ่ง")
    for b in closed + [live]:
        if b["close"] <= 0:
            raise ValueError(f"ราคาปิดผิดปกติ: close ต้องมากกว่า 0 (close={b['close']})")
        if b["high"] < b["low"]:
            raise ValueError(
                f"ข้อมูลแท่งเทียนผิดปกติ: high น้อยกว่า low (high={b['high']}, low={b['low']})"
            )


def fetch_klines_with_live():
    params = {"symbol": SYMBOL, "interval": INTERVAL, "limit": LIMIT}
    last_err = None
    total_rounds = len(RETRY_DELAYS) + 1  # รอบแรก + 3 รอบ retry = รวม 4 รอบ
    for round_no in range(total_rounds):
        for url in BINANCE_URLS:
            try:
                r = requests.get(url, params=params, timeout=BINANCE_TIMEOUT)
                r.raise_for_status()
                raw = r.json()
                closed = [parse_kline(k) for k in raw[:-1]]
                live = parse_kline(raw[-1])
                validate_klines(closed, live)
                return closed, live
            except Exception as e:
                last_err = e
        if round_no < len(RETRY_DELAYS):
            delay = RETRY_DELAYS[round_no]
            print(
                f"ดึงข้อมูล Binance ไม่สำเร็จ (รอบที่ {round_no + 1}/{total_rounds}) "
                f"หน่วงเวลา {delay} วินาทีก่อนลองใหม่: {last_err}"
            )
            time.sleep(delay)
    raise RuntimeError(
        f"ดึงข้อมูล Binance ไม่สำเร็จหลังลองทั้งหมด {total_rounds} รอบ: {last_err}"
    )


def ema_series(values, period):
    alpha = 2.0 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(alpha * v + (1.0 - alpha) * out[-1])
    return out


def rma_series(values, period):
    out = [values[0]]
    alpha = 1.0 / period
    for v in values[1:]:
        out.append(alpha * v + (1.0 - alpha) * out[-1])
    return out


def count_streak(keys):
    current = keys[-1]
    streak = 0
    for k in reversed(keys):
        if k == current:
            streak += 1
        else:
            break
    return streak


def fmt_dist_from_close(close_price, level):
    diff_pct = ((close_price - level) / close_price) * 100.0
    sign = "+" if diff_pct >= 0 else ""
    relation = "สูงกว่าเส้น" if diff_pct >= 0 else "ต่ำกว่าเส้น"
    return f"${level:,.0f} ({relation} {sign}{diff_pct:.2f}%)"


def calc_action_zone(bars):
    closes = [b["close"] for b in bars]
    ema12 = ema_series(closes, 12)
    ema26 = ema_series(closes, 26)

    def zone_at(i):
        c, f, s = closes[i], ema12[i], ema26[i]
        bull = f > s
        # ชื่อสีตามต้นฉบับ CDC ActionZone V3 2020 (piriya33)
        if bull:
            if c > f:
                return "green", "🟢 Green (ขาขึ้นเต็มตัว)"
            if c > s:
                return "yellow", "🟡 Yellow (พักตัวในขาขึ้น)"
            return "orange", "🟠 Orange (ย่อลึกในขาขึ้น)"
        if c < f:
            return "red", "🔴 Red (ขาลงเต็มตัว)"
        if c < s:
            return "aqua", "🩵 Aqua (เด้งในขาลง)"
        return "blue", "🔵 Blue (ดีดแรงในขาลง)"

    states = [zone_at(i) for i in range(len(bars))]
    now_key, now_label = states[-1]
    prev_key, prev_label = states[-2]
    changed = now_key != prev_key
    streak_days = count_streak([k for k, _ in states])

    golden_cross = (ema12[-2] <= ema26[-2]) and (ema12[-1] > ema26[-1])
    death_cross = (ema12[-2] >= ema26[-2]) and (ema12[-1] < ema26[-1])
    green_confirm = (now_key == "green") and (streak_days in CONFIRM_DAYS)
    red_confirm = (now_key == "red") and (streak_days in CONFIRM_DAYS)

    ema_gap_pct = ((ema12[-1] - ema26[-1]) / ema26[-1]) * 100.0
    if ema12[-1] > ema26[-1]:
        ema_trend = f"ขาขึ้น (EMA12 > EMA26, +{ema_gap_pct:.2f}%)"
    else:
        ema_trend = f"ขาลง (EMA12 < EMA26, {ema_gap_pct:.2f}%)"

    return (
        now_key,
        now_label,
        prev_label,
        changed,
        streak_days,
        golden_cross,
        death_cross,
        green_confirm,
        red_confirm,
        ema12[-1],
        ema26[-1],
        ema_trend,
    )


def calc_atr_trailing_stop(bars, fast_len=5, fast_mult=0.5, slow_len=10, slow_mult=2.0):
    trs = []
    for i, b in enumerate(bars):
        if i == 0:
            trs.append(b["high"] - b["low"])
        else:
            prev_c = bars[i - 1]["close"]
            trs.append(
                max(
                    b["high"] - b["low"],
                    abs(b["high"] - prev_c),
                    abs(b["low"] - prev_c),
                )
            )

    atr_fast = rma_series(trs, fast_len)
    atr_slow = rma_series(trs, slow_len)

    def trail_series(atr_vals, mult):
        trails = []
        for i, b in enumerate(bars):
            sc = b["close"]
            sl = mult * atr_vals[i]
            if i == 0:
                trails.append(sc - sl)
                continue
            prev_sc = bars[i - 1]["close"]
            prev_t = trails[-1]
            if sc > prev_t and prev_sc > prev_t:
                trails.append(max(prev_t, sc - sl))
            elif sc < prev_t and prev_sc < prev_t:
                trails.append(min(prev_t, sc + sl))
            elif sc > prev_t:
                trails.append(sc - sl)
            else:
                trails.append(sc + sl)
        return trails

    t1 = trail_series(atr_fast, fast_mult)
    t2 = trail_series(atr_slow, slow_mult)

    def status_at(i):
        bull = t1[i] > t2[i]
        if bull and bars[i]["low"] < t2[i]:
            return "bull_wick", "🔵 Blue (เขียวแต่ไส้หลุด Trail2)"
        if (not bull) and bars[i]["high"] > t2[i]:
            return "bear_wick", "🟡 Yellow (แดงแต่ไส้ทะลุ Trail2)"
        if bull:
            return "green", "🟢 Green (ขาขึ้น)"
        return "red", "🔴 Red (ขาลง)"

    states = [status_at(i) for i in range(len(bars))]
    now_key, now_label = states[-1]
    prev_key, prev_label = states[-2]
    changed = now_key != prev_key
    streak_days = count_streak([k for k, _ in states])
    return now_key, now_label, prev_label, changed, streak_days, t1[-1], t2[-1]


def summarize_combined(az_key, atr_key):
    az_bull_trend = az_key in {"green", "yellow", "orange"}
    atr_bull = atr_key in {"green", "bull_wick"}

    if az_key == "green" and atr_key == "green":
        return "Strong Bull — แนวโน้มหลักและระยะสั้นยืนยันขาขึ้นตรงกัน", "#15803D", "#DCFCE7"
    if az_bull_trend and not atr_bull:
        return "เฝ้าระวังย่อตัว — แนวโน้มหลักยังขึ้น แต่หลุด Trailing Stop ระยะสั้น", "#B45309", "#FEF3C7"
    if (not az_bull_trend) and atr_bull:
        return "เริ่มฟื้นตัว — ATR ตัดขึ้นไวกว่า รอ ActionZone ยืนยันตาม", "#0369A1", "#E0F2FE"
    if az_key == "red" and atr_key == "red":
        return "Strong Bear — ทั้งสองระบบยืนยันแนวโน้มขาลง", "#B91C1C", "#FEE2E2"
    if az_bull_trend:
        return "ขาขึ้นแต่ยังไม่เต็มแรง — ทั้งสองระบบอยู่ฝั่งขาขึ้น แต่มีสัญญาณย่อตัว", "#43938F", "#E6F2F1"
    return "ขาลงแต่เริ่มมีแรงเด้ง — ทั้งสองระบบยังอยู่ฝั่งขาลง", "#DA3832", "#FBE9E8"


def kv_row(label, value):
    return {
        "type": "box",
        "layout": "horizontal",
        "margin": "xs",
        "contents": [
            {
                "type": "text",
                "text": label,
                "size": "xs",
                "color": "#64748B",
                "wrap": True,
                "flex": 4,
            },
            {
                "type": "text",
                "text": value,
                "size": "xs",
                "color": "#0F172A",
                "weight": "bold",
                "align": "end",
                "wrap": True,
                "flex": 7,
            },
        ],
    }


def section_header(title, changed):
    contents = [
        {
            "type": "text",
            "text": title,
            "size": "sm",
            "weight": "bold",
            "color": "#0F172A",
            "flex": 1,
            "wrap": True,
        }
    ]
    if changed:
        contents.append(
            {
                "type": "box",
                "layout": "vertical",
                "backgroundColor": "#FEF2F2",
                "borderColor": "#EF4444",
                "borderWidth": "1px",
                "cornerRadius": "10px",
                "paddingStart": "6px",
                "paddingEnd": "6px",
                "paddingTop": "2px",
                "paddingBottom": "2px",
                "flex": 0,
                "contents": [
                    {
                        "type": "text",
                        "text": "เปลี่ยนสีใหม่",
                        "size": "xxs",
                        "weight": "bold",
                        "color": "#DC2626",
                    }
                ],
            }
        )
    return {
        "type": "box",
        "layout": "horizontal",
        "alignItems": "center",
        "contents": contents,
    }


def alert_banner(text, bg_color, text_color):
    return {
        "type": "box",
        "layout": "vertical",
        "backgroundColor": bg_color,
        "cornerRadius": "6px",
        "paddingAll": "6px",
        "margin": "xs",
        "contents": [
            {
                "type": "text",
                "text": text,
                "size": "xs",
                "weight": "bold",
                "color": text_color,
                "align": "center",
                "wrap": True,
            }
        ],
    }


def build_flex_message(
    run_th_str,
    candle_close_th_str,
    close_price,
    change_24h_pct,
    live_price,
    live_vs_close_pct,
    live_shift_lines,
    az_now,
    az_prev,
    az_changed,
    az_streak,
    golden_cross,
    death_cross,
    green_confirm,
    red_confirm,
    ema12,
    ema26,
    ema_trend,
    atr_now,
    atr_prev,
    atr_changed,
    atr_streak,
    t1,
    t2,
    summary_text,
    accent_color,
    badge_bg,
    intraday=False,
):
    sign = "+" if change_24h_pct >= 0 else ""
    pct_str = f"{sign}{change_24h_pct:.2f}%"
    live_sign = "+" if live_vs_close_pct >= 0 else ""
    live_pct_str = f"{live_sign}{live_vs_close_pct:.2f}%"

    banners = []
    alt_tags = []

    if intraday:
        # ป้ายของแท่งปิดแจ้งไปแล้วในรอบเช้า ไม่แสดงซ้ำให้เข้าใจว่าเป็นสัญญาณใหม่
        golden_cross = death_cross = green_confirm = red_confirm = False
        az_changed = atr_changed = False
        alt_tags.append("อัปเดตระหว่างวัน")

    if golden_cross:
        banners.append(
            alert_banner("Golden Cross: EMA12 ตัดขึ้นเหนือ EMA26", "#DCFCE7", "#14532D")
        )
        alt_tags.append("Golden Cross")

    if death_cross:
        banners.append(
            alert_banner("Death Cross: EMA12 ตัดลงใต้ EMA26", "#DA3832", "#FFFFFF")
        )
        alt_tags.append("Death Cross")

    if green_confirm:
        banners.append(
            alert_banner(
                f"ยืนยันสี Green ต่อเนื่องครบวันที่ {az_streak}", "#D1FAE5", "#065F46"
            )
        )
        alt_tags.append(f"Green วันที่ {az_streak}")

    if red_confirm:
        banners.append(
            alert_banner(
                f"ยืนยันสี Red ต่อเนื่องครบวันที่ {az_streak}", "#FBE9E8", "#DA3832"
            )
        )
        alt_tags.append(f"Red วันที่ {az_streak}")

    if az_changed or atr_changed:
        changed_names = []
        if az_changed:
            changed_names.append("ActionZone")
        if atr_changed:
            changed_names.append("ATR Trail")
        banners.append(
            alert_banner(
                f"สัญญาณเปลี่ยนสี: {' + '.join(changed_names)}", "#FEF08A", "#713F12"
            )
        )
        alt_tags.append("เปลี่ยนสี")

    if live_shift_lines:
        banners.append(
            alert_banner(
                "แท่งสดมีแนวโน้มเปลี่ยนสีตอน 07:00 น. พรุ่งนี้", "#E0E7FF", "#1E3A8A"
            )
        )
        alt_tags.append("แท่งสดลุ้นเปลี่ยนสี")

    prefix = f"[{' | '.join(alt_tags)}] " if alt_tags else ""
    close_alt = f"ปิด ${close_price:,.2f} ({pct_str})"
    live_alt = f"สด ${live_price:,.2f} ({live_pct_str})"
    prices_alt = f"{live_alt} | {close_alt}" if intraday else f"{close_alt} | {live_alt}"
    alt_text = f"{prefix}[{run_th_str}] BTCUSDT {prices_alt} | {summary_text}"

    if intraday:
        title = "BTCUSDT อัปเดตระหว่างวัน"
        header_color = INTRADAY_COLOR
        price_lines = [
            {
                "type": "text",
                "text": f"ราคาสดตอนนี้: ${live_price:,.2f} ({live_pct_str} หลังปิดแท่ง)",
                "size": "sm",
                "weight": "bold",
                "color": "#FFFFFF",
                "margin": "xs",
                "wrap": True,
            },
            {
                "type": "text",
                "text": f"ปิด 07:00 น.: ${close_price:,.2f} ({pct_str})",
                "size": "xs",
                "color": "#FFFFFFF2",
                "margin": "xs",
                "wrap": True,
            },
        ]
    else:
        title = "BTCUSDT Daily Signal (1D)"
        header_color = accent_color
        price_lines = [
            {
                "type": "text",
                "text": f"ปิด 07:00 น.: ${close_price:,.2f} ({pct_str})",
                "size": "sm",
                "weight": "bold",
                "color": "#FFFFFF",
                "margin": "xs",
                "wrap": True,
            },
            {
                "type": "text",
                "text": f"ราคาสดตอนนี้: ${live_price:,.2f} ({live_pct_str} หลังปิดแท่ง)",
                "size": "xs",
                "weight": "bold",
                "color": "#FFFFFFF2",
                "margin": "xs",
                "wrap": True,
            },
        ]

    header_contents = list(banners) + [
        {
            "type": "text",
            "text": f"{run_th_str} น. (เวลาไทย)",
            "size": "xs",
            "color": "#FFFFFFCC",
            "margin": "sm" if banners else "none",
        },
        {
            "type": "text",
            "text": title,
            "size": "lg",
            "weight": "bold",
            "color": "#FFFFFF",
            "margin": "xs",
            **({"wrap": True} if intraday else {}),
        },
        *price_lines,
        {
            "type": "text",
            "text": f"อ้างอิงแท่งปิดล่าสุด: {candle_close_th_str} น.",
            "size": "xxs",
            "color": "#FFFFFFCC",
            "margin": "xs",
        },
    ]

    if live_shift_lines:
        live_box_bg = "#EEF2FF"
        live_box_title_color = "#3730A3"
        live_box_body = "\n".join(live_shift_lines)
    else:
        live_box_bg = "#F8FAFC"
        live_box_title_color = "#475569"
        live_box_body = "หากราคาทรงตัวแถวนี้จนถึง 07:00 น. พรุ่งนี้ ทั้ง 2 ตัวจะยังอยู่สีเดิม"

    live_box = {
        "type": "box",
        "layout": "vertical",
        "backgroundColor": live_box_bg,
        "cornerRadius": "8px",
        "paddingAll": "10px",
        "contents": [
            {
                "type": "text",
                "text": "แนวโน้มแท่ง 1D ที่กำลังวิ่งอยู่ (ยังไม่ปิดแท่ง)",
                "size": "xxs",
                "weight": "bold",
                "color": live_box_title_color,
            },
            {
                "type": "text",
                "text": live_box_body,
                "size": "xs",
                "color": "#0F172A",
                "wrap": True,
                "margin": "xs",
            },
        ],
    }

    bubble = {
        "type": "bubble",
        "size": "mega",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": header_color,
            "paddingAll": "16px",
            "contents": header_contents,
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "md",
            "paddingAll": "16px",
            "contents": [
                *([live_box] if intraday else []),
                {
                    "type": "box",
                    "layout": "vertical",
                    "contents": [
                        section_header("1) CDC ActionZone V3", az_changed),
                        kv_row("สถานะล่าสุด", az_now),
                        kv_row("ต่อเนื่อง", f"วันที่ {az_streak} ในสีปัจจุบัน"),
                        kv_row("วันก่อนหน้า", az_prev),
                        kv_row("ทิศทางเส้น EMA", ema_trend),
                        kv_row("EMA12", f"${ema12:,.0f}"),
                        kv_row("EMA26 (ห่าง)", fmt_dist_from_close(close_price, ema26)),
                    ],
                },
                {"type": "separator", "color": "#E2E8F0"},
                {
                    "type": "box",
                    "layout": "vertical",
                    "contents": [
                        section_header("2) CDC ATR Trailing Stop V2.1", atr_changed),
                        kv_row("สถานะล่าสุด", atr_now),
                        kv_row("ต่อเนื่อง", f"วันที่ {atr_streak} ในสีปัจจุบัน"),
                        kv_row("วันก่อนหน้า", atr_prev),
                        kv_row("Trail1", f"${t1:,.0f}"),
                        kv_row("Trail2 (ห่าง)", fmt_dist_from_close(close_price, t2)),
                    ],
                },
                *([] if intraday else [live_box]),
                {
                    "type": "box",
                    "layout": "vertical",
                    "backgroundColor": badge_bg,
                    "cornerRadius": "8px",
                    "paddingAll": "12px",
                    "contents": [
                        {
                            "type": "text",
                            "text": "สรุปสัญญาณรวม (ยืนยันจากแท่งปิด 07:00 น.)",
                            "size": "xxs",
                            "weight": "bold",
                            "color": accent_color,
                        },
                        {
                            "type": "text",
                            "text": summary_text,
                            "size": "xs",
                            "weight": "bold",
                            "color": "#0F172A",
                            "wrap": True,
                            "margin": "xs",
                        },
                    ],
                },
            ],
        },
        "footer": {
            "type": "box",
            "layout": "vertical",
            "paddingStart": "16px",
            "paddingEnd": "16px",
            "paddingBottom": "14px",
            "paddingTop": "0px",
            "contents": [
                {
                    "type": "button",
                    "style": "secondary",
                    "height": "sm",
                    "action": {
                        "type": "uri",
                        "label": "เปิดคู่เทรด BTC/USDT (Binance)",
                        "uri": BINANCE_TRADE_URL,
                    },
                }
            ],
        },
    }
    return {
        "type": "flex",
        "altText": alt_text[:400],
        "contents": bubble,
    }


def require_env(name):
    """อ่านค่าตัวแปรสภาพแวดล้อม หากไม่มีค่าให้ raise ทันที พร้อมระบุชื่อที่ขาด"""
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"ตั้งค่า env ไม่ครบ: ไม่พบค่าของ {name}")
    return value


def push_line(message):
    """ส่งข้อความเข้า LINE และส่งซ้ำเมื่อเครือข่ายล่มหรือ LINE ตอบ 5xx

    ใช้ X-Line-Retry-Key เดิมทุกครั้ง เพื่อไม่ให้ได้รับข้อความซ้ำ
    """
    token = require_env("LINE_CHANNEL_ACCESS_TOKEN")
    user_id = require_env("LINE_USER_ID")
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "X-Line-Retry-Key": str(uuid.uuid4()),
    }
    attempts = len(LINE_RETRY_DELAYS) + 1
    for attempt in range(attempts):
        try:
            resp = requests.post(
                LINE_PUSH_URL,
                headers=headers,
                json={"to": user_id, "messages": [message]},
                timeout=15,
            )
        except (requests.ConnectionError, requests.Timeout) as e:
            error = f"เชื่อมต่อ LINE ไม่สำเร็จ: {type(e).__name__}"
        else:
            if resp.status_code < 300:
                return
            if resp.status_code == 409 and attempt > 0:
                return  # LINE รับข้อความจากรอบก่อนไปแล้ว
            error = f"LINE ตอบ HTTP {resp.status_code}: {resp.text[:300]}"
            if resp.status_code < 500:
                raise RuntimeError(error)
        if attempt < len(LINE_RETRY_DELAYS):
            print(f"{error} (ครั้งที่ {attempt + 1}/{attempts}) กำลังลองใหม่")
            time.sleep(LINE_RETRY_DELAYS[attempt])
    raise RuntimeError(error)


def is_intraday(now_ms, last_close_ms):
    """รอบระหว่างวัน = ผ่านเวลาปิดแท่งล่าสุดมาแล้วตั้งแต่ INTRADAY_AFTER_HOURS ชั่วโมง"""
    return now_ms - last_close_ms >= INTRADAY_AFTER_HOURS * 60 * 60 * 1000


def main():
    bars, live_bar = fetch_klines_with_live()
    last_bar = bars[-1]
    prev_bar = bars[-2]
    close_price = last_bar["close"]
    prev_close = prev_bar["close"]
    change_24h_pct = ((close_price - prev_close) / prev_close) * 100.0

    live_price = live_bar["close"]
    live_vs_close_pct = ((live_price - close_price) / close_price) * 100.0

    now_ms = int(time.time() * 1000)
    now_th = datetime.fromtimestamp(now_ms / 1000, tz=TH_TZ)
    run_th_str = now_th.strftime("%d/%m/%Y %H:%M")

    candle_close_th = datetime.fromtimestamp(
        (last_bar["close_time_ms"] + 1) / 1000, tz=TH_TZ
    )
    candle_close_th_str = candle_close_th.strftime("%d/%m %H:%M")

    (
        az_key,
        az_now,
        az_prev,
        az_changed,
        az_streak,
        golden_cross,
        death_cross,
        green_confirm,
        red_confirm,
        ema12,
        ema26,
        ema_trend,
    ) = calc_action_zone(bars)
    atr_key, atr_now, atr_prev, atr_changed, atr_streak, t1, t2 = calc_atr_trailing_stop(
        bars
    )

    bars_with_live = bars + [live_bar]
    live_az_key, live_az_label, *_ = calc_action_zone(bars_with_live)
    live_atr_key, live_atr_label, *_ = calc_atr_trailing_stop(bars_with_live)

    live_shift_lines = []
    if live_az_key != az_key:
        live_shift_lines.append(f"• ActionZone: {az_now} → {live_az_label}")
    if live_atr_key != atr_key:
        live_shift_lines.append(f"• ATR Trail: {atr_now} → {live_atr_label}")

    summary_text, accent_color, badge_bg = summarize_combined(az_key, atr_key)

    flex_msg = build_flex_message(
        run_th_str=run_th_str,
        candle_close_th_str=candle_close_th_str,
        close_price=close_price,
        change_24h_pct=change_24h_pct,
        live_price=live_price,
        live_vs_close_pct=live_vs_close_pct,
        live_shift_lines=live_shift_lines,
        az_now=az_now,
        az_prev=az_prev,
        az_changed=az_changed,
        az_streak=az_streak,
        golden_cross=golden_cross,
        death_cross=death_cross,
        green_confirm=green_confirm,
        red_confirm=red_confirm,
        ema12=ema12,
        ema26=ema26,
        ema_trend=ema_trend,
        atr_now=atr_now,
        atr_prev=atr_prev,
        atr_changed=atr_changed,
        atr_streak=atr_streak,
        t1=t1,
        t2=t2,
        summary_text=summary_text,
        accent_color=accent_color,
        badge_bg=badge_bg,
        intraday=is_intraday(now_ms, last_bar["close_time_ms"] + 1),
    )
    push_line(flex_msg)


def send_line_error(err):
    text = f"btc-indicator-alert รันไม่สำเร็จ: {type(err).__name__}: {err}"
    push_line({"type": "text", "text": text[:2000]})


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        try:
            send_line_error(e)
        except Exception as notify_err:
            print(f"ส่งแจ้งเตือนข้อผิดพลาดเข้า LINE ไม่สำเร็จ: {notify_err}")
        raise
