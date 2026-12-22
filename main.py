import os
from datetime import datetime, timezone, timedelta
import requests

BINANCE_URLS = [
    "https://" + "data-api.binance.vision" + "/api/v3/klines",
    "https://" + "binance.com" + "/api/v3/klines",
]
LINE_PUSH_URL = "https://" + "api.line.me" + "/v2/bot/message/push"

SYMBOL = "BTCUSDT"
INTERVAL = "1d"
LIMIT = 300
TH_TZ = timezone(timedelta(hours=7))


def fetch_closed_klines():
    params = {"symbol": SYMBOL, "interval": INTERVAL, "limit": LIMIT}
    last_err = None
    for url in BINANCE_URLS:
        try:
            r = requests.get(url, params=params, timeout=15)
            r.raise_for_status()
            raw = r.json()
            closed = raw[:-1]
            return [
                {
                    "open_time_ms": int(k[0]),
                    "close_time_ms": int(k[6]),
                    "high": float(k[2]),
                    "low": float(k[3]),
                    "close": float(k[4]),
                }
                for k in closed
            ]
        except Exception as e:
            last_err = e
    raise RuntimeError(f"ดึงข้อมูล Binance ไม่สำเร็จ: {last_err}")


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


def calc_action_zone(bars):
    closes = [b["close"] for b in bars]
    ema12 = ema_series(closes, 12)
    ema26 = ema_series(closes, 26)

    def zone_at(i):
        c, f, s = closes[i], ema12[i], ema26[i]
        bull = f > s
        if bull and c > f:
            return "green", "🟢 Green (ขาขึ้นเต็มตัว)"
        if bull and c <= f and c > s:
            return "blue", "🔵 Blue (พักตัวในขาขึ้น)"
        if bull and c <= s:
            return "aqua", "🩵 Aqua (ย่อลึกในขาขึ้น)"
        if (not bull) and c < f:
            return "red", "🔴 Red (ขาลงเต็มตัว)"
        if (not bull) and c >= f and c < s:
            return "orange", "🟠 Orange (เด้งในขาลง)"
        return "yellow", "🟡 Yellow (ดีดแรงในขาลง)"

    now_key, now_label = zone_at(-1)
    prev_key, prev_label = zone_at(-2)
    changed = now_key != prev_key
    return now_key, now_label, prev_label, changed, ema12[-1], ema26[-1]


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

    now_key, now_label = status_at(-1)
    prev_key, prev_label = status_at(-2)
    changed = now_key != prev_key
    return now_key, now_label, prev_label, changed, t1[-1], t2[-1]


def summarize_combined(az_key, atr_key):
    az_bull_trend = az_key in {"green", "blue", "aqua"}
    atr_bull = atr_key in {"green", "bull_wick"}

    if az_key == "green" and atr_key == "green":
        return "Strong Bull — แนวโน้มหลักและระยะสั้นยืนยันขาขึ้นตรงกัน", "#15803D", "#DCFCE7"
    if az_bull_trend and not atr_bull:
        return "เฝ้าระวังย่อตัว — แนวโน้มหลักยังขึ้น แต่หลุด Trailing Stop ระยะสั้น", "#B45309", "#FEF3C7"
    if (not az_bull_trend) and atr_bull:
        return "เริ่มฟื้นตัว — ATR ตัดขึ้นไวกว่า รอ ActionZone ยืนยันตาม", "#0369A1", "#E0F2FE"
    if az_key == "red" and atr_key == "red":
        return "Strong Bear — ทั้งสองระบบยืนยันแนวโน้มขาลง", "#B91C1C", "#FEE2E2"
    return "แกว่งตัว / รอเลือกทาง — สัญญาณทั้งสองตัวยังไม่เรียงตัวเต็มที่", "#475569", "#F1F5F9"


