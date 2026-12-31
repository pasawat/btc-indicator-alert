import json
import os
import random
import unittest
from unittest import mock

import requests

import main

NOW_MS = 1_800_000_000_000
TODAY_MS = NOW_MS - NOW_MS % main.DAY_MS


def make_bars(closes, last_open_ms=TODAY_MS):
    first = last_open_ms - (len(closes) - 1) * main.DAY_MS
    return [
        {
            "open_time_ms": first + i * main.DAY_MS,
            "close_time_ms": first + (i + 1) * main.DAY_MS - 1,
            "high": c * 1.01,
            "low": c * 0.99,
            "close": float(c),
        }
        for i, c in enumerate(closes)
    ]


def zone(closes):
    r = main.calc_action_zone(make_bars(closes))
    keys = (
        "key label prev changed streak golden death green_ok red_ok ema12 ema26 trend"
    ).split()
    return dict(zip(keys, r))


UP = [100 + i for i in range(80)]
DOWN = [200 - i for i in range(80)]


class ActionZoneTest(unittest.TestCase):
    def test_six_colors_match_cdc_original(self):
        cases = [
            (UP, "green"),
            (UP + [170], "yellow"),
            (UP + [150], "orange"),
            (DOWN, "red"),
            (DOWN + [130], "aqua"),
            (DOWN + [145], "blue"),
        ]
        for closes, expected in cases:
            with self.subTest(expected):
                z = zone(closes)
                self.assertEqual(z["key"], expected)
                bull = expected in {"green", "yellow", "orange"}
                self.assertEqual(z["ema12"] > z["ema26"], bull)

    def test_crosses_fire_once_on_the_crossing_bar(self):
        for start, step, name, other in (
            (UP, -3, "death", "golden"),
            (DOWN, 3, "golden", "death"),
        ):
            closes, hits = list(start), []
            for _ in range(30):
                closes.append(closes[-1] + step)
                z = zone(closes)
                hits.append(z[name])
                self.assertFalse(z[other])
            self.assertEqual(sum(hits), 1, name)

    def test_red_and_green_confirm_only_on_day_2_and_3(self):
        for before, jump, step, name in (
            (UP, 60, -1, "red_ok"),
            (DOWN, 260, 1, "green_ok"),
        ):
            closes = list(before) + [jump]
            got = []
            for _ in range(5):
                z = zone(closes)
                got.append((z["streak"], z[name]))
                closes.append(closes[-1] + step)
            self.assertEqual(
                got, [(1, False), (2, True), (3, True), (4, False), (5, False)]
            )


class SummaryTest(unittest.TestCase):
    def test_all_24_combinations(self):
        for az in ("green", "yellow", "orange", "red", "aqua", "blue"):
            for atr in ("green", "bull_wick", "red", "bear_wick"):
                az_up = az in {"green", "yellow", "orange"}
                atr_up = atr in {"green", "bull_wick"}
                if az == atr == "green":
                    want = "Strong Bull"
                elif az == atr == "red":
                    want = "Strong Bear"
                elif az_up and atr_up:
                    want = "ขาขึ้นแต่ยังไม่เต็มแรง"
                elif az_up:
                    want = "เฝ้าระวังย่อตัว"
                elif atr_up:
                    want = "เริ่มฟื้นตัว"
                else:
                    want = "ขาลงแต่เริ่มมีแรงเด้ง"
                with self.subTest(az=az, atr=atr):
                    self.assertTrue(main.summarize_combined(az, atr)[0].startswith(want))


class ValidateTest(unittest.TestCase):
    def check(self, bars, now=NOW_MS):
        main.validate_klines(bars[:-1], bars[-1], now_ms=now)

    def test_good_data_passes(self):
        self.check(make_bars(UP))

    def test_gap_is_rejected(self):
        bars = make_bars(UP)
        with self.assertRaisesRegex(ValueError, "ไม่ต่อเนื่อง"):
            self.check(bars[:40] + bars[41:])

    def test_closed_last_bar_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "ไม่ล่าสุด"):
            self.check(make_bars(UP, TODAY_MS - main.DAY_MS))


def response(status, body=""):
    r = requests.Response()
    r.status_code = status
    r._content = body.encode()
    return r


@mock.patch.dict(
    os.environ, {"LINE_CHANNEL_ACCESS_TOKEN": "tok-secret", "LINE_USER_ID": "u"}
)
@mock.patch("main.time.sleep")
class LineTest(unittest.TestCase):
    def test_retry_reuses_key_and_409_means_delivered(self, _sleep):
        effects = [requests.Timeout(), response(500), response(409)]
        with mock.patch("main.requests.post", side_effect=effects) as post:
            main.push_line({"type": "text", "text": "x"})
        keys = {c.kwargs["headers"]["X-Line-Retry-Key"] for c in post.call_args_list}
        self.assertEqual((post.call_count, len(keys)), (3, 1))

    def test_4xx_fails_at_once_with_detail_and_no_token(self, _sleep):
        with mock.patch(
            "main.requests.post", return_value=response(400, "bad flex")
        ) as post:
            with self.assertRaises(RuntimeError) as ctx:
                main.push_line({})
        self.assertEqual(post.call_count, 1)
        self.assertIn("bad flex", str(ctx.exception))
        self.assertNotIn("tok-secret", str(ctx.exception))

    def test_gives_up_after_three_5xx(self, _sleep):
        with mock.patch("main.requests.post", return_value=response(503)) as post:
            with self.assertRaises(RuntimeError):
                main.push_line({})
        self.assertEqual(post.call_count, 3)


