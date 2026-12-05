"""验证校准档位、无三连、日期重试、真实 Git 批次及失败保护。"""

from collections import Counter
from datetime import date, datetime, timedelta
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("activity", ROOT / "scripts/activity.py")
activity = importlib.util.module_from_spec(spec)
spec.loader.exec_module(activity)
README = (ROOT / "README.md").read_text(encoding="utf-8")


def release(tag="v1", count=10, prerelease=False, draft=False, published="2026-11-01T00:00:00Z"):
    return {"tag_name": tag, "published_at": published, "draft": draft,
            "prerelease": prerelease, "assets": [{"download_count": count}]}


class DistributionTests(unittest.TestCase):
    def test_long_term_distribution_and_no_three_equal_days(self):
        samples = activity.planned_levels(200000)
        counts = [Counter(), Counter()]
        for offset, level in enumerate(samples):
            day = activity.SCHEDULE_START + timedelta(days=offset)
            if day.year >= 2027:
                counts[activity.is_rest_day(day)][level] += 1
        for rest, target in enumerate((activity.WORKDAY_PROBABILITIES, activity.RESTDAY_PROBABILITIES)):
            total = sum(counts[rest].values())
            self.assertEqual(set(counts[rest]), {0, 1, 2, 3, 4})
            for level, expected in enumerate(target):
                self.assertAlmostEqual(counts[rest][level] / total, expected, delta=0.005)
            print(('rest days' if rest else 'workdays') + ': ' +
                  ', '.join(f'{counts[rest][level] / total:.3%}' for level in range(5)))
        self.assertFalse(any(a == b == c for a, b, c in zip(samples, samples[1:], samples[2:])))

    def test_2026_prefix_is_unchanged(self):
        self.assertEqual(activity.planned_levels(26),
                         [1, 1, 2, 0, 2, 4, 0, 0, 1, 3, 2, 0, 1, 0, 4, 1, 1, 0, 1, 0, 2, 1, 3, 0, 1, 0])

    def test_official_2027_calendar_and_makeup_workdays(self):
        holidays, makeup = activity.official_calendar_2027()
        self.assertEqual(len(holidays), 29)
        self.assertEqual(len(makeup), 5)
        for day in makeup:
            self.assertFalse(activity.is_rest_day(day))
        for day in holidays:
            self.assertTrue(activity.is_rest_day(day))
        days = [date(2027, 1, 1) + timedelta(days=offset) for offset in range(365)]
        self.assertEqual(sum(map(activity.is_rest_day, days)), 117)
        self.assertFalse(activity.is_rest_day(date(2027, 1, 4)))
        self.assertTrue(activity.is_rest_day(date(2027, 1, 9)))
        self.assertTrue(activity.is_rest_day(date(2028, 1, 1)))
        self.assertFalse(activity.is_rest_day(date(2028, 1, 3)))

    def test_calendar_calibration_with_independent_transition_model(self):
        weights = activity.calendar_weights(2027)
        day_types = [activity.is_rest_day(date(2027, 1, 1) + timedelta(days=i)) for i in range(365)]
        state = [0.1] * 10
        totals = [[0.0] * 5 for _ in range(2)]
        for cycle in range(3):
            for rest in day_types:
                following = [0.0] * 10
                for level in range(5):
                    for run in range(2):
                        allowed = [0 if run == 1 and candidate == level else weight
                                   for candidate, weight in enumerate(weights[rest])]
                        total = sum(allowed)
                        for candidate, weight in enumerate(allowed):
                            destination = 2 * candidate + (candidate == level)
                            following[destination] += state[2 * level + run] * weight / total
                state = following
                if cycle == 2:
                    for level in range(5):
                        totals[rest][level] += sum(state[2 * level:2 * level + 2])
        for rest, target in enumerate((activity.WORKDAY_PROBABILITIES, activity.RESTDAY_PROBABILITIES)):
            for level, expected in enumerate(target):
                self.assertAlmostEqual(totals[rest][level] / day_types.count(rest), expected, delta=1e-9)

    def test_calibration_against_independent_markov_transition_model(self):
        weights = activity.calibrated_weights()
        self.assertAlmostEqual(sum(weights), 1)
        self.assertTrue(all(weight > 0 for weight in weights))
        # 独立传播五档×连续一天/两天的 10 个状态，不使用生产代码的稳态公式。
        state = [0.1] * 10
        for _ in range(1000):
            following = [0.0] * 10
            for level in range(5):
                for run in range(2):
                    allowed = [0 if run == 1 and candidate == level else weight
                               for candidate, weight in enumerate(weights)]
                    total = sum(allowed)
                    for candidate, weight in enumerate(allowed):
                        destination = 2 * candidate + (candidate == level)
                        following[destination] += state[2 * level + run] * weight / total
            state = following
        for level, expected in enumerate(activity.TARGET_PROBABILITIES):
            self.assertAlmostEqual(sum(state[2 * level:2 * level + 2]), expected, delta=1e-10)

    def test_same_date_is_repeatable(self):
        day = "2026-12-16"
        expected = activity.daily_commit_count(day)
        self.assertEqual([activity.daily_commit_count(day) for _ in range(10)], [expected] * 10)

    def test_prefix_stability_and_level_mapping(self):
        levels = activity.planned_levels(100)
        self.assertEqual(activity.planned_levels(101)[:100], levels)
        for offset, level in enumerate(levels):
            day = (activity.SCHEDULE_START + timedelta(days=offset)).isoformat()
            self.assertEqual(activity.daily_commit_count(day), activity.COMMIT_COUNTS[level])
        self.assertEqual(activity.COMMIT_COUNTS, (0, 1, 2, 3, 5))
        with self.assertRaises(ValueError):
            activity.daily_commit_count((activity.SCHEDULE_START - timedelta(days=1)).isoformat())


