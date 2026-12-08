from __future__ import annotations

from collections import Counter
from typing import Any

from loguru import logger
from playwright.sync_api import Error as PlaywrightError

from src.browser.anti_detection import random_delay
from src.rewards.panel_parser import REWARDS_PANEL_URL, PanelParser, TaskCard, find_task
from src.tasks.keyword_search import KeywordSearchTask
from src.tasks.puzzle import PuzzleTask
from src.tasks.quiz import QuizTask
from src.tasks.visit import VisitTask


class DailyActivitiesTask:
    VERIFY_ATTEMPTS = 4
    VERIFY_DELAY_MS = 2_000

    def __init__(self, context: Any, config: dict[str, Any]):
        self.context = context
        self.config = config

    def run(self) -> dict[str, list[str]]:
        page = self.context.new_page()
        results: dict[str, list[str]] = {
            "completed": [],
            "failed": [],
            "skipped": [],
        }
        try:
            parser = PanelParser(page)
            for _ in range(2):
                if self._load_panel(page, parser):
                    break
            else:
                results["failed"].append("Rewards 面板未找到")
                parser.capture_diagnostics("rewards-panel-not-found")
                return results

            tasks = parser.parse_tasks(timeout_ms=8_000)
            if not tasks:
                if parser.daily_set_is_complete():
                    logger.info("今日每日设置已全部完成")
                    results["skipped"].append("每日设置 (已完成)")
                    return results
                results["failed"].append("未解析到奖励活动")
                parser.capture_diagnostics("rewards-activities-empty")
                return results

            daily_count = sum(task.section == "daily" for task in tasks)
            logger.info(
                f"识别到 {len(tasks)} 个奖励活动 "
                f"(每日设置 {daily_count}，额外活动 {len(tasks) - daily_count})"
            )
            title_counts = Counter(task.title for task in tasks)
            for index, original in enumerate(tasks, 1):
                label = original.title
                if title_counts[label] > 1:
                    section = "每日设置" if original.section == "daily" else "额外活动"
                    label = f"{label}（{section}，第 {index} 项）"
                reason = self._skip_reason(original)
                if reason:
                    results["skipped"].append(f"{label} ({reason})")
                    continue
                task = self._rebind_task(page, parser, original)
                if task is None:
                    if parser.task_state(original) == "completed":
                        results["skipped"].append(f"{label} (已完成)")
                    else:
                        results["failed"].append(f"{label} (卡片无法唯一匹配)")
                    continue
                reason = self._skip_reason(task)
                if reason:
                    results["skipped"].append(f"{label} ({reason})")
                    continue

                try:
                    action_succeeded = self._run_task(page, task)
                    if not action_succeeded:
                        logger.debug(f"活动落地页未识别，继续复核 Rewards 状态: {task.title}")
                except Exception as exc:
                    logger.warning(f"活动动作异常，继续复核 [{task.title}]: {exc}")

                if self._wait_for_completion(page, task):
                    results["completed"].append(label)
                else:
                    results["failed"].append(f"{label} (未确认完成)")
                random_delay(1, 2)
            return results
        finally:
            page.close()

    def _skip_reason(self, task: TaskCard) -> str:
        # Skip before rebinding: unavailable offers can disappear or have no
        # actionable link, and must not turn into a matching/verification failure.
        if task.completed:
            return "已完成"
        if not task.available:
            return "未解锁"
        if task.task_type == "video":
            return "暂不支持视频任务"
        if task.task_type in self.config["daily_activities"].get("skip_types", []):
            return "配置跳过"
        if task.task_type not in {"keyword_search", "puzzle", "quiz", "visit"}:
            return f"不支持 {task.task_type}"
        return ""

    @staticmethod
    def _load_panel(page: Any, parser: PanelParser) -> bool:
        try:
            page.goto(REWARDS_PANEL_URL, wait_until="domcontentloaded")
            return parser.open_panel()
        except PlaywrightError as exc:
            logger.warning(f"加载 Rewards 面板失败 ({type(exc).__name__})")
            return False

    @staticmethod
    def _rebind_task(page: Any, parser: PanelParser, original: TaskCard) -> TaskCard | None:
        candidates = parser.parse_tasks()
        if not candidates and DailyActivitiesTask._load_panel(page, parser):
            candidates = parser.parse_tasks(timeout_ms=8_000)
        return find_task(original, candidates)

    def _wait_for_completion(self, page: Any, task: TaskCard) -> bool:
        """Reload the flyout and trust only Bing's Offer Completed marker."""
        for attempt in range(1, self.VERIFY_ATTEMPTS + 1):
            page.wait_for_timeout(self.VERIFY_DELAY_MS)
            parser = PanelParser(page)
            if not self._load_panel(page, parser):
                logger.warning(f"完成校验 {attempt}/{self.VERIFY_ATTEMPTS}: Rewards 面板未找到")
                continue
            state = parser.task_state(task, timeout_ms=8_000)
            if state == "completed":
                logger.info(f"奖励活动已由 Rewards 确认完成: {task.title}")
                return True
            logger.debug(f"完成校验 {attempt}/{self.VERIFY_ATTEMPTS} 状态={state}: {task.title}")
        PanelParser(page).capture_diagnostics("activity-unconfirmed")
        return False

    def _run_task(self, page: Any, task: TaskCard) -> bool:
        logger.info(f"执行奖励活动: {task.title} ({task.task_type}, +{task.points})")
        if task.task_type == "visit":
            return VisitTask(page, task).run()
        if task.task_type == "keyword_search":
            return KeywordSearchTask(page, task).run()
        if task.task_type == "puzzle":
            return PuzzleTask(page, task, self.config).run()
        if task.task_type == "quiz":
            return QuizTask(page, task, self.config).run()
        logger.info(f"暂不支持活动类型: {task.task_type}")
        return False