@mock.patch.dict(os.environ, {"LINE_CHANNEL_ACCESS_TOKEN": "t", "LINE_USER_ID": "u"})
@mock.patch("main.time.sleep")
class EndToEndTest(unittest.TestCase):
    def run_main(self, closes, failures=0, hours=0.1):
        raw = [
            [b["open_time_ms"], "0", str(b["high"]), str(b["low"]), str(b["close"]),
             "0", b["close_time_ms"]]
            for b in make_bars(closes)
        ]
        gets = [requests.ConnectionError()] * failures + [response(200, json.dumps(raw))]
        with mock.patch("main.requests.get", side_effect=gets), mock.patch(
            "main.requests.post", return_value=response(200)
        ) as post, mock.patch("main.time.time", return_value=TODAY_MS / 1000 + hours * 3600):
            main.main()
        return post.call_args.kwargs["json"]["messages"][0]

    def test_card_is_sent_via_fallback_url(self, _sleep):
        rng = random.Random(1)
        closes = [60000 + rng.uniform(-3000, 3000) for _ in range(300)]
        msg = self.run_main(closes, failures=2)
        self.assertEqual(msg["type"], "flex")
        self.assertLessEqual(len(msg["altText"]), 400)

    def test_row_labels_are_short_and_wrap(self, _sleep):
        card = json.dumps(self.run_main(UP)["contents"], ensure_ascii=False)
        self.assertIn('"EMA26 (ห่าง)"', card)
        self.assertIn('"Trail2 (ห่าง)"', card)
        self.assertNotIn("(ระยะห่าง)", card)
        for cell in main.kv_row("label", "value")["contents"]:
            self.assertTrue(cell["wrap"])

    def test_death_cross_reaches_the_card(self, _sleep):
        closes = list(UP)
        while not zone(closes)["death"]:
            closes.append(closes[-1] - 3)
        msg = self.run_main(closes + [closes[-1]])  # แท่งท้ายคือแท่งสด
        self.assertIn("Death Cross", msg["altText"])
        self.assertIn("Death Cross", json.dumps(msg["contents"], ensure_ascii=False))

    def test_afternoon_card_drops_closed_candle_alerts(self, _sleep):
        death = list(UP)
        while not zone(death)["death"]:
            death.append(death[-1] - 3)
        golden = list(DOWN)
        while not zone(golden)["golden"]:
            golden.append(golden[-1] + 3)
        cases = [
            (death, "Death Cross"),
            (golden, "Golden Cross"),
            (UP + [60, 59], "ยืนยันสี Red"),
            (DOWN + [260, 261], "ยืนยันสี Green"),
            (UP + [60], "สัญญาณเปลี่ยนสี"),
            (UP + [60], "เปลี่ยนสีใหม่"),
        ]
        for closes, alert in cases:
            with self.subTest(alert):
                closes = closes + [closes[-1]]
                morning = json.dumps(self.run_main(closes), ensure_ascii=False)
                noon = json.dumps(self.run_main(closes, hours=8.1), ensure_ascii=False)
                self.assertIn(alert, morning)
                self.assertNotIn(alert, noon)

    def test_afternoon_card_leads_with_live_price(self, _sleep):
        closes = UP + [150]  # แท่งสดกำลังเปลี่ยนสี
        morning = self.run_main(closes)
        noon = self.run_main(closes, hours=8.1)
        self.assertTrue(noon["altText"].startswith("[อัปเดตระหว่างวัน | แท่งสดลุ้นเปลี่ยนสี]"))
        self.assertNotIn("อัปเดตระหว่างวัน", json.dumps(morning, ensure_ascii=False))

        def texts(part):
            return json.dumps(part, ensure_ascii=False)

        header = texts(noon["contents"]["header"])
        self.assertIn("อัปเดตระหว่างวัน", header)
        self.assertIn("แท่งสดมีแนวโน้มเปลี่ยนสี", header)
        self.assertLess(header.index("ราคาสดตอนนี้"), header.index("ปิด 07:00 น."))
        live = "แนวโน้มแท่ง 1D ที่กำลังวิ่งอยู่"
        self.assertIn(live, texts(noon["contents"]["body"]["contents"][0]))
        for card in (morning, noon):
            self.assertEqual(texts(card["contents"]["body"]).count(live), 1)

    def test_intraday_starts_at_noon_thai_time(self, _sleep):
        hour = 3_600_000
        self.assertFalse(main.is_intraday(TODAY_MS + 5 * hour - 1, TODAY_MS))
        self.assertTrue(main.is_intraday(TODAY_MS + 5 * hour, TODAY_MS))


if __name__ == "__main__":
    unittest.main()
