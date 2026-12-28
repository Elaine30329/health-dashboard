#!/usr/bin/env python3
"""小米运动健康（mi-fitness）亲友数据查询工具。

用法:
    ./health login                 扫码授权并保存 token
    ./health relatives             查看已绑定亲友
    ./health fetch --days 7        查询最近 7 天的步数、心率、睡眠
    ./health fetch-both --days 30  同时查询本人和一位亲友，供双人看板使用

数据日期一律按北京时间（Asia/Shanghai）计算。睡眠记录按醒来日期归属，
时间戳从接口的 epoch 秒转换到北京时间后再取日期。
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, Iterator, Sequence

from loguru import logger

from mi_fitness import (
    AuthError,
    DataNotSharedError,
    DataOutOfSharedTimeScopeError,
    FamilyMember,
    MiHealthClient,
    MiSDKError,
    SleepData,
    TokenExpiredError,
    XiaomiAuth,
)

PROJECT_DIR = Path(__file__).resolve().parent
BEIJING = timezone(timedelta(hours=8), name="Asia/Shanghai")
WEEKDAYS = "一二三四五六日"
DEFAULT_TOKEN_PATH = Path.home() / "mi_fitness_token.json"
CHUNK_DAYS = 14
MAX_RANGE_DAYS = 367

# mi-fitness 自带的是亲友共享端点；查询当前登录账号自己需要切到小米
# Health 的 own-uid 数据端点。以下路径来自 mi-fitness 0.2.0 的实际协议。
OWN_AGGREGATED_PATH = "/app/v1/data/get_aggregated_fitness_data_by_time"
OWN_LATEST_PATH = "/app/v1/data/get_latest_fitness_data"
OWN_FITNESS_PATH = "/app/v1/data/get_fitness_data_by_time"


@dataclass
class MetricResult:
    """一个指标在日期范围内的查询结果。"""

    by_date: dict[date, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


@contextmanager
def own_data_endpoints() -> Iterator[None]:
    """临时把 mi-fitness 的数据查询端点切到 own-uid（查询本人）。

    SDK 默认的 data 模块只绑定 /app/v1/relatives/* 端点；查自己的 uid
    会报“非亲友关系”。切换后只影响当前进程，并且用 finally 恢复。
    """
    from mi_fitness.client import data as _data

    names = (
        "RELATIVES_AGGREGATED_DATA_PATH",
        "RELATIVES_LATEST_DATA_PATH",
        "RELATIVES_FITNESS_DATA_PATH",
    )
    previous = {name: getattr(_data, name) for name in names}
    try:
        _data.RELATIVES_AGGREGATED_DATA_PATH = OWN_AGGREGATED_PATH
        _data.RELATIVES_LATEST_DATA_PATH = OWN_LATEST_PATH
        _data.RELATIVES_FITNESS_DATA_PATH = OWN_FITNESS_PATH
        yield
    finally:
        for name, value in previous.items():
            setattr(_data, name, value)


# region 时间与日期
def beijing_today() -> date:
    return datetime.now(BEIJING).date()


def beijing_datetime(timestamp: int) -> datetime | None:
    """epoch 秒 -> 北京时间；0 或非法值返回 None。"""
    if not timestamp or timestamp <= 0:
        return None
    return datetime.fromtimestamp(timestamp, tz=BEIJING)


def beijing_date(timestamp: int) -> date | None:
    dt = beijing_datetime(timestamp)
    return dt.date() if dt else None


def sleep_day(sleep: SleepData) -> date | None:
    """睡眠归属日期。

    Xiaomi 每日睡眠报告以醒来日期作为记录的 date/time。接口返回的是 epoch
    秒，必须换算到北京时间后再取日期；直接使用 UTC 日期会早一天。
    """
    return beijing_date(sleep.time)


def format_minutes(minutes: int | None) -> str:
    if minutes is None:
        return "-"
    hours, rest = divmod(int(minutes), 60)
    return f"{hours}h{rest:02d}m" if hours else f"{rest}m"


def format_clock(timestamp: int, fmt: str = "%m-%d %H:%M") -> str:
    dt = beijing_datetime(timestamp)
    return dt.strftime(fmt) if dt else "-"


def local_iso(timestamp: int) -> str | None:
    dt = beijing_datetime(timestamp)
    return dt.isoformat(timespec="seconds") if dt else None


def parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"日期格式应为 YYYY-MM-DD：{value}") from exc


def resolve_date_range(
    date_arg: str | None,
    start_arg: str | None,
    end_arg: str | None,
    days_arg: int | None,
    *,
    today: date | None = None,
    default_days: int = 7,
) -> tuple[date, date]:
    """解析 --date / --start --end / --days，返回闭区间。"""
    if date_arg:
        if start_arg or end_arg or days_arg is not None:
            raise ValueError("--date 不能与 --start、--end、--days 同时使用")
        d = parse_date(date_arg)
        return d, d

    if start_arg or end_arg:
        if not start_arg or not end_arg:
            raise ValueError("--start 和 --end 必须一起使用")
        if days_arg is not None:
            raise ValueError("--start/--end 不能与 --days 同时使用")
        start, end = parse_date(start_arg), parse_date(end_arg)
    else:
        n = days_arg if days_arg is not None else default_days
        if n < 1:
            raise ValueError("--days 必须大于 0")
        end = today or beijing_today()
        start = end - timedelta(days=n - 1)

    if end < start:
        raise ValueError("--end 不能早于 --start")
    if (end - start).days + 1 > MAX_RANGE_DAYS:
        raise ValueError(f"单次查询最多 {MAX_RANGE_DAYS} 天，可分段查询")
    return start, end


def iter_dates(start: date, end: date) -> Iterable[date]:
    current = start
    while current <= end:
        yield current
        current += timedelta(days=1)


def iter_chunks(start: date, end: date, size: int) -> Iterable[tuple[date, date]]:
    current = start
    while current <= end:
        chunk_end = min(current + timedelta(days=size - 1), end)
        yield current, chunk_end
        current = chunk_end + timedelta(days=1)


# endregion


# region 认证与亲友
def resolve_token_path(value: str | None) -> Path:
    if value:
        return Path(value).expanduser()
    env_value = os.environ.get("MI_FITNESS_TOKEN")
    if env_value:
        return Path(env_value).expanduser()
    return DEFAULT_TOKEN_PATH


def _print_relative_list(members: Sequence[FamilyMember]) -> None:
    for member in members:
        latest = beijing_datetime(member.latest_data_time)
        latest_text = latest.strftime("%m-%d %H:%M") if latest else "-"
        note = member.relative_note or "(未设置备注)"
        print(f"  - [{member.relative_uid}] {note}（最近同步 {latest_text}）")


def select_relative(members: Sequence[FamilyMember], keyword: str | None) -> FamilyMember:
    if not members:
        raise ValueError(
            "账号下没有已绑定的亲友。MiSDK 只能读取亲友共享的数据；"
            "请先在小米运动健康 App 中添加亲友并由对方同意共享。"
        )

    if keyword:
        term = keyword.strip()
        candidates: list[FamilyMember] = []
        if term.isdigit():
            candidates = [m for m in members if m.relative_uid == int(term)]
        if not candidates:
            lowered = term.lower()
            candidates = [
                m for m in members if lowered in (m.relative_note or "").lower()
            ]
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            raise ValueError(
                f"--relative {keyword!r} 匹配到多位亲友，请改用完整 UID：\n"
                + "\n".join(
                    f"  [{m.relative_uid}] {m.relative_note or '(未设置备注)'}"
                    for m in candidates
                )
            )
        raise ValueError(f"找不到亲友：{keyword}")

    if len(members) == 1:
        return members[0]

    raise ValueError(
        "有多个已绑定亲友，请用 --relative 指定备注或 UID：\n"
        + "\n".join(
            f"  [{m.relative_uid}] {m.relative_note or '(未设置备注)'}"
            for m in members
        )
    )


async def cmd_login(args: argparse.Namespace) -> int:
    token_path = resolve_token_path(args.token)
    qr_path = Path(args.qr_out).expanduser() if args.qr_out else PROJECT_DIR / "login_qr.png"

    async def show_qr(qr_image_url: str, login_url: str) -> None:
        print(
            "请用已登录该小米账号的「小米账号」App 扫描下方二维码确认登录。",
            flush=True,
        )
        if login_url:
            try:
                import qrcode
                from qrcode.constants import ERROR_CORRECT_M

                qr = qrcode.QRCode(error_correction=ERROR_CORRECT_M, box_size=12, border=4)
                qr.add_data(login_url)
                qr.make(fit=True)
                image = qr.make_image(fill_color="black", back_color="white")
                qr_path.parent.mkdir(parents=True, exist_ok=True)
                image.save(qr_path)
                os.chmod(qr_path, 0o600)
                print(f"二维码图片：{qr_path}", flush=True)
            except Exception as exc:  # 二维码图片生成失败时仍给出链接
                print(f"二维码图片生成失败（{exc}），请改用下方链接。", flush=True)
        print("也可以把下方链接复制到已登录小米账号的浏览器打开：", flush=True)
        print(login_url or qr_image_url or "(接口未返回登录链接)", flush=True)
        print(f"等待扫码中（最长 {float(args.timeout):.0f} 秒）……", flush=True)

    async with XiaomiAuth() as auth:
        await auth.login_qr(qr_callback=show_qr, max_wait=float(args.timeout))
        token_path.parent.mkdir(parents=True, exist_ok=True)
        old_umask = os.umask(0o077)
        try:
            auth.save_token(token_path)
        finally:
            os.umask(old_umask)
        try:
            os.chmod(token_path, 0o600)
        except OSError:
            pass
    print(f"登录成功，token 已保存到：{token_path}（权限 600）", flush=True)
    print("下一步可以运行：./health relatives", flush=True)
    return 0


async def cmd_relatives(args: argparse.Namespace) -> int:
    token_path = resolve_token_path(args.token)
    if not token_path.exists():
        print(f"没有找到 token：{token_path}", file=sys.stderr)
        print("请先运行：./health login", file=sys.stderr)
        return 2

    async with MiHealthClient.from_token(token_path) as client:
        members = await client.get_relatives()

    if not members:
        print("账号下没有已绑定的亲友。")
        print(
            "MiSDK 只提供亲友数据通道，不能在当前账号直接查询自己；"
            "请添加一个已授权共享的亲友。"
        )
        return 1

    print(f"已绑定 {len(members)} 位亲友：")
    _print_relative_list(members)
    return 0


# endregion


# region 取数
async def _fetch_series(
    client: MiHealthClient,
    relative_uid: int,
    label: str,
    fetch_fn: Callable[..., Awaitable[Sequence[Any]]],
    start: date,
    end: date,
) -> MetricResult:
    """分块拉取一个指标，按北京日期归并。"""
    result = MetricResult()

    def merge(items: Sequence[Any]) -> None:
        for item in items:
            day = beijing_date(getattr(item, "time", 0))
            if day is None or day < start or day > end:
                continue
            existing = result.by_date.get(day)
            if existing is not None:
                result.notes.append(f"{day} 有重复的{label}记录，保留后一条")
            result.by_date[day] = item

    for chunk_start, chunk_end in iter_chunks(start, end, CHUNK_DAYS):
        days = (chunk_end - chunk_start).days + 1
        try:
            items = await fetch_fn(relative_uid, chunk_end, days=days)
        except TokenExpiredError:
            raise
        except DataOutOfSharedTimeScopeError as exc:
            # 可能是区间里某一天超出共享范围；退化为逐日查询，能取几天算几天。
            result.notes.append(
                f"{chunk_start}~{chunk_end} 超出亲友共享时间范围，改为逐日尝试：{exc}"
            )
            for day in iter_dates(chunk_start, chunk_end):
                try:
                    items = await fetch_fn(relative_uid, day, days=1)
                except TokenExpiredError:
                    raise
                except DataNotSharedError as day_exc:
                    result.notes.append(f"{day} 的{label}不可用：{day_exc}")
                    continue
                except MiSDKError as day_exc:
                    result.notes.append(f"{day} 的{label}获取失败：{day_exc}")
                    continue
                merge(items)
            continue
        except DataNotSharedError as exc:
            result.notes.append(f"亲友未共享{label}：{exc}")
            return result
        except MiSDKError as exc:
            result.notes.append(f"{label} {chunk_start}~{chunk_end} 获取失败：{exc}")
            continue
        merge(items)

    return result


def _steps_dict(data: Any) -> dict[str, Any]:
    return {
        "count": data.steps,
        "distance_m": data.distance,
        "calories_kcal": data.calories,
        "goal": data.goal,
    }


def _heart_rate_dict(data: Any) -> dict[str, Any]:
    latest = getattr(data, "latest_hr", None)
    latest_day = beijing_date(latest.time) if latest and latest.time else None
    data_day = beijing_date(getattr(data, "time", None))
    now = datetime.now(BEIJING).timestamp()
    valid_latest = (
        latest is not None
        and latest_day is not None
        and latest_day == data_day
        and latest.time <= now + 300
    )
    return {
        "avg_bpm": data.avg_hr or None,
        "resting_bpm": data.avg_rhr or None,
        "max_bpm": data.max_hr or None,
        "min_bpm": data.min_hr or None,
        # latest_hr 经常落在日报窗口的次日凌晨，偶尔还会是未来时间；
        # 这两种都不能作为“当天最近一次”展示。
        "latest_bpm": latest.bpm if latest and latest.bpm and valid_latest else None,
        "latest_at": local_iso(latest.time) if valid_latest else None,
    }


def _main_sleep_segment(data: SleepData) -> Any | None:
    segments = [
        seg
        for seg in data.segment_details
        if seg.bedtime > 0 and seg.wake_up_time > seg.bedtime
    ]
    if not segments:
        return None
    return max(segments, key=lambda seg: seg.wake_up_time - seg.bedtime)


def _sleep_dict(data: SleepData) -> dict[str, Any]:
    main = _main_sleep_segment(data)
    # 一次睡眠可能被中途醒来拆成多段；API 会把它们放在同一个
    # SleepData.segment_details 里。不能只保留最长的一段，否则午睡/
    # 回笼觉会在看板的“时段”里消失。按入睡时间整理全部段。
    segments = sorted(
        data.segment_details,
        key=lambda seg: (seg.bedtime or 0, seg.wake_up_time or 0),
    )
    deep = data.sleep_deep_duration or 0
    light = data.sleep_light_duration or 0
    rem = data.sleep_rem_duration or 0
    return {
        "attributed_to_wake_date": True,
        "total_minutes": data.total_duration,
        "score": data.sleep_score,
        "deep_minutes": deep,
        "light_minutes": light,
        "rem_minutes": rem,
        "awake_minutes": data.sleep_awake_duration,
        "unclassified_minutes": max(
            0, (data.total_duration or 0) - deep - light - rem
        ),
        "main_sleep": (
            {
                "bedtime": local_iso(main.bedtime),
                "wake_up_time": local_iso(main.wake_up_time),
                "duration_minutes": main.duration
                or round((main.wake_up_time - main.bedtime) / 60),
            }
            if main
            else None
        ),
        "sessions": [
            {
                "bedtime": local_iso(seg.bedtime),
                "wake_up_time": local_iso(seg.wake_up_time),
                "duration_minutes": seg.duration
                or (
                    round((seg.wake_up_time - seg.bedtime) / 60)
                    if seg.wake_up_time > seg.bedtime
                    else 0
                ),
                "deep_minutes": seg.sleep_deep_duration,
                "light_minutes": seg.sleep_light_duration,
                "awake_minutes": seg.sleep_awake_duration,
            }
            for seg in segments
        ],
    }


def build_entries(
    start: date,
    end: date,
    steps: MetricResult,
    heart_rate: MetricResult,
    sleep: MetricResult,
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for day in iter_dates(start, end):
        step_item = steps.by_date.get(day)
        hr_item = heart_rate.by_date.get(day)
        sleep_item = sleep.by_date.get(day)
        entries.append(
            {
                "date": day.isoformat(),
                "weekday": f"周{WEEKDAYS[day.weekday()]}",
                "steps": _steps_dict(step_item) if step_item else None,
                "heart_rate": _heart_rate_dict(hr_item) if hr_item else None,
                "sleep": _sleep_dict(sleep_item) if sleep_item else None,
            }
        )
    return entries


def build_summary(entries: Sequence[dict[str, Any]]) -> dict[str, Any]:
    step_values = [e["steps"]["count"] for e in entries if e["steps"]]
    hr_avg = [
        e["heart_rate"]["avg_bpm"]
        for e in entries
        if e["heart_rate"] and e["heart_rate"]["avg_bpm"] is not None
    ]
    hr_resting = [
        e["heart_rate"]["resting_bpm"]
        for e in entries
        if e["heart_rate"] and e["heart_rate"]["resting_bpm"] is not None
    ]
    sleep_values = [
        e["sleep"]["total_minutes"] for e in entries if e["sleep"] is not None
    ]
    sleep_scores = [
        e["sleep"]["score"] for e in entries if e["sleep"] and e["sleep"]["score"]
    ]

    def avg(values: Sequence[float]) -> float | None:
        return round(sum(values) / len(values), 1) if values else None

    return {
        "days": len(entries),
        "days_with_steps": len(step_values),
        "steps_total": sum(step_values) if step_values else None,
        "steps_avg": avg(step_values),
        "heart_rate_days": len(hr_avg),
        "heart_rate_avg": avg(hr_avg),
        "resting_heart_rate_avg": avg(hr_resting),
        "sleep_days": len(sleep_values),
        "sleep_total_minutes": sum(sleep_values) if sleep_values else None,
        "sleep_avg_minutes": avg(sleep_values),
        "sleep_score_avg": avg(sleep_scores),
    }


def render_entries(entries: Sequence[dict[str, Any]], summary: dict[str, Any]) -> str:
    lines: list[str] = []
    for entry in entries:
        heading = f"{entry['date']} {entry['weekday']}"
        lines.append(heading)

        steps = entry["steps"]
        if steps:
            distance = steps["distance_m"]
            distance_text = f"{distance / 1000:.1f} km" if distance >= 1000 else f"{distance} m"
            lines.append(
                f"  步数 {steps['count']}（{distance_text}，{steps['calories_kcal']} kcal）"
            )
        else:
            lines.append("  步数 -")

        hr = entry["heart_rate"]
        if hr:
            def value(name: str) -> str:
                return str(hr[name]) if hr[name] is not None else "-"

            lines.append(
                "  心率 均{avg} / 静息{resting} / 最高{high} / 最低{low} bpm".format(
                    avg=value("avg_bpm"),
                    resting=value("resting_bpm"),
                    high=value("max_bpm"),
                    low=value("min_bpm"),
                )
            )
        else:
            lines.append("  心率 -")

        sleep = entry["sleep"]
        if sleep:
            lines.append(
                "  睡眠 {total}，评分 {score}（深{deep} 浅{light} REM{rem} 醒{awake}）".format(
                    total=format_minutes(sleep["total_minutes"]),
                    score=sleep["score"],
                    deep=format_minutes(sleep["deep_minutes"]),
                    light=format_minutes(sleep["light_minutes"]),
                    rem=format_minutes(sleep["rem_minutes"]),
                    awake=format_minutes(sleep["awake_minutes"]),
                )
            )
            main = sleep["main_sleep"]
            if main:
                lines.append(
                    "  时段 {start} → {end}（北京时间，按醒来日归属）".format(
                        start=format_clock_from_iso(main["bedtime"]),
                        end=format_clock_from_iso(main["wake_up_time"]),
                    )
                )
        else:
            lines.append("  睡眠 -")
        lines.append("")

    parts = [f"共 {summary['days']} 天"]
    if summary["steps_avg"] is not None:
        parts.append(
            "步数日均 {:,}（{} 天有数据）".format(
                round(summary["steps_avg"]), summary["days_with_steps"]
            )
        )
    if summary["sleep_avg_minutes"] is not None:
        sleep_text = f"{format_minutes(round(summary['sleep_avg_minutes']))}（{summary['sleep_days']} 天）"
        score_text = (
            f"，评分均值 {summary['sleep_score_avg']:.0f}"
            if summary["sleep_score_avg"] is not None
            else ""
        )
        parts.append("睡眠日均 " + sleep_text + score_text)
    if summary["heart_rate_avg"] is not None:
        hr_text = f"均值 {summary['heart_rate_avg']:.0f}"
        if summary["resting_heart_rate_avg"] is not None:
            hr_text += f"，静息 {summary['resting_heart_rate_avg']:.0f}"
        parts.append("心率 " + hr_text + f"（{summary['heart_rate_days']} 天）")
    lines.append("汇总：" + "；".join(parts))
    return "\n".join(lines)


def format_clock_from_iso(value: str | None) -> str:
    if not value:
        return "-"
    return datetime.fromisoformat(value).strftime("%m-%d %H:%M")


def csv_rows(entries: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for entry in entries:
        steps = entry["steps"] or {}
        hr = entry["heart_rate"] or {}
        sleep = entry["sleep"] or {}
        main = sleep.get("main_sleep") or {}
        rows.append(
            {
                "日期": entry["date"],
                "步数": steps.get("count"),
                "距离(米)": steps.get("distance_m"),
                "活动卡路里": steps.get("calories_kcal"),
                "心率均值": hr.get("avg_bpm"),
                "静息心率": hr.get("resting_bpm"),
                "最高心率": hr.get("max_bpm"),
                "最小心率": hr.get("min_bpm"),
                "睡眠总分钟": sleep.get("total_minutes"),
                "睡眠评分": sleep.get("score"),
                "深睡分钟": sleep.get("deep_minutes"),
                "浅睡分钟": sleep.get("light_minutes"),
                "REM分钟": sleep.get("rem_minutes"),
                "清醒分钟": sleep.get("awake_minutes"),
                "入睡时间(北京)": main.get("bedtime"),
                "醒来时间(北京)": main.get("wake_up_time"),
            }
        )
    return rows


async def fetch_bundle(
    client: MiHealthClient,
    uid: int,
    start: date,
    end: date,
) -> tuple[list[dict[str, Any]], dict[str, Any], list[str]]:
    """并发抓取一个账号的步数/心率/睡眠并生成看板日数据。"""
    steps, heart_rate, sleep = await asyncio.gather(
        _fetch_series(client, uid, "步数", client.get_steps, start, end),
        _fetch_series(client, uid, "心率", client.get_heart_rate, start, end),
        _fetch_series(client, uid, "睡眠", client.get_sleep, start, end),
    )
    entries = build_entries(start, end, steps, heart_rate, sleep)
    summary = build_summary(entries)
    notes = [*steps.notes, *heart_rate.notes, *sleep.notes]
    return entries, summary, notes


def summary_text(summary: dict[str, Any]) -> str:
    parts = [f"共 {summary['days']} 天"]
    if summary["steps_avg"] is not None:
        parts.append(
            "步数日均 {:,}（{}/{} 天）".format(
                round(summary["steps_avg"]),
                summary["days_with_steps"],
                summary["days"],
            )
        )
    if summary["sleep_avg_minutes"] is not None:
        sleep_text = "睡眠日均 {}（{} 天）".format(
            format_minutes(round(summary["sleep_avg_minutes"])),
            summary["sleep_days"],
        )
        if summary["sleep_score_avg"] is not None:
            sleep_text += f"，评分均值 {summary['sleep_score_avg']:.1f}"
        parts.append(sleep_text)
    if summary["heart_rate_avg"] is not None:
        heart_text = "心率日均 {:.1f}".format(summary["heart_rate_avg"])
        if summary["resting_heart_rate_avg"] is not None:
            heart_text += "，静息 {:.1f}".format(summary["resting_heart_rate_avg"])
        parts.append(heart_text + f"（{summary['heart_rate_days']} 天）")
    return "；".join(parts)


async def cmd_fetch(args: argparse.Namespace) -> int:
    start, end = resolve_date_range(args.date, args.start, args.end, args.days)
    token_path = resolve_token_path(args.token)
    if not token_path.exists():
        print(f"没有找到 token：{token_path}", file=sys.stderr)
        print("请先运行：./health login", file=sys.stderr)
        return 2

    async with MiHealthClient.from_token(token_path) as client:
        members = await client.get_relatives()
        member = select_relative(members, args.relative)
        print(
            f"查询亲友：{member.relative_note or '(未设置备注)'}（UID {member.relative_uid}），"
            f"日期：{start} ~ {end}（北京时间）"
        )
        entries, summary, notes = await fetch_bundle(
            client, member.relative_uid, start, end
        )

    document = {
        "timezone": "Asia/Shanghai",
        "relative": {"uid": member.relative_uid, "note": member.relative_note},
        "range": {"start": start.isoformat(), "end": end.isoformat()},
        "generated_at": datetime.now(BEIJING).isoformat(timespec="seconds"),
        "summary": summary,
        "days": entries,
        "notes": notes,
    }

    if not args.quiet:
        print()
        print(render_entries(entries, summary))
        if notes:
            print()
            print("提示：")
            for note in notes:
                print(f"  - {note}")

    if args.json_out:
        path = Path(args.json_out).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        os.chmod(path, 0o600)
        print(f"JSON 已写入：{path}")

    if args.csv_out:
        path = Path(args.csv_out).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(csv_rows(entries)[0]))
            writer.writeheader()
            writer.writerows(csv_rows(entries))
        os.chmod(path, 0o600)
        print(f"CSV 已写入：{path}")

    if all(entry["steps"] is None and entry["heart_rate"] is None and entry["sleep"] is None for entry in entries):
        print(
            "没有取到任何数据。请确认：亲友已同意共享步数/心率/睡眠，且查询日期在共享时间范围内。",
            file=sys.stderr,
        )
        return 1
    return 0


async def cmd_fetch_both(args: argparse.Namespace) -> int:
    start, end = resolve_date_range(
        args.date, args.start, args.end, args.days, default_days=30
    )
    token_path = resolve_token_path(args.token)
    if not token_path.exists():
        print(f"没有找到 token：{token_path}", file=sys.stderr)
        print("请先运行：./health login", file=sys.stderr)
        return 2

    self_name = (getattr(args, "self_name", None) or "我").strip() or "我"

    async with MiHealthClient.from_token(token_path) as client:
        self_uid = int(client.auth.token.user_id)
        members = await client.get_relatives()
        relative = select_relative(members, args.relative)
        relative_name = (
            getattr(args, "relative_name", None)
            or relative.relative_note
            or "亲友"
        ).strip() or "亲友"
        print(
            f"查询两人：{self_name}（本人）和 {relative_name}（亲友），"
            f"日期：{start} ~ {end}（北京时间）"
        )

        # 先走亲友共享端点；两段抓取串行执行，避免全局端点补丁串到亲友请求。
        relative_entries, relative_summary, relative_notes = await fetch_bundle(
            client, relative.relative_uid, start, end
        )
        with own_data_endpoints():
            self_entries, self_summary, self_notes = await fetch_bundle(
                client, self_uid, start, end
            )

    people = [
        {
            "id": "self",
            "name": self_name,
            "uid": self_uid,
            "kind": "self",
            "theme": "ice",
            "days": self_entries,
            "summary": self_summary,
            "notes": self_notes,
        },
        {
            "id": f"relative-{relative.relative_uid}",
            "name": relative_name,
            "uid": relative.relative_uid,
            "kind": "relative",
            "theme": "sun",
            "days": relative_entries,
            "summary": relative_summary,
            "notes": relative_notes,
        },
    ]
    document = {
        "version": 2,
        "timezone": "Asia/Shanghai",
        "generated_at": datetime.now(BEIJING).isoformat(timespec="seconds"),
        "range": {"start": start.isoformat(), "end": end.isoformat()},
        "people": people,
    }

    if not args.quiet:
        print()
        for person in people:
            print(f"{person['name']}：{summary_text(person['summary'])}")
            for note in person["notes"]:
                print(f"  - {note}")

    path = Path(args.json_out).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    os.chmod(path, 0o600)
    print(f"JSON 已写入：{path}")

    if args.csv_out:
        rows: list[dict[str, Any]] = []
        for person in people:
            for row in csv_rows(person["days"]):
                rows.append({"人物": person["name"], **row})
        csv_path = Path(args.csv_out).expanduser()
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0]) if rows else ["人物"])
            writer.writeheader()
            writer.writerows(rows)
        os.chmod(csv_path, 0o600)
        print(f"CSV 已写入：{csv_path}")

    if all(
        entry["steps"] is None
        and entry["heart_rate"] is None
        and entry["sleep"] is None
        for person in people
        for entry in person["days"]
    ):
        print(
            "两个人都没有取到任何数据，请检查授权共享或查询日期范围。",
            file=sys.stderr,
        )
        return 1
    return 0


# endregion


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="health",
        description="小米运动健康数据查询（本人/亲友；步数/心率/睡眠；日期按北京时间）",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    def add_token_option(sub: argparse.ArgumentParser) -> None:
        sub.add_argument(
            "--token",
            help="token 文件路径（默认 ~/mi_fitness_token.json，也可用 MI_FITNESS_TOKEN）",
        )

    login = subparsers.add_parser("login", help="扫码授权并保存 token")
    login.add_argument("--qr-out", help="二维码 PNG 输出路径（默认项目目录 login_qr.png）")
    login.add_argument("--timeout", type=float, default=300, help="等待扫码秒数，默认 300")
    add_token_option(login)
    login.set_defaults(func=cmd_login)

    relatives = subparsers.add_parser("relatives", help="列出已绑定亲友")
    add_token_option(relatives)
    relatives.set_defaults(func=cmd_relatives)

    fetch = subparsers.add_parser("fetch", help="按天或连续多天查询数据")
    add_token_option(fetch)
    fetch.add_argument("--relative", help="亲友备注或 UID；只有一位亲友时可省略")
    fetch.add_argument("--date", help="单日 YYYY-MM-DD")
    fetch.add_argument("--start", help="起始日期 YYYY-MM-DD（含）")
    fetch.add_argument("--end", help="结束日期 YYYY-MM-DD（含）")
    fetch.add_argument("--days", type=int, help="最近 N 天（含今天），默认 7")
    fetch.add_argument("--json", dest="json_out", help="导出 JSON 路径")
    fetch.add_argument("--csv", dest="csv_out", help="导出 CSV 路径")
    fetch.add_argument("--quiet", action="store_true", help="不打印逐日明细")
    fetch.set_defaults(func=cmd_fetch)

    fetch_both = subparsers.add_parser(
        "fetch-both", help="同时查询本人和一位亲友，供双人看板使用"
    )
    add_token_option(fetch_both)
    fetch_both.add_argument("--relative", help="亲友备注或 UID；只有一位亲友时可省略")
    fetch_both.add_argument("--self-name", help='本人显示名称，默认“我”')
    fetch_both.add_argument("--relative-name", help="亲友显示名称；不填则用亲友备注")
    fetch_both.add_argument("--date", help="单日 YYYY-MM-DD")
    fetch_both.add_argument("--start", help="起始日期 YYYY-MM-DD（含）")
    fetch_both.add_argument("--end", help="结束日期 YYYY-MM-DD（含）")
    fetch_both.add_argument("--days", type=int, help="最近 N 天（含今天），默认 30")
    fetch_both.add_argument(
        "--json",
        dest="json_out",
        default=str(PROJECT_DIR / "exports" / "health_both.json"),
        help="导出 JSON 路径（默认 exports/health_both.json）",
    )
    fetch_both.add_argument("--csv", dest="csv_out", help="导出双人 CSV 路径")
    fetch_both.add_argument("--quiet", action="store_true", help="不打印摘要")
    fetch_both.set_defaults(func=cmd_fetch_both)

    return parser


def configure_logging() -> None:
    logger.remove()
    logger.add(
        sys.stderr,
        level=os.environ.get("MI_FITNESS_LOG_LEVEL", "WARNING").upper(),
        format="{time:HH:mm:ss} {level} {message}",
    )


def main(argv: Sequence[str] | None = None) -> int:
    configure_logging()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return asyncio.run(args.func(args))
    except ValueError as exc:
        print(f"参数错误：{exc}", file=sys.stderr)
        return 2
    except TokenExpiredError:
        print("token 已过期且自动续期失败，请重新运行：./health login", file=sys.stderr)
        return 2
    except AuthError as exc:
        print(f"小米账号授权失败：{exc}", file=sys.stderr)
        return 2
    except MiSDKError as exc:
        print(f"查询失败：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("已取消。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