def kv_row(label, value):
    return {
        "type": "box",
        "layout": "horizontal",
        "margin": "xs",
        "contents": [
            {"type": "text", "text": label, "size": "xs", "color": "#64748B", "flex": 4},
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


def build_flex_message(
    run_th_str,
    candle_close_th_str,
    close_price,
    change_24h_pct,
    az_now,
    az_prev,
    az_changed,
    ema12,
    ema26,
    atr_now,
    atr_prev,
    atr_changed,
    t1,
    t2,
    summary_text,
    accent_color,
    badge_bg,
):
    sign = "+" if change_24h_pct >= 0 else ""
    pct_str = f"{sign}{change_24h_pct:.2f}%"
    any_changed = az_changed or atr_changed
    prefix = "🚨 [เปลี่ยนสี] " if any_changed else ""
    alt_text = f"{prefix}[{run_th_str}] BTCUSDT ${close_price:,.2f} ({pct_str}) | {summary_text}"

    header_contents = [
        {
            "type": "text",
            "text": f"{run_th_str} น. (เวลาไทย)",
            "size": "xs",
            "color": "#FFFFFFCC",
        },
        {
            "type": "text",
            "text": "BTCUSDT Daily Signal (1D)",
            "size": "lg",
            "weight": "bold",
            "color": "#FFFFFF",
            "margin": "xs",
        },
        {
            "type": "text",
            "text": f"${close_price:,.2f}  ({pct_str} จากเมื่อวาน)",
            "size": "sm",
            "weight": "bold",
            "color": "#FFFFFF",
            "margin": "xs",
            "wrap": True,
        },
        {
            "type": "text",
            "text": f"ปิดแท่งล่าสุด: {candle_close_th_str} น.",
            "size": "xxs",
            "color": "#FFFFFFCC",
            "margin": "xs",
        },
    ]

    if any_changed:
        changed_names = []
        if az_changed:
            changed_names.append("ActionZone")
        if atr_changed:
            changed_names.append("ATR Trail")
        header_contents.insert(
            0,
            {
                "type": "box",
                "layout": "vertical",
                "backgroundColor": "#FEF08A",
                "cornerRadius": "6px",
                "paddingAll": "6px",
                "margin": "none",
                "contents": [
                    {
                        "type": "text",
                        "text": f"สัญญาณเปลี่ยนสี: {' + '.join(changed_names)}",
                        "size": "xs",
                        "weight": "bold",
                        "color": "#713F12",
                        "align": "center",
                    }
                ],
            },
        )
        header_contents[1]["margin"] = "sm"

    bubble = {
        "type": "bubble",
        "size": "mega",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": accent_color,
            "paddingAll": "16px",
            "contents": header_contents,
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "md",
            "paddingAll": "16px",
            "contents": [
                {
                    "type": "box",
                    "layout": "vertical",
                    "contents": [
                        section_header("1) CDC ActionZone V3", az_changed),
                        kv_row("สถานะล่าสุด", az_now),
                        kv_row("วันก่อนหน้า", az_prev),
                        kv_row("EMA12 / EMA26", f"${ema12:,.0f} / ${ema26:,.0f}"),
                    ],
                },
                {"type": "separator", "color": "#E2E8F0"},
                {
                    "type": "box",
                    "layout": "vertical",
                    "contents": [
                        section_header("2) CDC ATR Trailing Stop V2.1", atr_changed),
                        kv_row("สถานะล่าสุด", atr_now),
                        kv_row("วันก่อนหน้า", atr_prev),
                        kv_row("Trail1 / Trail2", f"${t1:,.0f} / ${t2:,.0f}"),
                    ],
                },
                {
                    "type": "box",
                    "layout": "vertical",
                    "backgroundColor": badge_bg,
                    "cornerRadius": "8px",
                    "paddingAll": "12px",
                    "margin": "sm",
                    "contents": [
                        {
                            "type": "text",
                            "text": "สรุปสัญญาณรวม",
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
    }
    return {
        "type": "flex",
        "altText": alt_text[:400],
        "contents": bubble,
    }


def send_line_flex(flex_payload):
    token = os.environ["LINE_CHANNEL_ACCESS_TOKEN"]
    user_id = os.environ["LINE_USER_ID"]
    resp = requests.post(
        LINE_PUSH_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        json={
            "to": user_id,
            "messages": [flex_payload],
        },
        timeout=15,
    )
    resp.raise_for_status()


def main():
    bars = fetch_closed_klines()
    last_bar = bars[-1]
    prev_bar = bars[-2]
    close_price = last_bar["close"]
    prev_close = prev_bar["close"]
    change_24h_pct = ((close_price - prev_close) / prev_close) * 100.0

    now_th = datetime.now(TH_TZ)
    run_th_str = now_th.strftime("%d/%m/%Y %H:%M")

    candle_close_th = datetime.fromtimestamp(
        (last_bar["close_time_ms"] + 1) / 1000, tz=TH_TZ
    )
    candle_close_th_str = candle_close_th.strftime("%d/%m %H:%M")

    az_key, az_now, az_prev, az_changed, ema12, ema26 = calc_action_zone(bars)
    atr_key, atr_now, atr_prev, atr_changed, t1, t2 = calc_atr_trailing_stop(bars)
    summary_text, accent_color, badge_bg = summarize_combined(az_key, atr_key)

    flex_msg = build_flex_message(
        run_th_str=run_th_str,
        candle_close_th_str=candle_close_th_str,
        close_price=close_price,
        change_24h_pct=change_24h_pct,
        az_now=az_now,
        az_prev=az_prev,
        az_changed=az_changed,
        ema12=ema12,
        ema26=ema26,
        atr_now=atr_now,
        atr_prev=atr_prev,
        atr_changed=atr_changed,
        t1=t1,
        t2=t2,
        summary_text=summary_text,
        accent_color=accent_color,
        badge_bg=badge_bg,
    )
    send_line_flex(flex_msg)


if __name__ == "__main__":
    main()
