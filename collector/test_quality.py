"""Regression checks run before any paid discovery or publication."""
import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import collect
import integrity
import run
from test_collect import item
from test_recovery import post


def row(**extra):
    return collect.blank(**{**dict(event="WS大会", placement="優勝", sourceUrl=post(111),
                                   player="A", sourceName="X", evidence="primary"), **extra})


def parse(text, hint=None, account="Shop"):
    url = post(111, account)
    html = f'<blockquote><p>{text}</p><a href="{url}">September 5, 2026</a></blockquote>'
    return collect.parse_x(dict(url=url, html=html), url, hint)


class IdentityTests(unittest.TestCase):
    def test_real_data_survives_review_replay_twice(self):
        source = run.ROOT / "data"
        with tempfile.TemporaryDirectory() as tmp, patch.object(collect, "ROOT", Path(tmp)), \
                patch.object(sys, "argv", ["collect.py", "--merge-only"]), contextlib.redirect_stdout(io.StringIO()):
            shutil.copytree(source, Path(tmp) / "data")
            def dataset():
                return json.loads((Path(tmp)/"data/results.json").read_text(encoding="utf-8"))
            before = dataset()
            collect.main()
            first = dataset()
            collect.main()
            self.assertEqual(dataset()["results"], first["results"])
            self.assertEqual(first["idAliases"], integrity.APPROVED)
            integrity.ensure_existing_ids(before, first, set())
            by_id = {r["id"]:r for r in first["results"]}
            self.assertFalse(set(by_id) & set(integrity.APPROVED))
            rekeyed = [{**r,"id":collect.key(r)} for r in first["results"]]
            self.assertEqual(collect.merge(first["results"],rekeyed),first["results"])
            replay = [r for r in before["results"] if r["id"] in integrity.APPROVED]
            again = collect.merge(first["results"],replay)
            self.assertEqual({r["id"] for r in again},set(by_id))
            self.assertEqual(collect.merge(again,replay),again)
            kg = by_id["06a4028d9a4271c825e63bc4"]
            self.assertEqual((kg["title"], kg["eventDate"]), ("アイドルマスター シャイニーカラーズ", "2026-09-05"))
            self.assertEqual(by_id["fa7df20fabd41a3bfa7e4b57"]["role"], "先鋒")
            self.assertEqual(by_id["275d3d060abbcbb27a691539"]["title"], "GA文庫")
            for key in ("46ff415469dd67b758a41cf8", "e3ca35fd5e5502f102b30651"):
                self.assertTrue(by_id[key]["images"] and by_id[key]["relatedSources"] and by_id[key]["player"])

    def test_no_invented_redirects_or_missing_targets(self):
        old, new = next(iter(integrity.APPROVED.items()))
        for mapping in ({old:"fake"}, {"fake":new}, {new:new}, {new:old, old:new}):
            with self.subTest(mapping=mapping), self.assertRaises(ValueError):
                integrity.check_ids({"results":[{"id":new}], "idAliases":mapping})
        with self.assertRaises(RuntimeError):
            integrity.ensure_existing_ids(dict(results=[dict(id=new)],idAliases={old:new}),
                                          dict(results=[dict(id=new)]),set())

    def test_preserve_evidence_per_result_not_only_global_count(self):
        image = dict(url="https://example.org/1",sourceUrl=post(111))
        a = row(images=[image],relatedSources=[dict(url=post(222))])
        b = row(sourceUrl=post(333))
        for change in (dict(images=[]), dict(relatedSources=[]), dict(evidence="repost")):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                integrity.ensure_existing_ids(dict(results=[a,b]), dict(results=[{**a,**change},
                    {**b,"images":[image],"relatedSources":a["relatedSources"]}]),set())

    def test_invalid_pairs_fail_before_merge(self):
        a = row()
        for change in (dict(player="B"),dict(placement="2位"),dict(sourceUrl=post(222)),dict(role="大将")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                integrity.consolidate([a,{**a,"id":"dup",**change}],{"dup":a["id"]})

    def test_distinct_players_with_legacy_key_collision(self):
        a, b = row(title="GA文庫"),row(title="GA文庫",player="B")
        self.assertEqual(a["id"],b["id"])
        result = collect.merge([a],[b,b])
        self.assertEqual({r["player"] for r in result},{"A","B"})
        self.assertEqual(collect.merge(result,[a,b]),result)

    def test_separate_slots_even_for_same_player_and_title(self):
        slots = [row(entryKey="優勝||A|"+n, title="GA文庫") for n in ("1st","2nd")]
        self.assertEqual(len(collect.merge([],slots*2)),2)

    def test_official_roles_and_placeholders(self):
        a = row(sourceUrl="https://ws-tcg.com/deckrecipe/1/",player="[先鋒] A",title="GA文庫")
        b = row(sourceUrl=a["sourceUrl"],role="先鋒",title="-")
        merged = collect.merge([a],[b])
        self.assertEqual(len(merged),1)
        self.assertEqual(merged[0]["title"],"GA文庫")
        self.assertFalse(integrity.same_entry(a,{**b,"role":"大将"}))
        self.assertFalse(integrity.same_entry(a,{**b,"player":"[2nd] A"}))

    def test_empty_duplicate_and_blank_fields(self):
        for bad in ([],[row(),row()]):
            with self.assertRaises(ValueError):
                integrity.check_ids(dict(results=bad))
        for field in ("id","placement","sourceUrl","sourceName","event","publishedAt"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                collect.validate({**row(),field:"2026-09-01garbage" if field=="publishedAt" else "  "})


class ExtractionTests(unittest.TestCase):
    def test_title_first_is_publisher_specific(self):
        body="WS公認大会<br>優勝 ガルパン（A）<br>準優勝 東方（B）"
        corrected=parse(body,account="NeoKokufu")
        self.assertEqual([(r["player"],r["title"]) for r in corrected],[("A","ガルパン"),("B","東方")])
        self.assertEqual(parse(body)[0]["player"],"ガルパン")
        old=row(sourceUrl=post(111,"NeoKokufu"),player="ガルパン",title="A",entryKey="優勝||ガルパン|")
        merged=collect.merge([old],corrected*2)
        self.assertEqual(len(merged),2)
        self.assertEqual(next(r for r in merged if r["id"]==old["id"])["player"],"A")
        self.assertFalse(collect.verified_correction(old,{**corrected[0],"player":"C"}))

    def test_qualification_scores_are_never_player_or_title(self):
        body="WS非公認大会<br>優勝 ALL 8扉(予選5-1)<br>準優勝 IMS 4写4扉(予選5-1)<br>準決勝<br>STS 8宝(予選6-0)"
        corrected=parse(body,account="ButterBeer_TCG")
        self.assertEqual([(r["placement"],r["player"],r["title"],r["deck"]) for r in corrected],
                         [("優勝",None,"ALL","8扉"),("準優勝",None,"IMS","4写4扉")])
        self.assertFalse(parse(body))
        self.assertFalse(collect.coded_podium("優勝 ALL 8扉(予選5-1) 準決勝 STS 8宝(予選6-0)"))

    def test_no_duplicate_after_fixing_anonymous_deck(self):
        old=row(sourceUrl=post(111,"ButterBeer_TCG"),player="STS 8宝",title="予選6-0",
                placement="準優勝",entryKey="準優勝||STS 8宝|")
        new=parse("WS非公認大会<br>優勝<br>ALL 8扉(予選5-1)<br>準優勝<br>IMS 4写4扉(予選5-1)",account="ButterBeer_TCG")[1]
        result=collect.merge([old],[new,new])
        self.assertEqual(len(result),1)
        self.assertEqual((result[0]["id"],result[0]["player"],result[0]["title"]),(old["id"],None,"IMS"))
        self.assertEqual(collect.merge(result,[new]),result)
        self.assertFalse(collect.verified_correction(old,{**new,"placement":"優勝"}))

    def test_split_descriptive_winner_from_deck(self):
        old=row(player="ステラソラを使用されたA")
        new=parse("WSショップ大会、本日の優勝はステラソラを使用されたAさんでした。",old)[0]
        self.assertEqual((new["deck"],new["player"]),("ステラソラ","A"))
        self.assertEqual(collect.merge([old],[new,new])[0]["id"],old["id"])
        self.assertFalse(collect.verified_correction(old,{**new,"sourceUrl":post(222)}))

    def test_semifinal_line_does_not_replace_runner_up(self):
        entries=collect.ranked_entries(["準優勝","A(タイトルA)","準決勝","B(タイトルB)"])
        self.assertEqual([(e["player"],e["title"]) for e in entries],[("A","タイトルA")])

    def test_other_games_and_prize_announcements(self):
        for text in ("WS大会 参加者募集中 優勝賞品:BOX", "WS大会 参加者10名 優勝者には賞品",
                     "WS大会 ヴァイスシュヴァルツ ロゼ 結果 優勝はAさん", "WSB大会 WS大会 結果 優勝はAさん",
                     "【WS】WSR大会結果 優勝はAさん","WS大会 結果 第12位"):
            with self.subTest(text=text):
                self.assertFalse(parse(text))
        self.assertTrue(parse("WS大会 結果 優勝はAさん<br>使用タイトル：ブラウンダスト2"))

    def test_separate_deck_title_and_next_event(self):
        r = parse("WS大会 結果 優勝者：テストさん<br>使用デッキ:8枝<br>使用タイトル：サマポケ<br>次回は2027年1月10日")[0]
        self.assertEqual((r["player"],r["deck"],r["title"],r["eventDate"]),("テスト","8枝","Summer Pockets",None))
        self.assertEqual(collect.result_date("2026年8月1日の結果 次回 2026年9月10日","2026-08-02"),"2026-08-01")
        self.assertIsNone(collect.result_date("2026年8月3日予定","2026-08-02"))

    def test_instructions_not_a_deck_name(self):
        self.assertEqual(parse("第3回WSテストCS 結果<br>優勝<br>A選手<br>使用上の注意を読んでください"),[])

    def test_no_multiple_post_or_wrong_domain_attribution(self):
        for url in (post(222), "https://x.com/Shop/status/222abc"):
            report = item("【WS】GA文庫優勝デッキレシピ(店舗)【ヴァイスシュヴァルツ】","優勝はAさん")
            content = list(report)[-1]
            if url.endswith("abc"):
                content.text = content.text.replace("https://twitter.com/store/status/123456789",url)
            else:
                content.text = content.text.replace("</blockquote>",f'<a href="{url}">他</a></blockquote>')
            self.assertFalse(collect.parse_repost(report))
        report = item("【WS】GA文庫優勝デッキレシピ(店舗)【ヴァイスシュヴァルツ】","優勝はAさん")
        report.find("link").text = "https://ws4696.xyz.example.org/post"
        self.assertFalse(collect.parse_repost(report))

    def test_empty_first_page_cannot_hide_feed_outage(self):
        feed=Mock()
        feed.get.return_value="<rss><channel/></rss>"
        with self.assertRaises(ValueError):
            collect.collect_feed(feed,dict(url="https://ws4696.xyz/feed/"),1,[])


class OperationsTests(unittest.TestCase):
    def test_recovery_slots_and_rejected_posts(self):
        posts = [dict(url=post(i)) for i in range(30)] + [
            dict(url=post(i),lastCheckOutcome="parsed") for i in range(30,40)]
        batch = collect.x_queue(dict(posts=posts),{}, {post(30).lower()},False)
        self.assertEqual(len(batch),39)
        self.assertEqual(sum(collect.needs_recovery(e) for u,e in batch[:20]),4)
        self.assertNotIn(post(30),[u for u,e in batch])

    def test_recovery_survives_later_error_with_different_casing(self):
        now = datetime.now(timezone.utc)
        posts = [dict(url=post(1),lastCheckOutcome="parsed",lastCheckedAt=(now-timedelta(days=3)).isoformat()),
                 dict(url=post(1,"SHOP"),lastCheckOutcome="error",lastCheckedAt=now.isoformat())]
        self.assertEqual(collect.pending_recovery(dict(posts=posts),[],set()),{post(1).lower()})
        self.assertFalse(collect.x_queue(dict(posts=posts),{},set(),False))
        posts[1]["lastCheckedAt"] = (now-timedelta(days=2)).isoformat()
        self.assertEqual(len(collect.x_queue(dict(posts=posts),{},set(),False)),1)

    @patch("collect.time.sleep")
    def test_rate_limit_stops_both_adapters_without_losing_pending(self, _):
        with tempfile.TemporaryDirectory() as tmp, patch.object(collect,"ROOT",Path(tmp)):
            path = Path(tmp)/"collector/x_sources.json"
            path.parent.mkdir()
            path.write_text(json.dumps(dict(posts=[dict(url=post(1),lastCheckOutcome="parsed", eventKind="cs"),
                                                   dict(url=post(2))])))
            fetch = Mock()
            fetch.raw.side_effect = HTTPError(post(1),429,"stop",{},None)
            self.assertEqual(collect.collect_x(fetch,dict(id="cs"),1,[])[1],1)
            with self.assertRaises(RuntimeError):
                collect.collect_x(fetch,dict(id="x"),1,[])
            self.assertEqual(fetch.raw.call_count,1)
            self.assertTrue(json.loads(path.read_text())["posts"][0]["recoveryPending"])

    def test_zero_page_checks_and_rate_limit_are_blocking(self):
        src = [dict(id=k,status="ok") for k in ("official","x","cs","reposts","discovery","cs_discovery")]
        src[0].update(count=0)
        src[-1].update(requests=0)
        src[1].update(status="partial",failed=1,attempted=12,accessLimited=True)
        self.assertEqual(run.blocking_sources(src),["cs_discovery","official","x"])

    def test_only_today_and_matching_budget_can_be_reused(self):
        now=datetime(2026,12,29,15,20,tzinfo=timezone.utc)
        budget={"day":"2026-12-30","dailyAttempts":26}
        data=dict(sources=[dict(id="discovery",checkedAt=now.isoformat(),budget=budget,status="ok")])
        config=dict(lastDiscoveryAt=budget["day"],tavilyBudget=budget)
        cached=run.cached_discovery(data,config,now)
        self.assertEqual((cached["checkedAt"],cached["searchesThisRun"]),(now.isoformat(),0))
        self.assertNotIn("reused",data["sources"][0])
        for settings,when in ((config,now+timedelta(days=1)), ({**config,"tavilyBudget":{}},now)):
            with self.assertRaises(RuntimeError):
                run.cached_discovery(data,settings,when)
        data["sources"][0]["status"]="partial"
        with self.assertRaises(RuntimeError):
            run.cached_discovery(data,config,now)

    def test_real_pipeline_offline_and_corrupted_output(self):
        root = run.ROOT
        with tempfile.TemporaryDirectory() as tmp, patch.object(run,"ROOT",Path(tmp)), \
                patch.object(run,"discover") as search, patch.object(run,"discover_cs") as cs, \
                contextlib.redirect_stdout(io.StringIO()):
            shutil.copytree(root/"collector",Path(tmp)/"collector",ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copytree(root/"data",Path(tmp)/"data")
            # No source configured. Prior successes cannot mask missing adapters.
            run.write("collector/sources.json",[])
            search.return_value = dict(id="discovery",status="ok")
            cs.return_value = dict(id="cs_discovery",status="ok",requests=1)
            run.main([])
            self.assertEqual(run.read(".run-status.json")["blockingSources"],["cs","official","reposts","x"])
            run.verify_snapshot()
            run.write("public-data/results.json",{"results":[]})
            with self.assertRaises(RuntimeError):
                run.verify_snapshot()

    def test_break_before_publish_on_collection_failure(self):
        root = run.ROOT
        with tempfile.TemporaryDirectory() as tmp, patch.object(run,"ROOT",Path(tmp)), \
                patch.object(run,"discover",side_effect=ValueError("test")), patch.object(run,"discover_cs"), \
                patch.object(run.subprocess,"run") as command:
            shutil.copytree(root/"data",Path(tmp)/"data")
            (Path(tmp)/"collector").mkdir()
            shutil.copyfile(root/"collector/x_sources.json",Path(tmp)/"collector/x_sources.json")
            command.return_value.returncode=1
            with self.assertRaises(RuntimeError):
                run.main([])
            self.assertFalse((Path(tmp)/"public-data").exists())


if __name__ == "__main__":
    unittest.main()
