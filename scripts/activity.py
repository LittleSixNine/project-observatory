"""采集指定公开项目，每个北京时间日期保存一次真实观测。"""

from datetime import date, datetime, timedelta
from functools import cache
import json
import os
from pathlib import Path
import random
import subprocess
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

PROJECTS = (
    "LittleSixNine/FrameMatter",
    "LittleSixNine/PhotoTrail",
    "LittleSixNine/FilmLog",
    "LittleSixNine/Pawzz-video-downloader",
    "LittleSixNine/photocut",
)
ZONE = ZoneInfo("Asia/Shanghai")
SCHEDULE_START = date(2026, 12, 6)
TARGET_PROBABILITIES = (0.30, 0.30, 0.20, 0.10, 0.10)
COMMIT_COUNTS = (0, 1, 2, 3, 5)
WORKDAY_PROBABILITIES = (0.45, 0.35, 0.15, 0.04, 0.01)
RESTDAY_PROBABILITIES = (0.10, 0.15, 0.25, 0.25, 0.25)


def calibrated_weights():
    weights = list(TARGET_PROBABILITIES)
    for _ in range(100):
        # 禁止三连时，两种连续长度状态的稳态占比正比于 w * (1 - w²)。
        masses = [weight * (1 - weight * weight) for weight in weights]
        total = sum(masses)
        actual = [mass / total for mass in masses]
        if max(abs(value - target) for value, target in zip(actual, TARGET_PROBABILITIES)) < 1e-12:
            return weights
        weights = [weight * target / value for weight, target, value in
                   zip(weights, TARGET_PROBABILITIES, actual)]
        total = sum(weights)
        weights = [weight / total for weight in weights]
    raise RuntimeError("Daily level weight calibration did not converge")


@cache
def official_calendar_2027():
    path = Path(__file__).resolve().parents[1] / "calendars/2027.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    if data["year"] != 2027:
        raise ValueError("Expected the official 2027 calendar")
    holidays = set()
    for first, last in data["holidays"]:
        first, last = date.fromisoformat(first), date.fromisoformat(last)
        if first.year != 2027 or last.year != 2027 or last < first:
            raise ValueError("Invalid holiday interval")
        holidays.update(first + timedelta(days=offset) for offset in range((last - first).days + 1))
    makeup = set(map(date.fromisoformat, data["makeup_workdays"]))
    if any(day.year != 2027 for day in makeup) or holidays & makeup:
        raise ValueError("Invalid or overlapping makeup workday")
    return holidays, makeup


def is_rest_day(day):
    if day.year == 2027:
        holidays, makeup = official_calendar_2027()
        if day in makeup:
            return False
        if day in holidays:
            return True
    return day.weekday() >= 5


def next_state(state, weights):
    # 每档保留连续一天、连续两天两个状态；两天状态转移时排除同档。
    shared = sum(state[2 * i] + state[2 * i + 1] / (1 - weight)
                 for i, weight in enumerate(weights))
    following = []
    for i, weight in enumerate(weights):
        following.extend((weight * (shared - state[2 * i] - state[2 * i + 1] / (1 - weight)),
                          weight * state[2 * i]))
    total = sum(following)
    return [value / total for value in following]


def expected_calendar_probabilities(weights, day_types):
    state = [0.1] * 10
    for _ in range(100):
        previous = state
        for rest in day_types:
            state = next_state(state, weights[rest])
        if max(abs(a - b) for a, b in zip(state, previous)) < 1e-13:
            break
    else:
        raise RuntimeError("Calendar probability propagation did not converge")
    totals = [[0.0] * 5 for _ in range(2)]
    for rest in day_types:
        state = next_state(state, weights[rest])
        for level in range(5):
            totals[rest][level] += sum(state[2 * level:2 * level + 2])
    return [[value / day_types.count(rest) for value in totals[rest]] for rest in range(2)]


@cache
def calendar_weights(year):
    # 只有 2027 使用已核实的调休日历；其他未来年份按普通周末处理。
    if year != 2027:
        return calibrated_day_type_weights((False, False, False, False, False, True, True))
    days = (date(2028, 1, 1) - date(2027, 1, 1)).days
    day_types = tuple(is_rest_day(date(2027, 1, 1) + timedelta(days=offset)) for offset in range(days))
    return calibrated_day_type_weights(day_types)