class CollectionTests(unittest.TestCase):
    def test_pagination_totals_and_latest_stable(self):
        repo = {"full_name": "owner/repo", "private": False, "stargazers_count": 3,
                "forks_count": 2, "open_issues_count": 1}
        first = [release()] * 100
        last = [release("v2-beta", 5, prerelease=True, published="2026-11-02T00:00:00Z"),
                release("draft", 999, draft=True)]
        with patch.object(activity, "api", side_effect=[repo, first, last]) as api:
            result = activity.collect_project("owner/repo")
        self.assertEqual(result["release_asset_downloads"], 1005)
        self.assertEqual(result["published_release_count"], 101)
        self.assertEqual(result["latest_release"]["tag"], "v1")
        self.assertTrue(api.call_args.args[0].endswith("page=2"))

    def test_no_releases_and_private_rejection(self):
        repo = {"full_name": "owner/repo", "private": False, "stargazers_count": 0,
                "forks_count": 0, "open_issues_count": 0}
        with patch.object(activity, "api", side_effect=[repo, []]):
            result = activity.collect_project("owner/repo")
        self.assertIsNone(result["latest_release"])
        self.assertEqual(result["release_asset_downloads"], 0)
        with patch.object(activity, "api", return_value={**repo, "private": True}) as api:
            with self.assertRaises(ValueError):
                activity.collect_project("owner/repo")
            self.assertEqual(api.call_count, 1)

    def test_pagination_is_bounded(self):
        repo = {"full_name": "owner/repo", "private": False}
        with patch.object(activity, "api", side_effect=[repo] + [[release()] * 100] * 20) as api:
            with self.assertRaisesRegex(ValueError, "pagination limit"):
                activity.collect_project("owner/repo")
            self.assertEqual(api.call_count, 21)

class RecordingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.temp.name)
        self.env = patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull,
                                         "GIT_CONFIG_NOSYSTEM": "1", "TZ": "Asia/Shanghai"})
        self.env.start()
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        Path("README.md").write_text(README, encoding="utf-8")
        self.git("add", "README.md")
        self.git("commit", "-m", "test: initial")
        self.head = self.git("rev-parse", "HEAD")
        self.clock = patch.object(activity, "datetime")
        self.now = self.clock.start()
        self.now.now.return_value = datetime(2026, 11, 18, 1, 0, tzinfo=activity.ZONE)
        self.batch_count = patch.object(activity, "daily_commit_count", return_value=1)
        self.count = self.batch_count.start()
        self.projects = [{"repository": name, "stars": 1, "forks": 0, "open_issues_and_prs": 0,
                          "published_release_count": 0, "release_asset_downloads": 0,
                          "latest_release": None} for name in activity.PROJECTS]

    def tearDown(self):
        self.batch_count.stop()
        self.clock.stop()
        self.env.stop()
        os.chdir(self.cwd)
        self.temp.cleanup()

    def git(self, *args):
        return subprocess.check_output(["git", *args], text=True, stderr=subprocess.STDOUT).strip()

    def test_one_commit_and_same_day_noop(self):
        with patch.object(activity, "collect_project", side_effect=self.projects):
            activity.main()
        snapshot = json.loads(Path("snapshots/2026-11-18.json").read_text())
        self.assertEqual(len(snapshot["projects"]), 5)
        self.assertEqual(self.git("rev-list", "--count", f"{self.head}..HEAD"), "1")
        self.assertEqual(set(self.git("diff", "--name-only", self.head, "HEAD").splitlines()),
                         {"snapshots/2026-11-18.json"})
        self.assertEqual(Path("README.md").read_text(encoding="utf-8"), README)
        self.assertTrue(self.git("log", "-1", "--format=%aI").endswith("+08:00"))
        head = self.git("rev-parse", "HEAD")
        with patch.object(activity, "collect_project") as collect:
            activity.main()
            collect.assert_not_called()
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_following_day_keeps_readme_and_archives_again(self):
        for day in (18, 19):
            self.now.now.return_value = datetime(2026, 11, day, 1, 0, tzinfo=activity.ZONE)
            with patch.object(activity, "collect_project", side_effect=self.projects):
                activity.main()
            self.assertEqual(Path("README.md").read_text(encoding="utf-8"), README)
            self.assertEqual(self.git("diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"),
                             f"snapshots/2026-11-{day}.json")
        self.assertEqual(self.git("rev-list", "--count", f"{self.head}..HEAD"), "2")
        self.assertEqual(len(list(Path("snapshots").glob("*.json"))), 2)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_api_failure_writes_nothing(self):
        with patch.object(activity, "collect_project", side_effect=[{}, OSError("API unavailable")]):
            with self.assertRaises(OSError):
                activity.main()
        self.assertFalse(Path("snapshots").exists())
        self.assertEqual(Path("README.md").read_text(encoding="utf-8"), README)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.head)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_zero_day_retries_do_not_collect_or_commit(self):
        self.count.return_value = 0
        with patch.object(activity, "collect_project") as collect:
            activity.main()
            activity.main()
            collect.assert_not_called()
        self.assertFalse(Path("snapshots").exists())
        self.assertEqual(self.git("rev-parse", "HEAD"), self.head)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_all_batch_counts_add_projects_without_empty_commits(self):
        for count in activity.COMMIT_COUNTS[1:]:
            with self.subTest(count=count):
                day = 19 + count
                self.now.now.return_value = datetime(2026, 11, day, 1, 0, tzinfo=activity.ZONE)
                self.count.return_value = count
                before = self.git("rev-parse", "HEAD")
                with patch.object(activity, "collect_project", side_effect=self.projects) as collect:
                    activity.main()
                    self.assertEqual(collect.call_count, 5)
                target = f"snapshots/2026-11-{day}.json"
                commits = self.git("rev-list", "--reverse", f"{before}..HEAD").splitlines()
                self.assertEqual(len(commits), count)
                previous = []
                for sha in commits:
                    self.assertEqual(self.git("diff-tree", "--no-commit-id", "--name-only", "-r", sha), target)
                    projects = json.loads(self.git("show", f"{sha}:{target}"))["projects"]
                    self.assertGreater(len(projects), len(previous))
                    self.assertEqual(projects[:len(previous)], previous)
                    previous = projects
                self.assertEqual(previous, self.projects)
                head = self.git("rev-parse", "HEAD")
                with patch.object(activity, "collect_project") as collect:
                    activity.main()
                    collect.assert_not_called()
                self.assertEqual(self.git("rev-parse", "HEAD"), head)
                self.assertEqual(Path("README.md").read_text(encoding="utf-8"), README)
        self.assertEqual(self.git("status", "--porcelain"), "")


if __name__ == "__main__":
    unittest.main()
