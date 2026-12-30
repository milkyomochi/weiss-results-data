import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import collect
from collect import Fetcher, blank, collect_feed, collect_x, due_posts, merge, parse_x, x_queue
from discover import discover, PRIORITY
from run import blocking_sources, ensure_existing_ids


def post(n, account="Shop"):
    return f"https://x.com/{account}/status/{n}"


class RecoveryTests(unittest.TestCase):
    def test_deck_enrichment_retains_id_and_evidence_on_replay(self):
        old = blank(event="大会", placement="優勝", sourceUrl=post(1), sourceName="X",
                    evidence="primary", player="A", publishedAt="2026-09-06")
        new = blank(event="大会", placement="優勝", sourceUrl="https://ws4696.xyz/recipe/",
                    originalUrl=post(1,"shop"), sourceName="紹介記事", title="GA文庫",
                    deck="8枝", publishedAt="2026-09-10")
        merged = merge([old], [new, new])
        ensure_existing_ids({"results":[old]}, {"results":merged}, set())
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["title"], "GA文庫")
        self.assertEqual(merged[0]["deck"], "8枝")
        self.assertEqual(merged[0]["publishedAt"], old["publishedAt"])
        self.assertEqual(merged[0]["relatedSources"][0]["url"], new["sourceUrl"])
        self.assertEqual(merge(merged, [new]), merged)
        for conflict in ({"player":"B"}, {"placement":"準優勝"}):
            self.assertEqual(len(merge([old], [{**new, **conflict}])), 2)

    def test_replacing_one_id_still_blocks_publication(self):
        before, after = {"results":[{"id":"old"}]}, {"results":[{"id":"new"}]}
        with self.assertRaisesRegex(RuntimeError, "old"):
            ensure_existing_ids(before, after, set())
        ensure_existing_ids(before, after, {"old"})

    def test_oembed_account_casing_only(self):
        url = post(42, "flame_cup_unei")
        link = "https://twitter.com/FLAME_CUP_unei/status/42"
        for body, hint in (("WS大会 結果 優勝は「A」さん", {}),
                           ("第3回WSテストCS 結果<br>優勝<br>A選手<br>使用タイトル:GA文庫", {"eventKind":"cs"})):
            payload = dict(url=link, html=f'<blockquote><p>{body}</p><a href="{link}">August 29, 2026</a></blockquote>')
            self.assertEqual(parse_x(payload, url, hint)[0]["sourceUrl"], url)
            for bad in (post(42, "other"), post(43, "flame_cup_unei"), link+"0", link.replace("twitter.com", "twitter.com.invalid")):
                with self.assertRaises(ValueError):
                    parse_x({**payload, "url":bad}, url, hint)
            self.assertFalse(parse_x({**payload, "html":payload["html"].replace(link, post(43))}, url, hint))

    def test_discovery_deduplicates_handle_casing(self):
        config = dict(posts=[dict(url=post(42, "flame_cup_unei"))],
                      csOrganizers=[dict(account=a,name=a) for a in PRIORITY])
        report = discover(config, "test", lambda *_: {"results":[{"url":post(42, "FLAME_CUP_unei")}]},
                          pause=lambda _:None)
        self.assertEqual(report["count"], 0)
        self.assertEqual(len(config["posts"]), 1)

    def test_recover_only_unpublished_posts_after_new_links(self):
        now = datetime.now(timezone.utc)
        checked = dict(lastCheckOutcome="parsed", lastCheckedAt=now.isoformat())
        config = {"posts":[dict(url=post(1), **checked), dict(url=post(2), **checked),
                           dict(url=post(3), **checked), dict(url=post(4)), dict(url=post(4,"shop")),
                           dict(url=post(5), eventKind="cs", **checked),
                           dict(url=post(6), lastCheckOutcome="error",
                                lastCheckedAt=(now-timedelta(days=2)).isoformat())]}
        hints = {post(1).lower():[dict(sourceUrl=post(1))]}
        ordered = x_queue(config, hints, {post(3).lower()}, False)
        self.assertEqual([url for url, _ in ordered], [post(4), post(2), post(6)])
        self.assertEqual([url for url, _ in x_queue(config, hints, set(), True)], [post(5)])

    @patch("collect.time.sleep")
    def test_missing_post_is_audited_and_cooled_down(self, sleep):
        with tempfile.TemporaryDirectory() as tmp, patch.object(collect, "ROOT", Path(tmp)):
            path = Path(tmp)/"collector/x_sources.json"
            path.parent.mkdir()
            path.write_text(json.dumps({"posts":[{"url":post(9)}]}))
            fetch = Mock()
            fetch.raw.side_effect = HTTPError(post(9), 404, "gone", {}, None)
            rows, failed, _, attempts = collect_x(fetch, {"id":"x"}, 1, [])
            self.assertEqual((rows,failed,attempts), ([],1,1))
            meta = json.loads(path.read_text())["posts"][0]
            self.assertEqual(meta["lastCheckOutcome"], "unavailable")
            self.assertEqual(json.loads((Path(tmp)/".x-audit-x.json").read_text())[0]["httpStatus"], 404)
            checked = datetime.fromisoformat(meta["lastCheckedAt"])
            self.assertFalse(due_posts({post(9):meta}, checked+timedelta(days=2)))
            self.assertTrue(due_posts({post(9):meta}, checked+timedelta(days=8)))

    @patch("collect.time.sleep")
    def test_transient_reads_retry_once_but_not_rate_limits_or_404(self, sleep):
        fetch = Fetcher()
        for error in (TimeoutError(), HTTPError(post(1), 503, "retry", {}, None)):
            fetch._read = Mock(side_effect=[error, "ok"])
            self.assertEqual(fetch.raw(post(1)), "ok")
            self.assertEqual(fetch._read.call_count, 2)
        for code in (404, 429, 403):
            fetch._read = Mock(side_effect=HTTPError(post(1), code, "stop", {}, None))
            with self.assertRaises(HTTPError):
                fetch.raw(post(1))
            self.assertEqual(fetch._read.call_count, 1)
        fetch.retries = 6
        fetch._read = Mock(side_effect=TimeoutError())
        with self.assertRaises(TimeoutError):
            fetch.raw(post(1))
        self.assertEqual(fetch._read.call_count, 1)

    def test_bad_middle_rss_page_does_not_truncate_the_feed(self):
        fetch = Mock()
        fetch.get.side_effect = ["<rss><channel><item/></channel></rss>", "<broken>",
                                 "<rss><channel><item><title>later</title></item></channel></rss>"]
        with patch.object(collect, "parse_repost", side_effect=[[], [{"id":"later"}]]):
            rows, failures, message, attempts = collect_feed(fetch, {"url":"https://ws4696.xyz/feed/"}, 3, [])
        self.assertEqual((rows, failures, attempts), ([{"id":"later"}],1,3))
        self.assertIn("失敗ページ：2", message)

    def test_partial_coverage_vs_outages(self):
        reports = {key:dict(id=key,status="ok") for key in
                   ("official","reposts","cs","x","discovery","cs_discovery")}
        self.assertFalse(blocking_sources(reports.values()))
        reports["reposts"].update(status="partial",attempted=6,failed=1)
        reports["cs"].update(status="partial",attempted=40,failed=3)
        reports["discovery"].update(status="partial",searches=13,errors=[{}])
        self.assertFalse(blocking_sources(reports.values()))
        reports["cs"].update(failed=20)
        reports["discovery"].update(errors=[{}]*13)
        reports["official"].update(status="error")
        reports["cs_discovery"].update(status="partial")
        del reports["x"]
        self.assertEqual(blocking_sources(reports.values()),
                         ["cs","cs_discovery","discovery","official","x"])
        reports["discovery"].update(status="pending",budget={"dailyAttempts":26})
        self.assertNotIn("discovery",blocking_sources(reports.values()))

if __name__ == "__main__":
    unittest.main()