@cache
def calibrated_day_type_weights(day_types):
    targets = (WORKDAY_PROBABILITIES, RESTDAY_PROBABILITIES)
    weights = [list(target) for target in targets]
    for _ in range(100):
        actual = expected_calendar_probabilities(weights, day_types)
        if max(abs(value - target) for values, desired in zip(actual, targets)
               for value, target in zip(values, desired)) < 1e-10:
            return weights
        for rest in range(2):
            adjusted = [weight * target / value for weight, target, value in
                        zip(weights[rest], targets[rest], actual[rest])]
            total = sum(adjusted)
            weights[rest] = [value / total for value in adjusted]
    raise RuntimeError("Workday/rest-day weight calibration did not converge")


def planned_levels(days):
    weights = calibrated_weights()
    levels = []
    for offset in range(days):
        day = SCHEDULE_START + timedelta(days=offset)
        allowed = (weights if day.year < 2027 else calendar_weights(day.year)[is_rest_day(day)]).copy()
        if len(levels) >= 2 and levels[-1] == levels[-2]:
            allowed[levels[-1]] = 0
        # 固定起点和每日种子，0 次日期也能重建；不依赖本机状态或历史提交。
        level = random.Random(f"project-observatory:levels-v1:{day.isoformat()}").choices(
            range(5), weights=allowed, k=1
        )[0]
        levels.append(level)
    return levels


def daily_commit_count(day):
    days = (date.fromisoformat(day) - SCHEDULE_START).days + 1
    if days < 1:
        raise ValueError("Date precedes the calibrated schedule start")
    return COMMIT_COUNTS[planned_levels(days)[-1]]


def api(path):
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "project-observatory"}
    if token := os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    with urlopen(Request("https://api.github.com" + path, headers=headers), timeout=20) as response:
        return json.load(response)


def collect_project(name):
    repo = api(f"/repos/{name}")
    if repo["private"] or repo["full_name"] != name:
        raise ValueError(f"Expected the configured public repository: {name}")
    releases = []
    # 有限分页；超过上限明确失败，不能将截断的下载量记为完整值。
    for page in range(1, 21):
        batch = api(f"/repos/{name}/releases?per_page=100&page={page}")
        if not isinstance(batch, list):
            raise ValueError(f"Invalid releases response: {name}")
        releases.extend(release for release in batch if not release["draft"])
        if len(batch) < 100:
            break
    else:
        raise ValueError(f"Release pagination limit exceeded: {name}")
    stable = [release for release in releases if not release["prerelease"]]
    latest = max(stable, key=lambda release: release["published_at"], default=None)
    result = {
        "repository": name,
        "stars": repo["stargazers_count"],
        "forks": repo["forks_count"],
        "open_issues_and_prs": repo["open_issues_count"],
        "published_release_count": len(releases),
        "release_asset_downloads": sum(
            asset["download_count"] for release in releases for asset in release["assets"]
        ),
        "latest_release": {
            "tag": latest["tag_name"], "published_at": latest["published_at"]
        } if latest else None,
    }
    for key in ("stars", "forks", "open_issues_and_prs", "published_release_count", "release_asset_downloads"):
        if type(result[key]) is not int or result[key] < 0:
            raise ValueError(f"Invalid metric {key}: {name}")
    return result


def main():
    now = datetime.now(ZONE)
    day = now.date().isoformat()
    target = Path("snapshots") / f"{day}.json"
    if target.exists():
        print(f"Already recorded {day}; no API requests or commits needed.")
        return
    count = daily_commit_count(day)
    print(f"Plan for {day}: level {COMMIT_COUNTS.index(count) + 1}/5, {count} commits.")
    if now.year >= 2027:
        print(f"Calendar day type: {'rest day' if is_rest_day(now.date()) else 'workday'}.")
    if now.year >= 2028:
        print("Official holiday calendar unavailable for this year; using ordinary weekdays/weekends.")
    if count == 0:
        print(f"Planned 0 commits for {day}; skip collection and archiving today.")
        return
    # 所有请求成功后才落盘；API 失败不会用 0 代替缺失值。
    snapshot = {
        "schema_version": 1,
        "date": day,
        "observed_at": now.isoformat(timespec="seconds"),
        "projects": [collect_project(name) for name in PROJECTS],
    }
    projects = snapshot["projects"]
    target.parent.mkdir(exist_ok=True)
    for batch in range(1, count + 1):
        if datetime.now(ZONE).date().isoformat() != day:
            raise RuntimeError("Date changed during batch; abort without pushing.")
        snapshot["projects"] = projects[:batch * len(projects) // count]
        target.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        subprocess.run(["git", "add", "--", str(target)], check=True)
        subprocess.run([
            "git", "commit", "-m", f"data: snapshot public projects for {day} ({batch}/{count})"
        ], check=True)
    print(f"Created {count} snapshot commits for {day}: {len(projects)} public projects.")


if __name__ == "__main__":
    main()
