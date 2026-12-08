from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from time import monotonic
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright

from src.rewards.panel_parser import PanelParser, find_task
from src.tasks.daily_activities import DailyActivitiesTask

FIXTURE = Path(__file__).parent / "fixtures/rewards_panel.html"


@unittest.skipUnless(os.environ.get("REWARDS_BROWSER_TESTS") == "1", "Opt-in Chromium regression")
class ActivityBrowserTests(unittest.TestCase):
    """Run real DOM/navigation against isolated, fully routed pages without a login."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.playwright = sync_playwright().start()
        try:
            cls.browser = cls.playwright.chromium.launch(channel="chromium", headless=True)
        except Exception:
            cls.playwright.stop()
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self) -> None:
        self.context = self.browser.new_context()
        self.context.route("**/*", self.route)
        self.page = self.context.new_page()
        self.completed: set[str] = set()
        self.visited: list[str] = []
        self.invites = 0
        self.daily_complete = False
        self.credit_visits = True

    def tearDown(self) -> None:
        self.context.close()

    def panel_html(self) -> str:
        return (
            FIXTURE.read_text()
            .replace("__COMPLETED_OFFERS__", json.dumps(sorted(self.completed)))
            .replace("__DAILY_COMPLETE__", json.dumps(self.daily_complete))
        )

    def route(self, route: object) -> None:
        url = urlsplit(route.request.url)
        offer = parse_qs(url.query).get("offer", [""])[0]
        if url.path == "/":
            html = """<button id="id_rh" onclick="document.querySelector('iframe').style.display='block'">
                Microsoft Rewards</button>
                <iframe src="https://rewards.bing.com/test-panel"
                    style="display:none;width:720px;height:800px"></iframe>"""
        elif url.path == "/test-panel":
            html = self.panel_html()
        elif url.path == "/test-visit":
            self.visited.append(offer)
            if self.credit_visits:
                self.completed.add(offer)
            html = (
                """<h1>推荐活动介绍</h1><button onclick="fetch('/test-invite')">发送邀请</button>"""
            )
        elif url.path == "/search":
            self.visited.append(offer)
            if self.credit_visits:
                self.completed.add(offer)
            html = '<div id="b_results">测试搜索结果</div>'
        elif url.path == "/test-quiz":
            self.visited.append(offer)
            html = f"""<h1>测试问题</h1><button role="option" onclick="
                fetch('/test-credit?offer={offer}'); document.body.textContent='Quiz complete';">
                测试答案</button>"""
        elif url.path == "/test-credit":
            self.completed.add(offer)
            html = "ok"
        elif url.path == "/test-puzzle-click":
            self.visited.append(offer)
            if self.credit_visits:
                self.completed.add(offer)
            html = "ok"
        elif url.path == "/test-shared-puzzle":
            html = "<h1>拼图完成</h1>"
        elif url.path == "/test-invite":
            self.invites += 1
            html = "unexpected invitation"
        else:
            route.abort()
            return
        route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)

    def test_hidden_preloaded_flyout_is_opened_before_scanning_all_seven_cards(self) -> None:
        self.page.goto("https://www.bing.com/")
        parser = PanelParser(self.page)
        self.assertTrue(parser.open_panel())
        cards = parser.parse_tasks()
        self.assertEqual(len(cards), 7)
        self.assertEqual(sum(card.section == "daily" for card in cards), 3)
        questions = [card for card in cards if card.title == "你是否知道答案？"]
        self.assertEqual(len(questions), 2)
        self.assertNotEqual(questions[0].task_id, questions[1].task_id)
        self.assertEqual([card.completed for card in questions], [True, False])
        self.assertTrue(all(card.task_type == "quiz" and card.points == 5 for card in questions))
        referrals = [card for card in cards if card.title == "将推荐转化为奖励"]
        self.assertEqual(
            [(card.task_type, card.points) for card in referrals], [("visit", 10), ("referral", 0)]
        )
        self.assertFalse(cards[-1].available)

    def test_parent_links_identify_same_title_cards_after_reordering(self) -> None:
        self.page.set_content("""
          <a href="https://www.bing.com/search?q=quiz&amp;offerid=one&amp;cvid=old">
            <div class="promo_cont" aria-label="Offer not Completed">
              <span class="promo-title">你是否知道答案？</span><span class="point_cont">+5</span>
            </div></a>
          <a href="https://www.bing.com/search?q=quiz&amp;offerid=two">
            <div class="promo_cont" aria-label="Offer Completed">
              <span class="promo-title">你是否知道答案？</span><span class="point_cont">✓5</span>
            </div></a>""")
        parser = PanelParser(self.page)
        original = parser.parse_tasks()[0]
        self.page.evaluate("""() => {
            const first = document.querySelector('a');
            first.href = first.href.replace('cvid=old', 'cvid=new');
            document.body.append(first);
        }""")
        candidates = parser.parse_tasks()
        self.assertEqual(len(candidates), 2)
        self.assertEqual(parser.task_state(original), "pending")
        self.assertEqual(find_task(original, candidates).task_id, original.task_id)

    def shared_puzzle_panel(self) -> str:
        return FIXTURE.with_name("rewards_shared_puzzle_panel.html").read_text().replace(
            "__COMPLETED_OFFERS__", json.dumps(sorted(self.completed))
        )

    def test_shared_puzzle_link_does_not_borrow_another_cards_completion(self) -> None:
        with patch.object(self, "panel_html", side_effect=self.shared_puzzle_panel):
            self.page.goto("https://www.bing.com/")
            parser = PanelParser(self.page)
            self.assertTrue(parser.open_panel())
            pending, completed = parser.parse_tasks()
            self.assertEqual(pending.href, completed.href)
            self.assertNotEqual(pending.task_id, completed.task_id)
            self.assertEqual(parser.task_state(pending), "pending")
            self.assertEqual(parser.task_state(completed), "completed")

            parser._root().locator('[data-scenario="weekly"]').evaluate(
                "node => node.parentElement.append(node)"
            )
            self.assertEqual(find_task(pending, parser.parse_tasks()).title, "周中拼图")
            parser._root().locator('[data-scenario="weekly"]').evaluate("node => node.remove()")
            self.assertIsNone(find_task(pending, parser.parse_tasks()))
            self.assertEqual(parser.task_state(pending), "unknown")

    @patch("src.tasks.daily_activities.random_delay")
    def test_runner_executes_pending_shared_link_puzzle_and_checks_its_own_credit(self, *_: object) -> None:
        with patch.object(self, "panel_html", side_effect=self.shared_puzzle_panel):
            result = self.runner().run()
        self.assertEqual(self.visited, ["weekly"])
        self.assertEqual(result, {
            "completed": ["周中拼图"], "failed": [], "skipped": ["完成此拼图 (已完成)"],
        })
        self.assertEqual(self.context.pages, [self.page])

    @patch("src.rewards.panel_parser.PanelParser.capture_diagnostics")
    @patch("src.tasks.daily_activities.random_delay")
    def test_shared_link_puzzle_without_its_own_credit_remains_failed(self, *_: object) -> None:
        self.credit_visits = False
        with patch.object(self, "panel_html", side_effect=self.shared_puzzle_panel):
            result = self.runner().run()
        self.assertEqual(self.visited, ["weekly"])
        self.assertEqual(result, {
            "completed": [], "failed": ["周中拼图 (未确认完成)"],
            "skipped": ["完成此拼图 (已完成)"],
        })

    def test_new_flyout_binds_one_link_per_activity_and_reads_its_own_status(self) -> None:
        self.page.set_content("""
          <main>
            <div><div><span>1,234</span><span class="text-labelControl">分</span></div></div>
            <section id="streaks"><button class="progressCard">连续打卡<br>+30</button></section>
            <section id="dailyset"><h2>每日活动</h2>
              <a href="/search?q=example"><div class="outerCard"><div class="innerCard">
                <p class="text-globalBody2Strong">示例活动</p>
                <p class="text-fgCtrlNeutralSecondaryRest">示例说明</p>
                <p class="text-metadata">+10</p></div></div></a>
            </section>
            <section id="moreactivities"><a href="/search?q=bonus">
              <p class="text-globalBody2Strong">示例活动</p>
              <p class="text-metadata">10</p><div class="text-metadata">已完成</div>
            </a></section>
          </main>""")
        parser = PanelParser(self.page)
        daily, extra = parser.parse_tasks()
        self.assertEqual((daily.section, daily.points, daily.description),
                         ("daily", 10, "示例说明"))
        self.assertEqual(daily.element.evaluate("n => n.tagName"), "A")
        self.assertEqual(extra.section, "extra")
        self.assertEqual(parser.task_state(daily), "pending")
        self.assertEqual(parser.task_state(extra), "completed")
        self.assertEqual(parser.get_current_points(), 1234)
        daily.element.evaluate("""a => {
            a.querySelector('.text-metadata').textContent = '10';
            a.insertAdjacentHTML('beforeend', '<div class="text-metadata">已完成</div>');
        }""")
        self.assertEqual(parser.task_state(daily), "completed")

    def test_nested_link_metadata_does_not_duplicate_or_strip_card(self) -> None:
        self.page.set_content("""<div class="promo_cont" aria-label="Offer not Completed">
          <a data-offer-id="nested" href="https://www.bing.com/search?q=example">
            <span class="promo-title">今日探索</span></a>
          <span class="point_cont">+10</span></div>""")
        cards = PanelParser(self.page).parse_tasks()
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0].points, 10)
        self.assertTrue(cards[0].task_id)

    def test_late_extra_cards_are_included_before_inventory_is_accepted(self) -> None:
        self.page.set_content("""<div id="daily_set_card">
          <a class="promo_cont" data-offer-id="first" href="/search?q=first">
            <span class="promo-title">每日活动</span><span class="point_cont">+10</span>
          </a></div><script>setTimeout(() => {
            document.body.insertAdjacentHTML('beforeend', `
              <a class="promo_cont" data-offer-id="late" href="/test-quiz">
                <span class="promo-title">你是否知道答案？</span>
                <span class="point_cont">+5</span></a>`);
          }, 600);</script>""")
        cards = PanelParser(self.page).parse_tasks(timeout_ms=4_000)
        self.assertEqual([card.section for card in cards], ["daily", "extra"])

    def test_slow_balance_can_use_its_full_wait_after_flyout_opens(self) -> None:
        self.context.route(
            "**/test-late-rewards",
            lambda route: route.fulfill(
                content_type="text/html; charset=utf-8",
                body="""<p>加载中</p><script>
              setTimeout(() => { document.body.innerHTML =
                '<section>1,234<span>我的积分</span></section>'; }, 7000);
            </script>""",
            ),
        )
        self.page.set_content('<iframe src="https://rewards.bing.com/test-late-rewards"></iframe>')
        parser = PanelParser(self.page)
        start = monotonic()
        self.assertTrue(parser.open_panel())
        self.assertLess(monotonic() - start, 3)
        self.assertEqual(parser.get_current_points(timeout_ms=8_000), 1234)

    def test_description_reward_claim_is_not_a_fixed_offer_chip(self) -> None:
        self.page.set_content("""<a class="promo_cont" href="/test-invite">
          <span class="promo-title">将推荐转化为奖励</span>
          <span class="promo-desc">邀请朋友可获得 +7500 积分</span></a>""")
        card = PanelParser(self.page).parse_tasks()[0]
        self.assertEqual(card.points, 0)
        self.assertEqual(card.task_type, "referral")

    def test_explicit_pending_state_wins_over_stale_checkmark(self) -> None:
        self.page.set_content("""<div class="promo_cont completed" aria-label="Offer not Completed">
          <span class="promo-title">你是否知道答案？</span>
          <span class="point_cont"><span class="checkmark">✓5</span></span></div>""")
        self.assertFalse(PanelParser(self.page).parse_tasks()[0].completed)

    def test_locks_are_scoped_to_the_offer_and_ignore_hidden_or_unlocked_icons(self) -> None:
        content = '<span class="promo-title">探索锁的历史</span><span class="point_cont">+10</span>'
        cases = [
            ('<a class="promo_cont promo_locked">CONTENT</a>', False),
            ('<a class="promo_cont offerLocked">CONTENT</a>', False),
            ('<a class="promo_cont" aria-disabled="true">CONTENT</a>', False),
            ('<a class="promo_cont" disabled>CONTENT</a>', False),
            ('<a class="promo_cont">CONTENT<i class="promo_lock">🔒</i></a>', False),
            ('<a class="promo_cont">CONTENT<i class="lockIcon" aria-hidden="true">🔒</i></a>', False),
            ('<a class="locked"><div class="promo_cont">CONTENT</div></a>', False),
            ('<div class="promo_wrapper"><i class="lock_icon">🔒</i>'
             '<a><div class="promo_cont">CONTENT</div></a></div>', False),
            ('<a class="promo_cont">CONTENT<i class="lock" hidden>🔒</i>'
             '<i class="lock_icon">🔒</i></a>', False),
            ('<a class="promo_cont">CONTENT<i aria-label="Locked">🔒</i></a>', False),
            ('<a class="promo_cont">CONTENT<i aria-label="Locked activity">🔒</i></a>', False),
            ('<a class="promo_cont">CONTENT<i aria-label="锁">🔒</i></a>', False),
            ('<a class="promo_cont">CONTENT<i aria-label="未解锁">🔒</i></a>', False),
            ('<a class="promo_cont unlocked" aria-label="Offer unlocked">CONTENT'
             '<i class="unlock_icon" aria-label="已解锁">🔓</i></a>', True),
            ('<a class="promo_cont">CONTENT<i aria-label="Unlocked">🔓</i></a>', True),
            ('<a class="promo_cont">CONTENT<i class="lock" hidden>🔒</i></a>', True),
            ('<a class="promo_cont">CONTENT<span style="display:none">'
             '<i class="lock">🔒</i></span></a>', True),
            ('<a class="promo_cont">CONTENT<i class="lock" style="opacity:0">🔒</i></a>', True),
        ]
        for markup, available in cases:
            with self.subTest(markup=markup):
                self.page.set_content(
                    '<div class="promo_list">' + markup.replace("CONTENT", content) +
                    '<a class="promo_cont"><span class="promo-title">旁边的正常活动</span>'
                    '<span class="point_cont">+5</span></a></div>'
                )
                cards = PanelParser(self.page).parse_tasks()
                self.assertEqual(len(cards), 2)
                self.assertEqual(cards[0].available, available)
                self.assertTrue(cards[1].available)

    def test_goals_and_progress_are_not_offers_but_rewarded_goal_topics_are(self) -> None:
        self.page.set_content("""
          <a class="promo_cont" href="https://rewards.bing.com/redeem/goal">
            <span class="promo-title">目标: 示例消费券</span>
            <span class="promo-desc">10,000 / 35,000 积分</span></a>
          <a class="promo_cont" href="https://rewards.bing.com/redeem/goal">
            <span class="promo-title">Goal: Puzzle gift</span>
            <span class="point_cont">500</span></a>
          <div class="promo_cont"><span class="promo-title">每日搜索</span>
            <span class="promo-desc">30 / 90 积分</span></div>
          <div class="promo_cont"><span class="promo-title">正在进行中!</span>
            <span class="point_cont">+10</span></div>
          <a class="promo_cont" href="/search?q=goals">
            <span class="promo-title">了解目标设定</span><span class="point_cont">+10</span></a>
          <a class="promo_cont" href="/search?q=habits">
            <span class="promo-title">Goal: Healthy habits</span><span class="point_cont">+10</span></a>
        """)
        cards = PanelParser(self.page).parse_tasks()
        self.assertEqual([card.title for card in cards], ["了解目标设定", "Goal: Healthy habits"])
        self.assertTrue(all(card.points == 10 for card in cards))

    def test_shared_lock_image_class_reads_the_badge_state(self) -> None:
        asset = "/rewardscdn/images/rewards/exclusivelocked/flyout_unlocked_new.svg"
        cases = [
            ('alt="已解锁图像"', True),
            ('alt="Unlocked image"', True),
            ('alt="已解鎖圖像"', True),
            ('aria-label="Unlocked"', True),
            ('title="已解锁"', True),
            (f'src="{asset}"', True),
            (f'alt="Freigeschaltet" src="https://rewards.bing.com{asset}?v=2"', True),
            ('alt="已锁定图像"', False),
            ('alt="Locked image"', False),
            (f'alt="Not unlocked" src="{asset}"', False),
            (f'alt="Not yet unlocked" src="{asset}"', False),
            (f'alt="未解锁" src="{asset}"', False),
            (f'alt="已锁定图像" src="{asset}"', False),
            ('src="/exclusivelocked/flyout_locked.svg?state=unlocked"', False),
            ('src="/flyout_unlocked_new.svg/locked.svg"', False),
            ('src="/unknown.svg"', False),
            ('', False),
        ]
        for attributes, available in cases:
            with self.subTest(attributes=attributes):
                self.page.set_content(f"""<base href="https://rewards.bing.com/">
                  <div class="promo_cont" id="exclusive_promo_cont">
                  <img class="locked_img" width="18" height="18" {attributes}>
                  <a href="/search?q=example"><span class="promo-title">专属活动</span>
                    <span class="point_cont">+15</span></a></div>""")
                card = PanelParser(self.page).parse_tasks()[0]
                self.assertEqual(card.available, available)
                self.assertFalse(card.completed)

    def test_open_padlock_does_not_override_a_disabled_card_or_another_visible_lock(self) -> None:
        badge = '<img class="locked_img" alt="已解锁图像" width="18" height="18">'
        content = '<span class="promo-title">专属活动</span><span class="point_cont">+15</span>'
        cases = [
            ('<div class="promo_cont" aria-disabled="true">CONTENT BADGE</div>', False),
            ('<div class="promo_cont promo_locked">CONTENT BADGE</div>', False),
            ('<div class="promo_cont">CONTENT BADGE<div class="locked_overlay">🔒</div></div>', False),
            ('<div class="promo_cont">CONTENT BADGE'
             '<img class="locked_img" alt="Locked image" width="18" height="18"></div>', False),
            ('<div class="promo_cont">CONTENT BADGE'
             '<img class="locked_img" alt="Locked image" hidden></div>', True),
        ]
        for markup, available in cases:
            with self.subTest(markup=markup):
                self.page.set_content(markup.replace("CONTENT", content).replace("BADGE", badge))
                self.assertEqual(PanelParser(self.page).parse_tasks()[0].available, available)

    @patch("src.tasks.daily_activities.random_delay")
    @patch("src.tasks.keyword_search.random_delay")
    @patch("src.tasks.keyword_search.smooth_scroll")
    def test_runner_executes_open_padlock_offers_and_verifies_credit(self, *_: object) -> None:
        fixture = FIXTURE.with_name("rewards_unlocked_panel.html").read_text()

        def render() -> str:
            return fixture.replace("__COMPLETED_OFFERS__", json.dumps(sorted(self.completed)))

        with patch.object(self, "panel_html", side_effect=render):
            self.page.goto("https://www.bing.com/")
            parser = PanelParser(self.page)
            self.assertTrue(parser.open_panel())
            cards = parser.parse_tasks()
            self.assertEqual([card.available for card in cards], [True, True, False])
            self.assertTrue(all(card.task_type == "keyword_search" and card.points == 15 for card in cards))
            self.assertTrue(all(not card.completed for card in cards))
            result = self.runner().run()

        self.assertEqual(self.visited, ["unlocked-one", "unlocked-two"])
        self.assertEqual(self.completed, {"unlocked-one", "unlocked-two"})
        self.assertEqual(result, {
            "completed": ["创意笔记灵感", "认识野生动物"], "failed": [],
            "skipped": ["尚未开放的活动 (未解锁)"],
        })
        self.assertEqual(self.invites, 0)

    @patch("src.tasks.daily_activities.random_delay")
    def test_only_locked_and_video_offers_produce_skips_without_visiting(self, *_: object) -> None:
        html = FIXTURE.with_name("rewards_locked_panel.html").read_text()
        with patch.object(self, "panel_html", return_value=html):
            result = self.runner().run()

        self.assertEqual(result, {
            "completed": [], "failed": [],
            "skipped": [
                "探索新知识 (未解锁)", "今日灵感 (未解锁)", "明日视频 (未解锁)",
                "观看最新视频 (暂不支持视频任务)", "今日问答 (已完成)", "推荐朋友 (配置跳过)",
            ],
        })
        self.assertEqual(self.visited, [])
        self.assertEqual(self.completed, set())
        self.assertEqual(self.invites, 0)

    @patch("src.tasks.daily_activities.random_delay")
    @patch("src.tasks.visit.random_delay")
    def test_runner_completes_daily_visit_and_extra_quiz_without_sending_invites(
        self, *_: object
    ) -> None:
        runner = self.runner()
        result = runner.run()
        self.assertEqual(self.visited, ["daily-referral", "quiz-new"])
        self.assertEqual(self.completed, {"daily-referral", "quiz-new"})
        self.assertEqual(len(result["completed"]), 2)
        self.assertEqual(len(result["skipped"]), 5)
        self.assertEqual(result["failed"], [])
        self.assertEqual(self.invites, 0)
        self.assertEqual(self.context.pages, [self.page])

    @patch("src.tasks.daily_activities.random_delay")
    def test_completed_daily_set_still_runs_extra_quiz(self, *_: object) -> None:
        self.daily_complete = True
        result = self.runner().run()
        self.assertEqual(self.visited, ["quiz-new"])
        self.assertEqual(len(result["completed"]), 1)
        self.assertEqual(result["failed"], [])
        self.assertEqual(self.invites, 0)

    @patch("src.rewards.panel_parser.PanelParser.capture_diagnostics")
    @patch("src.tasks.daily_activities.random_delay")
    @patch("src.tasks.visit.random_delay")
    def test_visited_offer_without_credit_remains_failed(self, *_: object) -> None:
        self.credit_visits = False
        self.completed.add("quiz-new")
        result = self.runner().run()
        self.assertEqual(self.visited, ["daily-referral"])
        self.assertEqual(result["completed"], [])
        self.assertEqual(len(result["failed"]), 1)
        self.assertIn("未确认完成", result["failed"][0])
        self.assertEqual(self.invites, 0)

    def runner(self) -> DailyActivitiesTask:
        runner = DailyActivitiesTask(
            self.context,
            {
                "daily_activities": {
                    "skip_types": ["referral"],
                    "quiz_timeout_sec": 5,
                    "puzzle_timeout_sec": 5,
                }
            },
        )
        runner.VERIFY_DELAY_MS = 0
        runner.VERIFY_ATTEMPTS = 2
        return runner
