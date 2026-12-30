import json
import os
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import large_files
import relay
import scheduled_sync as ss
from relay import MAX_SIZE, Stop, run

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python 3.10 标准库存在
    ZoneInfo = None


class FakeClock:
    def __init__(self, now=1_700_000_000.0):
        self.value = float(now)

    def now(self):
        return self.value

    def set(self, value):
        self.value = float(value)

    def advance(self, delta):
        self.value += float(delta)


def make_batch(plan, context, clock, *, category=ss.RESULT_NOOP, action=ss.ACTION_NONE,
               reason="无需同步"):
    mode = ss.MODE_SYNC_SNAPSHOT if plan.auto_snapshot else ss.MODE_SYNC
    path = Path(plan.root) if plan.repos[0] == "." else Path(plan.root) / plan.repos[0]
    key = plan.repos[0]
    item = ss.ScheduledRepoResult(
        repo_key=key, path=path, name="根仓库" if key == "." else key, mode=mode,
        branch=plan.branch, remote=plan.remote, target=plan.effective_target(),
        category=category, action=action, reason=reason, suggestion="无需操作",
        detail=f"仓库：{path}\n结果：{category} · {action}\n原因：{reason}",
        started_at=context.now, finished_at=clock.now() if clock else context.now,
    )
    return ss.ScheduledBatchResult(
        plan_id=plan.plan_id, mode=mode, trigger=context.trigger, root=Path(plan.root),
        started_at=context.now, finished_at=clock.now() if clock else context.now,
        items=(item,), slot_id=context.slot_id, generation=context.generation,
        lease_id=context.lease_id,
    )


class ModelAndTimeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "workspace"
        self.root.mkdir()

    def plan(self, **kwargs):
        values = dict(root=self.root, repos=["proj"], branch="main", plan_id="plan-1")
        values.update(kwargs)
        return ss.new_plan(**values)

    def test_defaults_validation_notices_and_auto_snapshot_ack(self):
        plan = self.plan()
        self.assertFalse(plan.enabled)
        self.assertFalse(plan.auto_snapshot)
        self.assertFalse(plan.paused)
        self.assertEqual(plan.schedule_kind, "interval")
        self.assertEqual(plan.interval_minutes, 60)
        self.assertEqual(plan.daily_time, "09:00")
        self.assertEqual(plan.risk_notice(), "")
        self.assertIn("运行期间生效", ss.RUN_WHILE_OPEN_NOTICE)
        self.assertIn("退出应用后停止", ss.RUN_WHILE_OPEN_NOTICE)
        self.assertIn("自动快照", ss.AUTO_SNAPSHOT_RISK_NOTICE)
        self.assertIn("10 MiB", ss.AUTO_SNAPSHOT_RISK_NOTICE)
        self.assertIn("强推", ss.AUTO_SNAPSHOT_RISK_NOTICE)
        self.assertIn("10 MiB", plan.risk_notice() or ss.AUTO_SNAPSHOT_RISK_NOTICE)

        for kwargs, pattern in (
            (dict(root="relative/path"), "绝对路径"),
            (dict(branch="-bad"), "分支名不合法"),
            (dict(branch="a..b"), "分支名不合法"),
            (dict(remote="--upload-pack=x"), "远端名不合法"),
            (dict(repos=["/abs"]), "相对路径"),
            (dict(repos=["../out"]), "非法路径段"),
            (dict(repos=["a", "a"]), "重复"),
            (dict(repos=["A", "a"]), "重复"),
            (dict(repos=[]), "至少需要选择"),
            (dict(interval_minutes=True), "正整数分钟"),
            (dict(interval_minutes=0), "正整数分钟"),
            (dict(daily_time="24:00"), "每日执行时间无效"),
            (dict(schedule_kind="weekly"), "调度方式无效"),
            (dict(paused=True), "未启用"),
            (dict(token="secret"), "凭据类字段"),
            (dict(extra_nested={"deep": {"password": "p"}}), "凭据类字段"),
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ss.ScheduleError) as ctx:
                    self.plan(**kwargs)
                self.assertIn(pattern, str(ctx.exception))
        # tokenizer 不是凭据键
        ok = self.plan(tokenizer="normal")
        self.assertEqual(ok.extra["tokenizer"], "normal")

        store = ss.MemoryPlanStore()
        clock = FakeClock(1000.0)
        engine = ss.ScheduledSyncEngine(store, clock=clock)
        engine.add_plan(plan)
        with self.assertRaisesRegex(ss.ScheduleError, "自动快照模式需要先确认风险"):
            engine.set_auto_snapshot("plan-1", True)
        updated = engine.set_auto_snapshot("plan-1", True, acknowledged=True)
        self.assertTrue(updated.auto_snapshot)
        self.assertIn("自动快照", updated.risk_notice())
        with self.assertRaisesRegex(ss.ScheduleError, "需确认风险"):
            engine.enable("plan-1")
        enabled = engine.enable("plan-1", acknowledge_auto_snapshot=True)
        self.assertTrue(enabled.enabled)
        self.assertGreater(enabled.next_run_at, 1000.0)

    def test_persistence_roundtrip_unknown_sensitive_and_corrupt(self):
        plan = self.plan(custom_field={"nested": 1}, tokenizer="safe")
        data = ss.plan_to_dict(plan)
        self.assertEqual(data["enabled"], False)
        self.assertEqual(data["auto_snapshot"], False)
        self.assertEqual(data["custom_field"], {"nested": 1})
        restored = ss.plan_from_dict(data)
        self.assertEqual(restored.extra, {"custom_field": {"nested": 1}, "tokenizer": "safe"})
        self.assertEqual(restored.plan_id, plan.plan_id)

        document = ss.serialize_plans([plan], {"meta": {"keep": True}})
        self.assertEqual(document["version"], 1)
        loaded = ss.deserialize_plans(json.dumps(document, ensure_ascii=False))
        self.assertEqual(loaded.errors, ())
        self.assertEqual(loaded.plans[0].extra["custom_field"], {"nested": 1})
        self.assertEqual(loaded.document_extra, {"meta": {"keep": True}})

        for raw, pattern in (
            ("{bad json", "损坏"),
            ("[]", "根节点"),
            (json.dumps({"plans": []}), "缺少版本号"),
            (json.dumps({"version": 0, "plans": []}), "不受支持"),
            (json.dumps({"version": "1", "plans": []}), "版本号无效"),
            (json.dumps({"version": 1, "plans": {}}), "plans"),
        ):
            with self.subTest(raw=raw[:20]):
                result = ss.deserialize_plans(raw)
                self.assertTrue(result.errors)
                self.assertIn(pattern, " ".join(result.errors))
        mixed = ss.deserialize_plans({
            "version": 1,
            "plans": [ss.plan_to_dict(plan), {"plan_id": "bad", "root": "rel"}],
        })
        self.assertEqual(len(mixed.plans), 1)
        self.assertIn("第 2 个计划无效", mixed.errors[0])
        for bad in (
            {"plan_id": "p", "root": str(self.root), "repos": ["."], "branch": "main",
             "access_token": "ghp_abcdefghij"},
            {"plan_id": "p", "root": str(self.root), "repos": ["."], "branch": "main",
             "nested": [{"private_key": "x"}]},
        ):
            with self.assertRaisesRegex(ss.ScheduleError, "凭据类字段"):
                ss.plan_from_dict(bad)

    def test_file_store_atomic_blocked_overwrite_and_memory_store(self):
        path = self.base / "nested" / "plans.json"
        store = ss.PlanFileStore(path)
        self.assertEqual(store.load().errors, ())
        self.assertFalse(path.exists())
        plan = self.plan()
        store.save([plan])
        self.assertEqual(store.load().plans, (ss.validate_plan(plan),))
        self.assertEqual([p.name for p in path.parent.iterdir()], ["plans.json"])
        if os.name != "nt":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

        path.write_text("{broken", encoding="utf-8")
        broken = ss.PlanFileStore(path).load()
        self.assertTrue(broken.errors)
        self.assertIn("损坏", broken.errors[0])
        blocked_store = ss.PlanFileStore(path)
        blocked_store.load()
        with self.assertRaisesRegex(ss.ScheduleError, "拒绝保存"):
            blocked_store.save([plan])
        self.assertEqual(path.read_text(encoding="utf-8"), "{broken")
        blocked_store.save([plan], overwrite_load_errors=True)
        self.assertEqual(blocked_store.load().plans, (ss.validate_plan(plan),))

        # 旧版本、单计划损坏同样阻止覆盖
        for payload, phrase in (
            ({"version": 99, "plans": []}, "不受支持"),
            ({"version": 1, "plans": [{"plan_id": "p", "root": "rel", "branch": "main"}]}, "无效"),
        ):
            path.write_text(json.dumps(payload), encoding="utf-8")
            s = ss.PlanFileStore(path)
            result = s.load()
            self.assertTrue(result.errors)
            self.assertIn(phrase, " ".join(result.errors))
            with self.assertRaisesRegex(ss.ScheduleError, "拒绝保存"):
                s.save([plan])

        if os.name != "nt":
            target = self.base / "real-plans.json"
            target.write_text(json.dumps(ss.serialize_plans([plan])), encoding="utf-8")
            link = self.base / "link-plans.json"
            link.symlink_to(target)
            link_store = ss.PlanFileStore(link)
            link_result = link_store.load()
            self.assertTrue(link_result.errors)
            self.assertIn("符号链接", link_result.errors[0])
            with self.assertRaisesRegex(ss.ScheduleError, "符号链接"):
                link_store.save([plan], overwrite_load_errors=True)

        memory = ss.MemoryPlanStore([plan])
        self.assertEqual(memory.load().plans, (ss.validate_plan(plan),))
        memory.save([ss.replace(plan, last_summary="摘要")])
        self.assertEqual(memory.save_count, 1)
        self.assertEqual(memory.load().plans[0].last_summary, "摘要")

    def test_interval_and_daily_next_run_boundaries(self):
        self.assertEqual(ss.next_interval_time(1000, 1000, 3600), 4600.0)
        self.assertEqual(ss.next_interval_time(4600, 1000, 3600), 8200.0)
        self.assertEqual(ss.next_interval_time(10000, 1000, 3600), 11800.0)
        with self.assertRaises(ss.ScheduleError):
            ss.next_interval_time(1000, 1000, 0)

        utc = ss.LocalTime(timezone.utc)
        now = datetime(2026, 12, 31, 23, 30, tzinfo=timezone.utc).timestamp()
        expected = datetime(2027, 1, 1, 0, 5, tzinfo=timezone.utc).timestamp()
        self.assertEqual(ss.next_daily_time(now, "00:05", utc), expected)

        friday = datetime(2026, 12, 25, 11, 0, tzinfo=timezone.utc).timestamp()
        saturday = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc).timestamp()
        self.assertEqual(ss.next_daily_time(friday, "10:00", utc), saturday)

        leap_eve = datetime(2028, 2, 28, 23, 0, tzinfo=timezone.utc).timestamp()
        leap_day = datetime(2028, 2, 29, 0, 30, tzinfo=timezone.utc).timestamp()
        self.assertEqual(ss.next_daily_time(leap_eve, "00:30", utc), leap_day)
        non_leap_eve = datetime(2027, 2, 28, 23, 0, tzinfo=timezone.utc).timestamp()
        march = datetime(2027, 3, 1, 0, 30, tzinfo=timezone.utc).timestamp()
        self.assertEqual(ss.next_daily_time(non_leap_eve, "00:30", utc), march)

        plan = self.plan(schedule_kind="daily", daily_time="09:00")
        self.assertIsNone(ss.compute_next_run(plan, now, utc))
        enabled = replace(plan, enabled=True, anchor_at=now)
        self.assertEqual(ss.compute_next_run(enabled, now, utc),
                         datetime(2027, 1, 1, 9, 0, tzinfo=timezone.utc).timestamp())
        paused = replace(enabled, paused=True)
        self.assertIsNone(ss.compute_next_run(paused, now, utc))

    def test_local_time_dst_nonexistent_and_repeated(self):
        if ZoneInfo is None:
            self.skipTest("缺少 zoneinfo")
        try:
            tz = ZoneInfo("America/New_York")
        except Exception:
            self.skipTest("缺少 America/New_York 时区数据")
        local = ss.LocalTime(tz)
        # 春季跳时：02:30 不存在，规范化后必须严格大于现在
        now = datetime(2026, 3, 8, 1, 0, tzinfo=tz, fold=0).timestamp()
        ts = ss.next_daily_time(now, "02:30", local)
        self.assertGreater(ts, now)
        local_dt = datetime.fromtimestamp(ts, tz)
        self.assertEqual((local_dt.hour, local_dt.minute), (3, 30))
        # 秋季回拨：01:30 出现两次
        first_115 = datetime(2026, 11, 1, 1, 15, tzinfo=tz, fold=0).timestamp()
        second_115 = datetime(2026, 11, 1, 1, 15, tzinfo=tz, fold=1).timestamp()
        first_130 = datetime(2026, 11, 1, 1, 30, tzinfo=tz, fold=0).timestamp()
        second_130 = datetime(2026, 11, 1, 1, 30, tzinfo=tz, fold=1).timestamp()
        self.assertLess(first_130, second_130)
        self.assertEqual(ss.next_daily_time(first_115, "01:30", local), first_130)
        self.assertEqual(ss.next_daily_time(second_115, "01:30", local), second_130)
        after_second = second_130 + 60
        next_day = datetime(2026, 11, 2, 1, 30, tzinfo=tz, fold=0).timestamp()
        self.assertEqual(ss.next_daily_time(after_second, "01:30", local), next_day)

    def test_local_time_pre_epoch_platform_error_fallback(self):
        class WindowsEpochDatetime(datetime):
            def timestamp(self):
                if self.replace(tzinfo=None) < datetime(1970, 1, 2):
                    raise OSError(22, "Invalid argument")
                return super().timestamp()

            @classmethod
            def fromtimestamp(cls, timestamp, tz=None):
                if timestamp < 0:
                    raise OSError(22, "Invalid argument")
                if tz is None:
                    return super().fromtimestamp(timestamp)
                return super().fromtimestamp(timestamp, tz)

        with patch.object(ss, "datetime", WindowsEpochDatetime), \
                patch.object(ss.time, "timezone", 0):
            local = ss.LocalTime()
            self.assertEqual(local.next_daily_timestamp(1000.0, "09:00"), 32400.0)
            self.assertEqual(local.to_local_datetime(-3600.0), datetime(1969, 12, 31, 23, 0))
            utc = ss.LocalTime(timezone.utc)
            self.assertEqual(utc.next_daily_timestamp(1000.0, "09:00"), 32400.0)


class EngineSchedulingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "workspace"
        self.root.mkdir()
        (self.root / "proj").mkdir()

    def plan(self, **kwargs):
        values = dict(root=self.root, repos=["proj"], branch="main", plan_id="plan-1",
                      schedule_kind="interval", interval_minutes=1)
        values.update(kwargs)
        return ss.new_plan(**values)

    def make_engine(self, *, clock=None, store=None, runner=None, scope_for=None,
                    manual_busy=None, local_time=None):
        self.clock = clock or FakeClock(1000.0)
        self.store = store or ss.MemoryPlanStore()
        self.scope_for = scope_for
        self.manual_busy = manual_busy
        self.runner = runner
        return ss.ScheduledSyncEngine(
            self.store, clock=self.clock, runner=runner, scope_for=scope_for,
            manual_busy=manual_busy, local_time=local_time)

    def counting_runner(self):
        calls = []
        clock_holder = {"clock": None}

        def runner(plan, context, scope):
            calls.append({
                "trigger": context.trigger, "slot_id": context.slot_id,
                "generation": context.generation, "lease_id": context.lease_id,
                "now": context.now,
            })
            clock = clock_holder["clock"]
            if clock is not None:
                clock.advance(5)
            return make_batch(plan, context, clock)

        return runner, calls, clock_holder

    def test_default_off_enable_disable_pause_resume_and_persist(self):
        runner, calls, holder = self.counting_runner()
        engine = self.make_engine(runner=runner)
        holder["clock"] = self.clock
        plan = engine.add_plan(self.plan())
        self.assertFalse(plan.enabled)
        self.assertFalse(plan.auto_snapshot)
        self.clock.advance(10000)
        report = engine.tick()
        self.assertEqual(report.outcomes, ())
        self.assertEqual(calls, [])

        self.clock.set(1000.0)
        enabled = engine.enable("plan-1")
        self.assertTrue(enabled.enabled)
        self.assertFalse(enabled.paused)
        self.assertEqual(enabled.next_run_at, 1060.0)
        again = engine.enable("plan-1")
        self.assertEqual(again.next_run_at, enabled.next_run_at)

        paused = engine.pause("plan-1")
        self.assertTrue(paused.paused)
        self.assertIsNone(paused.next_run_at)
        self.assertEqual(engine.pause("plan-1"), paused)
        self.clock.set(1000 + 3600)
        self.assertEqual(engine.tick().outcomes, ())
        self.assertEqual(calls, [])

        resumed = engine.resume("plan-1")
        self.assertFalse(resumed.paused)
        self.assertEqual(resumed.next_run_at, self.clock.now() + 60)
        self.clock.set(resumed.next_run_at - 1)
        self.assertEqual(engine.tick().outcomes, ())
        self.assertEqual(calls, [])
        # 恢复后的第一次执行不会补跑暂停期间槽位
        self.clock.set(resumed.next_run_at)
        report = engine.tick()
        self.assertEqual(len(report.outcomes), 1)
        self.assertEqual(report.outcomes[0].action, "ran")
        self.assertEqual(len(calls), 1)

        disabled = engine.disable("plan-1")
        self.assertFalse(disabled.enabled)
        self.assertIsNone(disabled.next_run_at)
        self.assertIsNone(disabled.anchor_at)
        self.clock.advance(100000)
        self.assertEqual(engine.tick().outcomes, ())
        with self.assertRaisesRegex(ss.ScheduleError, "无法暂停"):
            engine.pause("plan-1")
        with self.assertRaisesRegex(ss.ScheduleError, "无法恢复"):
            engine.resume("plan-1")
        reenabled = engine.enable("plan-1")
        self.assertGreater(reenabled.next_run_at, self.clock.now())

        # 持久化重载：构造函数启动恢复不会重跑尚未到期的槽位
        reloaded = ss.ScheduledSyncEngine(self.store, clock=self.clock, runner=runner)
        loaded = reloaded.get("plan-1")
        self.assertEqual(loaded.generation, 1)
        self.assertEqual(loaded.last_trigger, ss.TRIGGER_SCHEDULED)
        self.assertEqual(loaded.next_run_at, reenabled.next_run_at)
        self.assertEqual(reloaded.tick().outcomes, ())

    def test_tick_dedup_sleep_rollback_daily_and_same_time(self):
        runner, calls, holder = self.counting_runner()
        engine = self.make_engine(runner=runner)
        holder["clock"] = self.clock
        engine.add_plan(self.plan())
        enabled = engine.enable("plan-1", now=1000.0)
        self.assertEqual(enabled.next_run_at, 1060.0)

        # 跨多个间隔休眠后只补跑一次，next 严格推进到未来
        self.clock.set(1000 + 5 * 60)
        report = engine.tick()
        self.assertEqual(len(report.outcomes), 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["slot_id"], "plan-1@1060")
        plan = engine.get("plan-1")
        self.assertGreater(plan.next_run_at, self.clock.now())
        self.assertEqual(plan.generation, 1)
        self.assertEqual(plan.last_slot, "plan-1@1060")
        # 重复 tick 与唤醒不前移
        for _ in range(4):
            self.assertEqual(engine.tick().outcomes, ())
        self.assertEqual(len(calls), 1)

        # 时钟回拨不产生双跑；随后到新槽位时再运行一次
        self.clock.set(1060)
        self.assertEqual(engine.tick().outcomes, ())
        self.clock.set(plan.next_run_at)
        report = engine.tick()
        self.assertEqual(len(report.outcomes), 1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(engine.tick().outcomes, ())

        # 每日计划跨越多个日槽位也只执行一次，同日重复不触发
        utc = ss.LocalTime(timezone.utc)
        start = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc).timestamp()
        clock = FakeClock(start)
        daily_runner, daily_calls, holder2 = self.counting_runner()
        holder2["clock"] = clock
        daily_engine = ss.ScheduledSyncEngine(
            ss.MemoryPlanStore(), clock=clock, local_time=utc, runner=daily_runner)
        daily_engine.add_plan(self.plan(plan_id="daily", schedule_kind="daily", daily_time="09:00"))
        enabled = daily_engine.enable("daily", now=start)
        expected_first = datetime(2026, 3, 2, 9, 0, tzinfo=timezone.utc).timestamp()
        self.assertEqual(enabled.next_run_at, expected_first)
        clock.set(expected_first - 1)
        self.assertEqual(daily_engine.tick().outcomes, ())
        clock.set(expected_first)
        self.assertEqual(len(daily_engine.tick().outcomes), 1)
        self.assertEqual(daily_engine.tick().outcomes, ())
        # 一次跳过 3 天后唤醒：只补跑一次，next 为未来下一个 09:00
        clock.set(datetime(2026, 3, 5, 10, 30, tzinfo=timezone.utc).timestamp())
        report = daily_engine.tick()
        self.assertEqual(len(report.outcomes), 1)
        self.assertEqual(len(daily_calls), 2)
        daily_plan = daily_engine.get("daily")
        self.assertEqual(daily_plan.next_run_at,
                         datetime(2026, 3, 6, 9, 0, tzinfo=timezone.utc).timestamp())
        self.assertEqual(daily_engine.tick().outcomes, ())
        self.assertEqual(len(daily_calls), 2)

    def test_restart_missed_slots_and_crash_recovery(self):
        runner, calls, holder = self.counting_runner()
        engine = self.make_engine(runner=runner)
        engine.add_plan(self.plan())
        engine.enable("plan-1", now=1000.0)
        self.clock.set(1000 + 5 * 60)
        restarted = ss.ScheduledSyncEngine(self.store, clock=self.clock, runner=runner)
        self.assertEqual(restarted.last_start_report.missed, ("plan-1",))
        plan = restarted.get("plan-1")
        self.assertGreater(plan.next_run_at, self.clock.now())
        self.assertIn("未自动补跑", plan.last_skip_reason)
        self.assertEqual(restarted.tick().outcomes, ())
        self.assertEqual(calls, [])
        # 重启后不自动补跑，但用户点立即试跑可以执行
        outcome = restarted.run_now("plan-1")
        self.assertTrue(outcome.started)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["trigger"], ss.TRIGGER_MANUAL)

        # 崩溃遗留 running_lease：视为已消费槽位，不重跑
        dead = replace(
            self.plan(plan_id="crash"), enabled=True, paused=False, anchor_at=1000.0,
            next_run_at=4600.0, last_slot="crash@1000", generation=2,
            running_lease="deadbeef", running_trigger=ss.TRIGGER_SCHEDULED,
            running_started_at=1000.0)
        store = ss.MemoryPlanStore([dead])
        clock = FakeClock(1000 + 5 * 60)
        crash_calls = []

        def crash_runner(plan, context, scope):
            crash_calls.append(context)
            return make_batch(plan, context, clock)

        crash_engine = ss.ScheduledSyncEngine(store, clock=clock, runner=crash_runner)
        self.assertEqual(crash_engine.last_start_report.recovered, ("crash",))
        crash_plan = crash_engine.get("crash")
        self.assertEqual(crash_plan.running_lease, "")
        self.assertEqual(crash_plan.generation, 2)
        self.assertGreater(crash_plan.next_run_at, clock.now())
        self.assertIn("中断", crash_plan.last_skip_reason)
        self.assertEqual(crash_engine.tick().outcomes, ())
        self.assertEqual(crash_calls, [])

    def test_manual_run_semantics_and_persistence(self):
        runner, calls, holder = self.counting_runner()
        engine = self.make_engine(runner=runner)
        holder["clock"] = self.clock
        engine.add_plan(self.plan())
        with self.assertRaisesRegex(ss.ScheduleError, "不存在"):
            engine.run_now("missing")

        # 未启用计划允许试跑但不改变启用状态/定时时间
        outcome = engine.run_now("plan-1")
        self.assertTrue(outcome.started)
        self.assertEqual(outcome.batch.trigger, ss.TRIGGER_MANUAL)
        self.assertEqual(outcome.batch.trigger_label, "立即试跑")
        plan = engine.get("plan-1")
        self.assertFalse(plan.enabled)
        self.assertIsNone(plan.next_run_at)
        self.assertEqual(plan.last_trigger, ss.TRIGGER_MANUAL)
        self.assertIsNotNone(plan.last_run_at)
        self.assertEqual(plan.generation, 1)
        self.assertEqual(len(plan.last_results), 1)
        self.assertTrue(plan.last_summary)
        stored = self.store.load().plans[0]
        self.assertEqual(stored.last_trigger, ss.TRIGGER_MANUAL)
        self.assertEqual(stored.generation, 1)

        # 已启用计划立即试跑在抢占租约时推进下一次，完成后仍未来
        engine.enable("plan-1", now=self.clock.now())
        before_next = engine.get("plan-1").next_run_at
        self.clock.advance(30)
        outcome = engine.run_now("plan-1")
        self.assertTrue(outcome.started)
        plan = engine.get("plan-1")
        self.assertGreater(plan.next_run_at, self.clock.now())
        self.assertEqual(plan.next_run_at, before_next)  # 仍在锚点网格上
        self.assertEqual(plan.last_trigger, ss.TRIGGER_MANUAL)

        engine.pause("plan-1")
        paused_out = engine.run_now("plan-1")
        self.assertFalse(paused_out.started)
        self.assertIn("已暂停", paused_out.reason)
        self.assertEqual(len(calls), 2)
        engine.stop()
        stopped_out = engine.run_now("plan-1")
        self.assertFalse(stopped_out.started)
        self.assertIn("已停止", stopped_out.reason)

    def test_single_flight_concurrency_manual_busy_and_status(self):
        entered = threading.Event()
        release = threading.Event()
        calls = []
        clock = FakeClock(1000.0)

        def runner(plan, context, scope):
            calls.append(context)
            entered.set()
            release.wait(timeout=10)
            return make_batch(plan, context, clock)

        engine = self.make_engine(clock=clock, runner=runner)
        engine.add_plan(self.plan())
        engine.enable("plan-1", now=1000.0)
        due = engine.get("plan-1").next_run_at
        clock.set(due)

        results = {}
        barrier = threading.Barrier(2)

        def worker(name):
            barrier.wait(timeout=10)
            results[name] = engine.tick()

        threads = [threading.Thread(target=worker, args=(name,)) for name in ("a", "b")]
        for thread in threads:
            thread.start()
        self.assertTrue(entered.wait(timeout=10))
        self.assertTrue(engine.is_busy())
        status = engine.status()
        self.assertTrue(status.busy)
        self.assertIsNotNone(status.active_lease)
        self.assertEqual(status.active_lease.plan_id, "plan-1")
        self.assertEqual(status.active_lease.generation, 1)
        self.assertTrue(status.active_lease.lease_id)

        # 已消费槽位不重复触发；下一槽位到期但同计划仍在执行时跳过不排队
        self.assertEqual(engine.tick(now=due).outcomes, ())
        reserved_next = engine.get("plan-1").next_run_at
        skipped = engine.tick(now=reserved_next)
        self.assertEqual(len(skipped.outcomes), 1)
        self.assertEqual(skipped.outcomes[0].action, "skipped")
        self.assertIn("正在执行", skipped.outcomes[0].reason)
        refused = engine.run_now("plan-1", now=due)
        self.assertFalse(refused.started)
        self.assertIn("正在执行", refused.reason)
        engine.add_plan(self.plan(plan_id="plan-2", repos=["proj"]))
        engine.enable("plan-2", now=1000.0)
        clock.set(engine.get("plan-2").next_run_at)
        due2 = engine.get("plan-2").next_run_at
        other = engine.tick(now=due2)
        self.assertEqual(len(other.outcomes), 1)
        self.assertEqual(other.outcomes[0].action, "skipped")
        self.assertIn("正在执行", other.outcomes[0].reason)
        plan2 = engine.get("plan-2")
        self.assertGreater(plan2.next_run_at, due2)
        self.assertEqual(plan2.last_slot, f"plan-2@{int(due2)}")
        self.assertIn("不排队", plan2.last_skip_reason)

        release.set()
        for thread in threads:
            thread.join(timeout=10)
        self.assertFalse(engine.is_busy())
        self.assertEqual(len(calls), 1)
        actions = sorted(
            outcome.action
            for report in results.values()
            for outcome in report.outcomes
        )
        self.assertEqual(actions, ["ran"])
        self.assertEqual(engine.tick(now=due).outcomes, ())

        # 手动忙锁：跳过、记录中文原因、推进 next；provider 异常按占用
        clock.set(engine.get("plan-1").next_run_at)
        busy_engine = self.make_engine(
            clock=clock, runner=lambda plan, ctx, scope: make_batch(plan, ctx, clock),
            manual_busy=lambda: "应用正在执行手动预览")
        busy_engine.add_plan(self.plan(plan_id="busy"))
        busy_engine.enable("busy", now=clock.now())
        busy_due = busy_engine.get("busy").next_run_at
        clock.set(busy_due)
        report = busy_engine.tick(now=busy_due)
        self.assertEqual(report.outcomes[0].action, "skipped")
        self.assertIn("手动预览", report.outcomes[0].reason)
        busy_plan = busy_engine.get("busy")
        self.assertGreater(busy_plan.next_run_at, busy_due)
        self.assertIn("手动预览", busy_plan.last_skip_reason)
        self.assertEqual(busy_engine.tick(now=busy_due).outcomes, ())
        self.assertFalse(busy_engine.run_now("busy", now=busy_due).started)

        def broken_provider():
            raise RuntimeError("状态读取失败")

        clock.set(busy_engine.get("busy").next_run_at)
        busy_engine.set_manual_busy(broken_provider)
        broken_due = busy_engine.get("busy").next_run_at
        status = busy_engine.status()
        self.assertTrue(status.manual_busy)
        self.assertIn("无法确认", status.manual_reason)
        report = busy_engine.tick(now=broken_due)
        self.assertEqual(report.outcomes[0].action, "skipped")
        self.assertIn("无法确认", report.outcomes[0].reason)

    def test_exception_lease_release_persistence_failures_and_scope(self):
        clock = FakeClock(1000.0)

        def raising_runner(plan, context, scope):
            raise RuntimeError("模拟执行器异常")

        engine = self.make_engine(clock=clock, runner=raising_runner)
        engine.add_plan(self.plan())
        engine.enable("plan-1", now=1000.0)
        clock.set(engine.get("plan-1").next_run_at)
        report = engine.tick()
        self.assertEqual(len(report.outcomes), 1)
        outcome = report.outcomes[0]
        self.assertEqual(outcome.action, "ran")
        self.assertTrue(outcome.started)
        self.assertFalse(engine.is_busy())
        self.assertEqual(outcome.batch.items[0].category, ss.RESULT_FAILED)
        self.assertIn("模拟执行器异常", outcome.batch.items[0].reason)
        plan = engine.get("plan-1")
        self.assertEqual(plan.last_results[0]["category"], ss.RESULT_FAILED)
        self.assertGreater(plan.next_run_at, clock.now())

        # 预留保存失败：不执行副作用、不改变计划状态
        class FlakyStore(ss.MemoryPlanStore):
            def __init__(self, initial=()):
                super().__init__(initial)
                self.fail_next = False
                self.fail_after_runner = False

            def save(self, plans, *, overwrite_load_errors=False):
                if self.fail_next:
                    self.fail_next = False
                    raise ss.ScheduleError("模拟磁盘写入失败")
                super().save(plans, overwrite_load_errors=overwrite_load_errors)

        calls = []
        flaky = FlakyStore()
        holder = {}

        def flaky_runner(plan, context, scope):
            calls.append(context)
            if holder.get("engine") is not None:
                holder["engine"].pause("plan-1") if holder.get("pause") else None
            return make_batch(plan, context, clock)

        engine2 = self.make_engine(clock=clock, store=flaky, runner=flaky_runner)
        holder["engine"] = engine2
        holder["pause"] = False
        engine2.add_plan(self.plan(plan_id="reserve"))
        engine2.enable("reserve", now=clock.now())
        due = engine2.get("reserve").next_run_at
        clock.set(due)
        before = engine2.get("reserve")
        flaky.fail_next = True
        report = engine2.tick(now=due)
        self.assertEqual(report.outcomes[0].action, "error")
        self.assertIn("保存槽位预留失败", report.outcomes[0].reason)
        self.assertEqual(calls, [])
        self.assertEqual(engine2.get("reserve"), before)

        # 执行完成写回失败：保留内存状态并记录 persist_error，租约仍释放
        class FailFinishStore(FlakyStore):
            def save(self, plans, *, overwrite_load_errors=False):
                if self.fail_after_runner:
                    self.fail_after_runner = False
                    raise ss.ScheduleError("模拟结果写入失败")
                super().save(plans, overwrite_load_errors=overwrite_load_errors)

        finish_store = FailFinishStore()
        finish_engine = self.make_engine(clock=clock, store=finish_store, runner=lambda p, c, s: (
            setattr(finish_store, "fail_after_runner", True) or make_batch(p, c, clock)))
        finish_engine.add_plan(self.plan(plan_id="finish"))
        finish_engine.enable("finish", now=clock.now())
        finish_due = finish_engine.get("finish").next_run_at
        clock.set(finish_due)
        report = finish_engine.tick(now=finish_due)
        self.assertEqual(report.outcomes[0].action, "ran")
        self.assertIn("模拟结果写入失败", report.outcomes[0].persist_error)
        self.assertFalse(finish_engine.is_busy())
        persisted_plan = finish_engine.get("finish")
        self.assertEqual(persisted_plan.last_trigger, ss.TRIGGER_SCHEDULED)
        self.assertTrue(persisted_plan.last_summary)
        self.assertIn("模拟结果写入失败", finish_engine.status().persist_error)

        # 执行中被暂停/禁用：完成后不覆盖新状态、不重新排期
        pause_store = ss.MemoryPlanStore()
        pause_engine = self.make_engine(clock=clock, store=pause_store)
        pause_engine.add_plan(self.plan(plan_id="pausing"))
        pause_engine.enable("pausing", now=clock.now())
        pause_due = pause_engine.get("pausing").next_run_at

        def pause_runner(plan, context, scope):
            pause_engine.pause(plan.plan_id)
            return make_batch(plan, context, clock)

        pause_engine.runner = pause_runner
        clock.set(pause_due)
        report = pause_engine.tick(now=pause_due)
        self.assertEqual(report.outcomes[0].action, "ran")
        paused_plan = pause_engine.get("pausing")
        self.assertTrue(paused_plan.paused)
        self.assertIsNone(paused_plan.next_run_at)
        self.assertEqual(paused_plan.last_results[0]["category"], ss.RESULT_NOOP)

        dis_store = ss.MemoryPlanStore()
        dis_engine = self.make_engine(clock=clock, store=dis_store)
        dis_engine.add_plan(self.plan(plan_id="disabling"))
        dis_engine.enable("disabling", now=clock.now())
        dis_due = dis_engine.get("disabling").next_run_at

        def disable_runner(plan, context, scope):
            dis_engine.disable(plan.plan_id)
            return make_batch(plan, context, clock)

        dis_engine.runner = disable_runner
        clock.set(dis_due)
        report = dis_engine.tick(now=dis_due)
        self.assertEqual(report.outcomes[0].action, "ran")
        disabled_plan = dis_engine.get("disabling")
        self.assertFalse(disabled_plan.enabled)
        self.assertIsNone(disabled_plan.next_run_at)

        # 作用域不可用：定时跳过并消费槽位，立即试跑拒绝且无副作用
        scope_calls = []
        scope_engine = self.make_engine(
            clock=clock, runner=lambda p, c, s: scope_calls.append(c) or make_batch(p, c, clock),
            scope_for=lambda root: None)
        scope_engine.add_plan(self.plan(plan_id="scope"))
        scope_engine.enable("scope", now=clock.now())
        scope_due = scope_engine.get("scope").next_run_at
        clock.set(scope_due)
        report = scope_engine.tick(now=scope_due)
        self.assertEqual(report.outcomes[0].action, "skipped")
        self.assertIn("作用域", report.outcomes[0].reason)
        self.assertGreater(scope_engine.get("scope").next_run_at, scope_due)
        self.assertEqual(scope_calls, [])
        refused = scope_engine.run_now("scope", now=clock.now())
        self.assertFalse(refused.started)
        self.assertIn("作用域", refused.reason)
        self.assertEqual(scope_calls, [])

    def test_update_config_remove_plan_stopped_tick_and_scope_root_mismatch(self):
        runner, calls, holder = self.counting_runner()
        engine = self.make_engine(runner=runner)
        holder["clock"] = self.clock
        engine.add_plan(self.plan())
        engine.enable("plan-1", now=1000.0)
        engine.run_now("plan-1")
        before = engine.get("plan-1")
        updated = engine.update_config("plan-1", branch="dev", daily_time="10:00")
        self.assertEqual(updated.branch, "dev")
        self.assertEqual(updated.generation, before.generation)
        self.assertEqual(updated.last_run_at, before.last_run_at)
        self.assertEqual(updated.last_results, before.last_results)
        self.assertGreater(updated.next_run_at, self.clock.now())
        with self.assertRaisesRegex(ss.ScheduleError, "set_auto_snapshot"):
            engine.update_config("plan-1", auto_snapshot=True)
        with self.assertRaisesRegex(ss.ScheduleError, "不支持更新"):
            engine.update_config("plan-1", unknown_field=1)

        engine.stop()
        due = engine.get("plan-1").next_run_at
        report = engine.tick(now=due)
        self.assertEqual(report.outcomes[0].action, "skipped")
        self.assertIn("已停止", report.outcomes[0].reason)
        self.assertEqual(len(calls), 1)
        engine.remove_plan("plan-1")
        self.assertIsNone(engine.get("plan-1"))
        self.assertEqual(engine.plans(), ())

        mismatch_engine = self.make_engine(
            clock=self.clock, runner=runner,
            scope_for=lambda root: ss.WorkspaceScope(root=self.base))
        mismatch_engine.add_plan(self.plan(plan_id="mismatch"))
        mismatch_engine.enable("mismatch", now=self.clock.now())
        due = mismatch_engine.get("mismatch").next_run_at
        report = mismatch_engine.tick(now=due)
        self.assertEqual(report.outcomes[0].action, "skipped")
        self.assertIn("作用域", report.outcomes[0].reason)
        self.assertEqual(len(calls), 1)


class GitExecutionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        config = self.base / "config"
        config.write_text("[user]\n name = 本地测试\n email = test@example.invalid\n", encoding="utf-8")
        env = patch.dict(os.environ, GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM="1")
        env.start()
        self.addCleanup(env.stop)
        self.root = self.base / "workspace"
        self.root.mkdir()
        self.clock = FakeClock(1_700_000_000.0)

    def init_repo(self, name="proj", *, initial=True, remote_name=None):
        remote = self.base / (remote_name or f"{name}.git")
        run(self.base, "init", "--bare", "-b", "main", str(remote))
        path = self.root / name
        run(self.base, "clone", str(remote), str(path))
        if initial:
            (path / "README.md").write_text("v1\n", encoding="utf-8")
            run(path, "add", "README.md")
            run(path, "commit", "-m", "init")
            run(path, "push", "origin", "HEAD:refs/heads/main")
        return path, remote

    def clone(self, name, remote):
        path = self.base / f"{name}-clone"
        run(self.base, "clone", str(remote), str(path))
        return path

    def write_commit(self, path, name, content, message=None):
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        run(path, "add", name)
        run(path, "commit", "-m", message or f"update {name}")
        return run(path, "rev-parse", "HEAD")

    def big_file(self, path, name, size):
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("wb") as stream:
            stream.truncate(size)

    def make_engine(self, plan, *, scope=None, identity_for=None):
        store = ss.MemoryPlanStore()
        engine = ss.ScheduledSyncEngine(
            store, clock=self.clock, identity_for=identity_for,
            scope_for=(lambda root: scope) if scope is not None else None)
        engine.add_plan(plan)
        if plan.auto_snapshot:
            engine.enable(plan.plan_id, acknowledge_auto_snapshot=True, now=self.clock.now())
        else:
            engine.enable(plan.plan_id, now=self.clock.now())
        return engine

    def audit_commands(self):
        recorded = []
        real_relay = relay.run
        real_large = large_files.run

        def wrap(real):
            def inner(path, *args, **kwargs):
                recorded.append((str(path), args, kwargs))
                return real(path, *args, **kwargs)
            return inner

        patchers = [
            patch.object(relay, "run", wrap(real_relay)),
            patch.object(large_files, "run", wrap(real_large)),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        return recorded

    def assert_safe_commands(self, recorded):
        for _path, args, _kwargs in recorded:
            flat = [str(arg) for arg in args]
            for forbidden in ("--force", "--force-with-lease", "--force-if-includes"):
                self.assertFalse(any(forbidden in arg for arg in flat), flat)
            for word in ("reset", "clean", "stash", "rebase", "pull"):
                self.assertNotIn(word, flat)
            if "merge" in flat:
                self.assertIn("--ff-only", flat)

    def test_push_fast_forward_noop_diverged_and_command_audit(self):
        repo, remote = self.init_repo("proj")
        plan = ss.new_plan(self.root, ["proj"], "main", plan_id="plan-1", schedule_kind="daily",
                           daily_time="09:00")
        engine = self.make_engine(plan, scope=ss.WorkspaceScope(root=self.root))
        initial_head = run(repo, "rev-parse", "HEAD")

        out = engine.run_now("plan-1")
        self.assertTrue(out.started)
        item = out.batch.items[0]
        self.assertEqual((item.category, item.action), (ss.RESULT_NOOP, ss.ACTION_NONE))
        self.assertEqual(item.commit, initial_head)
        self.assertTrue(item.remote_verified)
        self.assertTrue(out.batch.all_success)
        self.assertEqual(out.batch.mode, ss.MODE_SYNC)
        self.assertEqual(out.batch.operation, "一键同步")
        self.assertIn("无需同步", out.batch.summary_text())

        ahead_head = self.write_commit(repo, "ahead.txt", "ahead\n")
        recorded = self.audit_commands()
        out = engine.run_now("plan-1")
        item = out.batch.items[0]
        self.assertEqual((item.category, item.action), (ss.RESULT_SUCCESS, ss.ACTION_PUSH))
        self.assertEqual(item.commit, ahead_head)
        self.assertTrue(item.remote_verified)
        self.assertEqual(run(self.base, "ls-remote", str(remote), "refs/heads/main").split()[0], ahead_head)
        self.assertIn("远端核对", item.detail)
        self.assert_safe_commands(recorded)
        self.assertTrue(any("push" in args for _p, args, _k in recorded))

        other = self.clone("proj", remote)
        remote_head = self.write_commit(other, "remote.txt", "remote\n")
        run(other, "push", "origin", "HEAD:refs/heads/main")
        recorded = self.audit_commands()
        out = engine.run_now("plan-1")
        item = out.batch.items[0]
        self.assertEqual((item.category, item.action), (ss.RESULT_SUCCESS, ss.ACTION_FAST_FORWARD))
        self.assertEqual(item.commit, remote_head)
        self.assertEqual(item.upstream, remote_head)
        self.assertTrue(item.remote_verified)
        self.assertEqual(run(repo, "rev-parse", "HEAD"), remote_head)
        self.assertEqual(run(repo, "status", "--porcelain"), "")
        self.assert_safe_commands(recorded)
        ff_calls = [args for _p, args, _k in recorded if "merge" in args]
        self.assertEqual(len(ff_calls), 1)
        self.assertIn("--ff-only", ff_calls[0])

        local_head = self.write_commit(repo, "local-only.txt", "local\n")
        self.write_commit(other, "remote-only.txt", "remote\n")
        run(other, "push", "origin", "HEAD:refs/heads/main")
        remote_before = run(self.base, "ls-remote", str(remote), "refs/heads/main").split()[0]
        merges_before = run(repo, "rev-list", "--merges", "--count", "HEAD")
        recorded = self.audit_commands()
        out = engine.run_now("plan-1")
        item = out.batch.items[0]
        self.assertEqual((item.category, item.action), (ss.RESULT_SKIPPED, ss.ACTION_SKIP))
        self.assertIn("分叉", item.reason)
        self.assertFalse(out.batch.all_success)
        self.assertEqual(run(repo, "rev-parse", "HEAD"), local_head)
        self.assertEqual(run(repo, "rev-list", "--merges", "--count", "HEAD"), merges_before)
        self.assertEqual(run(self.base, "ls-remote", str(remote), "refs/heads/main").split()[0], remote_before)
        self.assertEqual([args for _p, args, _k in recorded if "merge" in args], [])
        self.assert_safe_commands(recorded)

    def test_conflict_pending_target_change_dirty_and_missing(self):
        repo, remote = self.init_repo("conflict")
        other = self.clone("conflict", remote)
        self.write_commit(other, "README.md", "remote-side\n")
        run(other, "push", "origin", "HEAD:refs/heads/main")
        self.write_commit(repo, "README.md", "local-side\n")
        run(repo, "fetch", "origin", "main")
        with self.assertRaises(Stop):
            run(repo, "merge", "FETCH_HEAD")
        self.assertTrue((repo / ".git" / "MERGE_HEAD").exists())
        conflict_head = run(repo, "rev-parse", "HEAD")
        plan = ss.new_plan(self.root, ["conflict"], "main", plan_id="plan-1",
                           schedule_kind="daily", daily_time="09:00")
        engine = self.make_engine(plan, scope=ss.WorkspaceScope(root=self.root))
        out = engine.run_now("plan-1")
        item = out.batch.items[0]
        self.assertEqual(item.category, ss.RESULT_CONFLICT)
        self.assertEqual(item.action, ss.ACTION_SKIP)
        self.assertIn("合并", item.reason)
        self.assertTrue(item.execution_failed)
        self.assertTrue((repo / ".git" / "MERGE_HEAD").exists())
        self.assertEqual(run(repo, "rev-parse", "HEAD"), conflict_head)

        # MERGE_HEAD 无未合并项（MergePending）→ 跳过
        pending, _ = self.init_repo("pending")
        run(pending, "checkout", "-b", "side")
        self.write_commit(pending, "side.txt", "side\n")
        run(pending, "checkout", "main")
        self.write_commit(pending, "main.txt", "main\n")
        run(pending, "merge", "--no-commit", "--no-ff", "side")
        self.assertTrue((pending / ".git" / "MERGE_HEAD").exists())
        pending_head = run(pending, "rev-parse", "HEAD")
        plan_pending = ss.new_plan(self.root, ["pending"], "main", plan_id="pending-plan",
                                   schedule_kind="daily", daily_time="09:00")
        engine.add_plan(plan_pending)
        engine.enable("pending-plan", now=self.clock.now())
        out = engine.run_now("pending-plan")
        item = out.batch.items[0]
        self.assertEqual((item.category, item.action), (ss.RESULT_SKIPPED, ss.ACTION_SKIP))
        self.assertIn("合并待提交", item.reason)
        self.assertTrue((pending / ".git" / "MERGE_HEAD").exists())
        self.assertEqual(run(pending, "rev-parse", "HEAD"), pending_head)

        # 目标分支变化
        target_repo, target_remote = self.init_repo("target")
        run(target_repo, "checkout", "-b", "dev")
        before_remote = run(self.base, "ls-remote", str(target_remote), "refs/heads/main").split()[0]
        plan_target = ss.new_plan(self.root, ["target"], "main", plan_id="target-plan",
                                  schedule_kind="daily", daily_time="09:00")
        engine.add_plan(plan_target)
        engine.enable("target-plan", now=self.clock.now())
        out = engine.run_now("target-plan")
        item = out.batch.items[0]
        self.assertEqual((item.category, item.action), (ss.RESULT_SKIPPED, ss.ACTION_SKIP))
        self.assertIn("目标变化", item.reason)
        self.assertEqual(run(self.base, "ls-remote", str(target_remote), "refs/heads/main").split()[0], before_remote)

        # 默认模式脏仓库跳过（已提交领先也跳过，不提交不推送）
        dirty_repo, dirty_remote = self.init_repo("dirty")
        dirty_head = self.write_commit(dirty_repo, "local.txt", "local\n")
        (dirty_repo / "untracked.txt").write_text("u\n", encoding="utf-8")
        remote_before = run(self.base, "ls-remote", str(dirty_remote), "refs/heads/main").split()[0]
        plan_dirty = ss.new_plan(self.root, ["dirty"], "main", plan_id="dirty-plan",
                                 schedule_kind="daily", daily_time="09:00")
        engine.add_plan(plan_dirty)
        engine.enable("dirty-plan", now=self.clock.now())
        out = engine.run_now("dirty-plan")
        item = out.batch.items[0]
        self.assertEqual((item.category, item.action), (ss.RESULT_SKIPPED, ss.ACTION_SKIP))
        self.assertIn("未提交", item.reason)
        self.assertEqual(run(dirty_repo, "rev-parse", "HEAD"), dirty_head)
        self.assertEqual(run(self.base, "ls-remote", str(dirty_remote), "refs/heads/main").split()[0], remote_before)
        self.assertTrue((dirty_repo / "untracked.txt").exists())

        # 缺失、已忽略、未选定不静默成功；子仓先于父仓排序
        plan_missing = ss.new_plan(self.root, ["missing"], "main", plan_id="missing-plan",
                                   schedule_kind="daily", daily_time="09:00")
        engine.add_plan(plan_missing)
        engine.enable("missing-plan", now=self.clock.now())
        out = engine.run_now("missing-plan")
        item = out.batch.items[0]
        self.assertEqual((item.category, item.action), (ss.RESULT_SKIPPED, ss.ACTION_SKIP))
        self.assertIn("不存在", item.reason)
        self.assertFalse(out.batch.all_success)

        ignored_scope = ss.WorkspaceScope(root=self.root, ignored=("target", "ignored-other"),
                                          workspace_repos=("target", "other", "ignored-other"))
        plan_ignored = ss.new_plan(self.root, ["target"], "main", plan_id="ignored-plan",
                                   schedule_kind="daily", daily_time="09:00")
        store = ss.MemoryPlanStore()
        ignored_engine = ss.ScheduledSyncEngine(
            store, clock=self.clock, scope_for=lambda root: ignored_scope)
        ignored_engine.add_plan(plan_ignored)
        ignored_engine.enable("ignored-plan", now=self.clock.now())
        out = ignored_engine.run_now("ignored-plan")
        item = out.batch.items[0]
        self.assertEqual((item.category, item.action), (ss.RESULT_SKIPPED, ss.ACTION_SKIP))
        self.assertIn("忽略", item.reason)
        self.assertEqual(out.batch.unselected, ("other",))
        self.assertFalse(out.batch.all_success)
        self.assertGreater(out.batch.unselected_count, 0)

        order_plan = ss.new_plan(self.root, ["parent", "parent/child"], "main",
                                 plan_id="order-plan", schedule_kind="daily", daily_time="09:00")
        batch = ss.execute_plan(order_plan, trigger=ss.TRIGGER_MANUAL, now=self.clock.now())
        self.assertEqual([item.repo_key for item in batch.items], ["parent/child", "parent"])
        self.assertTrue(all(item.category == ss.RESULT_SKIPPED for item in batch.items))

    def test_committed_large_files_first_push_increment_delete_boundary_and_auto_recheck(self):
        # 首次推送历史含 >10 MiB 文件：跳过、不推送、不改写历史
        first, first_remote = self.init_repo("firstbig", initial=False)
        self.big_file(first, "first.bin", MAX_SIZE + 1)
        run(first, "add", "first.bin")
        run(first, "commit", "-m", "first big")
        first_head = run(first, "rev-parse", "HEAD")
        plan_first = ss.new_plan(self.root, ["firstbig"], "main", plan_id="first-plan",
                                 schedule_kind="daily", daily_time="09:00")
        engine = self.make_engine(plan_first, scope=ss.WorkspaceScope(root=self.root))
        out = engine.run_now("first-plan")
        item = out.batch.items[0]
        self.assertEqual((item.category, item.action), (ss.RESULT_SKIPPED, ss.ACTION_SKIP))
        self.assertIn("10 MiB", item.reason)
        self.assertIn(str(first), item.detail)
        self.assertIn("first.bin", item.detail)
        self.assertIn(first_head, item.detail)
        self.assertIn("10.00 MiB", item.detail)
        self.assertIn("10,485,761 字节", item.detail)
        self.assertIn("不会自动改写", item.suggestion)
        self.assertEqual(run(first, "rev-parse", "HEAD"), first_head)
        self.assertEqual(run(self.base, "ls-remote", str(first_remote), "refs/heads/main"), "")

        # 增量历史中途添加后删除：仍报告引入提交与路径，远端不变、本地历史不改写
        hist, hist_remote = self.init_repo("hist")
        base_head = run(hist, "rev-parse", "HEAD")
        self.big_file(hist, "added-then-deleted.bin", MAX_SIZE + 2)
        run(hist, "add", "added-then-deleted.bin")
        run(hist, "commit", "-m", "add big")
        added_commit = run(hist, "rev-parse", "HEAD")
        run(hist, "rm", "added-then-deleted.bin")
        run(hist, "commit", "-m", "remove big")
        hist_head = run(hist, "rev-parse", "HEAD")
        plan_hist = ss.new_plan(self.root, ["hist"], "main", plan_id="hist-plan",
                                schedule_kind="daily", daily_time="09:00")
        engine.add_plan(plan_hist)
        engine.enable("hist-plan", now=self.clock.now())
        out = engine.run_now("hist-plan")
        item = out.batch.items[0]
        self.assertEqual((item.category, item.action), (ss.RESULT_SKIPPED, ss.ACTION_SKIP))
        self.assertIn(added_commit, item.detail)
        self.assertIn("added-then-deleted.bin", item.detail)
        self.assertEqual(run(hist, "rev-parse", "HEAD"), hist_head)
        self.assertEqual(run(self.base, "ls-remote", str(hist_remote), "refs/heads/main").split()[0], base_head)
        self.assertEqual(run(hist, "rev-list", "--count", "HEAD"), "3")

        # 恰好 10 MiB 不阻断
        exact, exact_remote = self.init_repo("exact")
        self.big_file(exact, "exact.bin", MAX_SIZE)
        run(exact, "add", "exact.bin")
        run(exact, "commit", "-m", "exact boundary")
        exact_head = run(exact, "rev-parse", "HEAD")
        plan_exact = ss.new_plan(self.root, ["exact"], "main", plan_id="exact-plan",
                                 schedule_kind="daily", daily_time="09:00")
        engine.add_plan(plan_exact)
        engine.enable("exact-plan", now=self.clock.now())
        out = engine.run_now("exact-plan")
        item = out.batch.items[0]
        self.assertEqual((item.category, item.action), (ss.RESULT_SUCCESS, ss.ACTION_PUSH))
        self.assertEqual(run(self.base, "ls-remote", str(exact_remote), "refs/heads/main").split()[0], exact_head)

        # 自动快照后的提交受已提交大文件复核保护（保留本地快照、不推送）
        snap, snap_remote = self.init_repo("snapbig")
        base = run(snap, "rev-parse", "HEAD")
        target = snap / "snapshot-big.txt"
        with target.open("wb") as stream:
            stream.write(b"a" * (MAX_SIZE + 1))
        plan_snap = ss.new_plan(self.root, ["snapbig"], "main", plan_id="snapbig-plan",
                                schedule_kind="daily", daily_time="09:00", auto_snapshot=True)
        snap_engine = self.make_engine(plan_snap, scope=ss.WorkspaceScope(root=self.root))
        with patch.object(relay, "MAX_SIZE", 2 * MAX_SIZE):
            out = snap_engine.run_now("snapbig-plan")
        item = out.batch.items[0]
        self.assertEqual((item.category, item.action), (ss.RESULT_SKIPPED, ss.ACTION_SNAPSHOT_ONLY))
        self.assertIn("超过 10 MiB", item.reason)
        self.assertEqual(item.snapshot_commit, run(snap, "rev-parse", "HEAD"))
        self.assertNotEqual(item.snapshot_commit, base)
        self.assertEqual(item.commit, item.snapshot_commit)
        self.assertIn("snapshot-big.txt", item.detail)
        self.assertIn(item.snapshot_commit, item.detail)
        self.assertEqual(run(self.base, "ls-remote", str(snap_remote), "refs/heads/main").split()[0], base)
        self.assertIn("snapshot-big.txt", run(snap, "ls-tree", "--name-only", "HEAD"))

    def test_auth_and_network_failures_continue_other_repos(self):
        ok, ok_remote = self.init_repo("ok")
        auth, auth_remote = self.init_repo("auth")
        net, net_remote = self.init_repo("net")
        ok_head = self.write_commit(ok, "ok.txt", "ok\n")
        run(net, "remote", "set-url", "origin", str(self.base / "missing-remote.git"))
        auth_remote_tip = run(self.base, "ls-remote", str(auth_remote), "refs/heads/main").split()[0]
        plan = ss.new_plan(self.root, ["auth", "net", "ok"], "main", plan_id="mix",
                           schedule_kind="daily", daily_time="09:00")

        def identity_for(repo):
            if repo.path.name == "auth":
                return relay.Identity("", str(self.base / "missing-key"), frozenset())
            return relay.Identity("", "", frozenset())

        engine = self.make_engine(
            plan, scope=ss.WorkspaceScope(root=self.root), identity_for=identity_for)
        out = engine.run_now("mix")
        self.assertTrue(out.started)
        self.assertEqual(out.batch.total, 3)
        self.assertFalse(out.batch.all_success)
        by_key = {item.repo_key: item for item in out.batch.items}
        self.assertEqual(by_key["auth"].category, ss.RESULT_FAILED)
        self.assertEqual(by_key["auth"].action, ss.ACTION_FAILED)
        self.assertIn("私钥不可用", by_key["auth"].reason)
        self.assertIn("授权", by_key["auth"].suggestion)
        self.assertNotIn("missing-key", by_key["auth"].detail)
        self.assertEqual(by_key["net"].category, ss.RESULT_FAILED)
        self.assertIn("获取远端失败", by_key["net"].reason)
        self.assertEqual((by_key["ok"].category, by_key["ok"].action),
                         (ss.RESULT_SUCCESS, ss.ACTION_PUSH))
        self.assertEqual(by_key["ok"].commit, ok_head)
        self.assertEqual(run(self.base, "ls-remote", str(ok_remote), "refs/heads/main").split()[0], ok_head)
        self.assertEqual(run(self.base, "ls-remote", str(auth_remote), "refs/heads/main").split()[0], auth_remote_tip)
        self.assertEqual(out.batch.counts[ss.RESULT_SUCCESS], 1)
        self.assertEqual(out.batch.counts[ss.RESULT_FAILED], 2)
        self.assertEqual(out.batch.problem_count, 2)
        self.assertIn("失败 2 个", out.batch.summary_text())
        # to_app_dict 契约与 RepoResult 字段
        data = out.batch.to_app_dict()
        self.assertEqual(data["mode"], ss.MODE_SYNC)
        self.assertEqual(data["operation"], "一键同步")
        self.assertEqual(data["trigger"], ss.TRIGGER_MANUAL)
        self.assertEqual(data["trigger_label"], "立即试跑")
        self.assertIsInstance(data["root"], Path)
        self.assertEqual(data["counts"][ss.RESULT_FAILED], 2)
        expected_item_keys = {
            "path", "name", "mode", "operation", "stage", "category", "reason",
            "suggestion", "detail", "preview_result", "execution_result",
            "preview_failed", "execution_failed", "commit",
        }
        for item_data in data["items"]:
            self.assertEqual(set(item_data), expected_item_keys)
            self.assertIsInstance(item_data["path"], Path)
            self.assertEqual(item_data["mode"], ss.MODE_SYNC)
            self.assertEqual(item_data["operation"], "一键同步")
            self.assertEqual(item_data["stage"], ss.STAGE_EXECUTE)
        failed_data = next(item for item in data["items"] if item["name"] == "auth")
        self.assertTrue(failed_data["execution_failed"])
        self.assertFalse(failed_data["preview_failed"])
        self.assertEqual(failed_data["preview_result"], "")
        self.assertIn("失败", failed_data["execution_result"])

    def test_auto_snapshot_exclusions_and_success(self):
        repo, remote = self.init_repo("snap")
        (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
        (repo / "ignored.txt").write_text("ignored\n", encoding="utf-8")
        (repo / "build").mkdir()
        (repo / "build" / "out.bin").write_text("build\n", encoding="utf-8")
        (repo / "id_rsa").write_text("-----BEGIN PRIVATE KEY-----\nSECRET\n", encoding="utf-8")
        self.big_file(repo, "huge.bin", MAX_SIZE + 1)
        (repo / "new.txt").write_text("new\n", encoding="utf-8")
        (repo / "small.png").write_bytes(b"\x89PNG\r\n\x1a\nsmall-image")
        plan = ss.new_plan(self.root, ["snap"], "main", plan_id="snap-plan",
                           schedule_kind="daily", daily_time="09:00", auto_snapshot=True)
        engine = self.make_engine(plan, scope=ss.WorkspaceScope(root=self.root))
        before = run(repo, "rev-parse", "HEAD")
        recorded = self.audit_commands()
        out = engine.run_now("snap-plan")
        self.assert_safe_commands(recorded)
        item = out.batch.items[0]
        self.assertEqual(out.batch.mode, ss.MODE_SYNC_SNAPSHOT)
        self.assertEqual(out.batch.operation, "一键提交本地快照并同步")
        self.assertEqual((item.category, item.action), (ss.RESULT_SUCCESS, ss.ACTION_SNAPSHOT_PUSH))
        self.assertGreaterEqual(item.excluded_count, 4)
        self.assertEqual(item.changed_count, 3)
        self.assertEqual(item.commit, item.snapshot_commit)
        self.assertNotEqual(item.commit, before)
        self.assertTrue(item.remote_verified)
        self.assertEqual(run(self.base, "ls-remote", str(remote), "refs/heads/main").split()[0], item.commit)
        tree = set(run(repo, "ls-tree", "-r", "--name-only", "HEAD").splitlines())
        self.assertIn("new.txt", tree)
        self.assertIn(".gitignore", tree)
        self.assertIn("small.png", tree)
        for excluded in ("ignored.txt", "build/out.bin", "id_rsa", "huge.bin"):
            self.assertNotIn(excluded, tree)
            self.assertTrue((repo / excluded).exists())
        self.assertIn("id_rsa", item.detail)
        self.assertIn("huge.bin", item.detail)
        message = run(repo, "log", "-1", "--format=%s")
        self.assertTrue(message.startswith(ss.DEFAULT_SNAPSHOT_MESSAGE_PREFIX))
        self.assertNotIn(str(self.root), message)
        # 工作区中被排除文件仍保留且不影响已提交状态
        self.assertTrue((repo / "id_rsa").exists())

    def test_auto_snapshot_blocked_partial_staged_excluded_noop_and_remote_ahead(self):
        # 部分暂存阻止自动提交
        partial, partial_remote = self.init_repo("partial")
        (partial / "README.md").write_text("staged\n", encoding="utf-8")
        run(partial, "add", "README.md")
        (partial / "README.md").write_text("unstaged-after-stage\n", encoding="utf-8")
        partial_head = run(partial, "rev-parse", "HEAD")
        partial_remote_head = run(self.base, "ls-remote", str(partial_remote), "refs/heads/main").split()[0]
        plan_partial = ss.new_plan(self.root, ["partial"], "main", plan_id="partial-plan",
                                   schedule_kind="daily", daily_time="09:00", auto_snapshot=True)
        engine = self.make_engine(plan_partial, scope=ss.WorkspaceScope(root=self.root))
        out = engine.run_now("partial-plan")
        item = out.batch.items[0]
        self.assertEqual((item.category, item.action), (ss.RESULT_SKIPPED, ss.ACTION_SKIP))
        self.assertIn("部分暂存", item.reason)
        self.assertEqual(run(partial, "rev-parse", "HEAD"), partial_head)
        self.assertEqual(
            run(self.base, "ls-remote", str(partial_remote), "refs/heads/main").split()[0],
            partial_remote_head)

        # 已暂存的排除项阻止自动提交
        staged, staged_remote = self.init_repo("staged")
        (staged / "id_rsa").write_text("-----BEGIN PRIVATE KEY-----\nSECRET\n", encoding="utf-8")
        run(staged, "add", "id_rsa")
        staged_head = run(staged, "rev-parse", "HEAD")
        staged_remote_head = run(self.base, "ls-remote", str(staged_remote), "refs/heads/main").split()[0]
        plan_staged = ss.new_plan(self.root, ["staged"], "main", plan_id="staged-plan",
                                  schedule_kind="daily", daily_time="09:00", auto_snapshot=True)
        engine.add_plan(plan_staged)
        engine.enable("staged-plan", acknowledge_auto_snapshot=True, now=self.clock.now())
        out = engine.run_now("staged-plan")
        item = out.batch.items[0]
        self.assertEqual((item.category, item.action), (ss.RESULT_SKIPPED, ss.ACTION_SKIP))
        self.assertIn("已暂存的排除项", item.reason)
        self.assertEqual(run(staged, "rev-parse", "HEAD"), staged_head)
        self.assertEqual(
            run(self.base, "ls-remote", str(staged_remote), "refs/heads/main").split()[0],
            staged_remote_head)

        # 仅有被排除项：无合规改动不产生空提交
        excluded_only, excluded_remote = self.init_repo("excluded")
        (excluded_only / "id_rsa").write_text("-----BEGIN PRIVATE KEY-----\nSECRET\n", encoding="utf-8")
        (excluded_only / "build").mkdir()
        (excluded_only / "build" / "x.bin").write_text("x\n", encoding="utf-8")
        self.big_file(excluded_only, "big.bin", MAX_SIZE + 1)
        excluded_head = run(excluded_only, "rev-parse", "HEAD")
        excluded_remote_head = run(self.base, "ls-remote", str(excluded_remote), "refs/heads/main").split()[0]
        plan_excluded = ss.new_plan(self.root, ["excluded"], "main", plan_id="excluded-plan",
                                    schedule_kind="daily", daily_time="09:00", auto_snapshot=True)
        engine.add_plan(plan_excluded)
        engine.enable("excluded-plan", acknowledge_auto_snapshot=True, now=self.clock.now())
        out = engine.run_now("excluded-plan")
        item = out.batch.items[0]
        self.assertEqual((item.category, item.action), (ss.RESULT_NOOP, ss.ACTION_NONE))
        self.assertIn("无合规改动", item.reason)
        self.assertIn("未产生空提交", item.reason)
        self.assertEqual(item.changed_count, 0)
        self.assertGreaterEqual(item.excluded_count, 3)
        self.assertEqual(run(excluded_only, "rev-parse", "HEAD"), excluded_head)
        self.assertEqual(
            run(self.base, "ls-remote", str(excluded_remote), "refs/heads/main").split()[0],
            excluded_remote_head)

        # 脏仓库且远端领先：跳过，不产生快照/分叉/合并
        ahead, ahead_remote = self.init_repo("aheaddirty")
        ahead_clone = self.clone("aheaddirty", ahead_remote)
        remote_head = self.write_commit(ahead_clone, "remote.txt", "remote\n")
        run(ahead_clone, "push", "origin", "HEAD:refs/heads/main")
        local_head = run(ahead, "rev-parse", "HEAD")
        (ahead / "local-dirty.txt").write_text("dirty\n", encoding="utf-8")
        plan_ahead = ss.new_plan(self.root, ["aheaddirty"], "main", plan_id="ahead-plan",
                                 schedule_kind="daily", daily_time="09:00", auto_snapshot=True)
        engine.add_plan(plan_ahead)
        engine.enable("ahead-plan", acknowledge_auto_snapshot=True, now=self.clock.now())
        out = engine.run_now("ahead-plan")
        item = out.batch.items[0]
        self.assertEqual((item.category, item.action), (ss.RESULT_SKIPPED, ss.ACTION_SKIP))
        self.assertIn("远端已领先", item.reason)
        self.assertEqual(run(ahead, "rev-parse", "HEAD"), local_head)
        self.assertEqual(run(self.base, "ls-remote", str(ahead_remote), "refs/heads/main").split()[0], remote_head)
        self.assertTrue((ahead / "local-dirty.txt").exists())

        # 脏仓库且分叉：跳过，不产生快照
        diverged, diverged_remote = self.init_repo("divdirty")
        div_clone = self.clone("divdirty", diverged_remote)
        local_ahead = self.write_commit(diverged, "local.txt", "local\n")
        self.write_commit(div_clone, "remote.txt", "remote\n")
        run(div_clone, "push", "origin", "HEAD:refs/heads/main")
        remote_head = run(div_clone, "rev-parse", "HEAD")
        (diverged / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        plan_div = ss.new_plan(self.root, ["divdirty"], "main", plan_id="div-plan",
                               schedule_kind="daily", daily_time="09:00", auto_snapshot=True)
        engine.add_plan(plan_div)
        engine.enable("div-plan", acknowledge_auto_snapshot=True, now=self.clock.now())
        out = engine.run_now("div-plan")
        item = out.batch.items[0]
        self.assertEqual((item.category, item.action), (ss.RESULT_SKIPPED, ss.ACTION_SKIP))
        self.assertIn("分叉", item.reason)
        self.assertEqual(run(diverged, "rev-parse", "HEAD"), local_ahead)
        self.assertEqual(run(self.base, "ls-remote", str(diverged_remote), "refs/heads/main").split()[0], remote_head)

    def test_auto_snapshot_remote_changed_conflict_clean_ahead_unborn_and_manual_paths(self):
        # 快照后远端变化：不推送、保留本地快照、跳过说明
        changed, changed_remote = self.init_repo("changed")
        other = self.clone("changed", changed_remote)
        (changed / "new.txt").write_text("new\n", encoding="utf-8")
        before = run(changed, "rev-parse", "HEAD")
        plan = ss.new_plan(self.root, ["changed"], "main", plan_id="changed-plan",
                           schedule_kind="daily", daily_time="09:00", auto_snapshot=True)
        engine = self.make_engine(plan, scope=ss.WorkspaceScope(root=self.root))
        real_save = relay.save_snapshot

        def save_then_remote_advance(repo_plan, children, key, message):
            result = real_save(repo_plan, children, key, message)
            self.write_commit(other, "remote-after-snapshot.txt", "remote\n")
            run(other, "push", "origin", "HEAD:refs/heads/main")
            return result

        with patch.object(relay, "save_snapshot", save_then_remote_advance):
            out = engine.run_now("changed-plan")
        item = out.batch.items[0]
        self.assertEqual((item.category, item.action), (ss.RESULT_SKIPPED, ss.ACTION_SNAPSHOT_ONLY))
        self.assertIn("快照后远端已变化", item.reason)
        local_head = run(changed, "rev-parse", "HEAD")
        remote_head = run(other, "rev-parse", "HEAD")
        self.assertNotEqual(local_head, before)
        self.assertEqual(item.snapshot_commit, local_head)
        self.assertEqual(item.commit, local_head)
        self.assertEqual(run(self.base, "ls-remote", str(changed_remote), "refs/heads/main").split()[0], remote_head)
        self.assertIn("new.txt", run(changed, "ls-tree", "--name-only", "HEAD"))
        self.assertNotIn("new.txt", run(other, "ls-tree", "--name-only", "HEAD"))

        # 自动快照模式冲突仓库跳过且不产生快照
        conflict, conflict_remote = self.init_repo("autoconflict")
        conflict_other = self.clone("autoconflict", conflict_remote)
        self.write_commit(conflict_other, "README.md", "remote\n")
        run(conflict_other, "push", "origin", "HEAD:refs/heads/main")
        self.write_commit(conflict, "README.md", "local\n")
        run(conflict, "fetch", "origin", "main")
        with self.assertRaises(Stop):
            run(conflict, "merge", "FETCH_HEAD")
        conflict_head = run(conflict, "rev-parse", "HEAD")
        (conflict / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        conflict_remote_head = run(self.base, "ls-remote", str(conflict_remote), "refs/heads/main").split()[0]
        plan_conflict = ss.new_plan(self.root, ["autoconflict"], "main", plan_id="autoconflict-plan",
                                    schedule_kind="daily", daily_time="09:00", auto_snapshot=True)
        engine.add_plan(plan_conflict)
        engine.enable("autoconflict-plan", acknowledge_auto_snapshot=True, now=self.clock.now())
        out = engine.run_now("autoconflict-plan")
        item = out.batch.items[0]
        self.assertEqual(item.category, ss.RESULT_CONFLICT)
        self.assertEqual(item.action, ss.ACTION_SKIP)
        self.assertEqual(run(conflict, "rev-parse", "HEAD"), conflict_head)
        self.assertTrue((conflict / ".git" / "MERGE_HEAD").exists())
        self.assertEqual(
            run(self.base, "ls-remote", str(conflict_remote), "refs/heads/main").split()[0],
            conflict_remote_head)
        self.assertTrue((conflict / "dirty.txt").exists())

        # 自动快照模式下干净仓库仍按默认规则推送，不创建额外快照
        clean, clean_remote = self.init_repo("cleanahead")
        clean_head = self.write_commit(clean, "clean.txt", "clean\n")
        plan_clean = ss.new_plan(self.root, ["cleanahead"], "main", plan_id="clean-plan",
                                 schedule_kind="daily", daily_time="09:00", auto_snapshot=True)
        engine.add_plan(plan_clean)
        engine.enable("clean-plan", acknowledge_auto_snapshot=True, now=self.clock.now())
        out = engine.run_now("clean-plan")
        item = out.batch.items[0]
        self.assertEqual((item.category, item.action), (ss.RESULT_SUCCESS, ss.ACTION_PUSH))
        self.assertEqual(item.mode, ss.MODE_SYNC_SNAPSHOT)
        self.assertEqual(item.commit, clean_head)
        self.assertEqual(item.changed_count, 0)
        self.assertEqual(item.snapshot_commit, "")
        self.assertEqual(
            run(self.base, "ls-remote", str(clean_remote), "refs/heads/main").split()[0], clean_head)

        # 未出生分支 + 空远端：自动快照允许首次提交并推送
        unborn, unborn_remote = self.init_repo("unborn", initial=False)
        (unborn / "first.txt").write_text("first\n", encoding="utf-8")
        plan_unborn = ss.new_plan(self.root, ["unborn"], "main", plan_id="unborn-plan",
                                  schedule_kind="daily", daily_time="09:00", auto_snapshot=True)
        engine.add_plan(plan_unborn)
        engine.enable("unborn-plan", acknowledge_auto_snapshot=True, now=self.clock.now())
        out = engine.run_now("unborn-plan")
        item = out.batch.items[0]
        self.assertEqual((item.category, item.action), (ss.RESULT_SUCCESS, ss.ACTION_SNAPSHOT_PUSH))
        unborn_head = run(unborn, "rev-parse", "HEAD")
        self.assertEqual(item.commit, unborn_head)
        self.assertEqual(item.snapshot_commit, unborn_head)
        self.assertEqual(run(self.base, "ls-remote", str(unborn_remote), "refs/heads/main").split()[0], unborn_head)
        self.assertIn("first.txt", run(unborn, "ls-tree", "--name-only", "HEAD"))

        # 手动快照/同步路径保持可用
        manual, manual_remote = self.init_repo("manual")
        (manual / "note.txt").write_text("note\n", encoding="utf-8")
        manual_plan = relay.preview(relay.inspect(manual), [], "")
        self.assertIn(("note.txt", "新增"), manual_plan.changes)
        text = relay.publish(manual_plan, [], "", "手动同步", sync=False, take_snapshot=True)
        self.assertIn("已推送并核对", text)
        manual_head = run(manual, "rev-parse", "HEAD")
        self.assertEqual(run(self.base, "ls-remote", str(manual_remote), "refs/heads/main").split()[0], manual_head)
        self.assertIn("note.txt", run(manual, "ls-tree", "--name-only", "HEAD"))

        # 空批次不显示为全部成功
        empty = ss.ScheduledBatchResult(
            plan_id="empty", mode=ss.MODE_SYNC, trigger=ss.TRIGGER_MANUAL, root=self.root,
            started_at=1.0, finished_at=2.0)
        self.assertFalse(empty.all_success)
        self.assertEqual(empty.total, 0)
        self.assertIn("共 0 个仓库", empty.summary_text())
        self.assertEqual(empty.to_app_dict()["items"], [])

    def test_auto_snapshot_dirty_with_ahead_commit_and_only_excluded_files_pushes_existing(self):
        repo, remote = self.init_repo("aheadexcluded")
        ahead_head = self.write_commit(repo, "ahead.txt", "ahead\n")
        (repo / "id_rsa").write_text("-----BEGIN PRIVATE KEY-----\nSECRET\n", encoding="utf-8")
        (repo / "build").mkdir()
        (repo / "build" / "x.bin").write_text("x\n", encoding="utf-8")
        plan = ss.new_plan(self.root, ["aheadexcluded"], "main", plan_id="aex",
                           schedule_kind="daily", daily_time="09:00", auto_snapshot=True)
        engine = self.make_engine(plan, scope=ss.WorkspaceScope(root=self.root))
        out = engine.run_now("aex")
        item = out.batch.items[0]
        self.assertEqual((item.category, item.action), (ss.RESULT_SUCCESS, ss.ACTION_PUSH))
        self.assertEqual(item.commit, ahead_head)
        self.assertEqual(item.snapshot_commit, "")
        self.assertEqual(item.changed_count, 0)
        self.assertGreaterEqual(item.excluded_count, 2)
        self.assertIn("无合规改动", item.detail)
        self.assertEqual(run(repo, "rev-parse", "HEAD"), ahead_head)
        self.assertEqual(run(self.base, "ls-remote", str(remote), "refs/heads/main").split()[0], ahead_head)
        self.assertTrue((repo / "id_rsa").exists())


class ManualGuardAndOverwriteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "workspace"
        self.root.mkdir()
        self.clock = FakeClock(1_700_000_000.0)

    def plan(self, **kwargs):
        values = dict(root=self.root, repos=["proj"], branch="main", plan_id="plan-1",
                      schedule_kind="daily", daily_time="09:00")
        values.update(kwargs)
        return ss.new_plan(**values)

    def test_manual_guard_blocks_tick_and_rejects_during_active_lease(self):
        store = ss.MemoryPlanStore()
        calls = []
        started = threading.Event()
        release = threading.Event()

        def runner(plan, context, scope):
            calls.append(context.trigger)
            started.set()
            release.wait(5)
            return make_batch(plan, context, self.clock)

        engine = ss.ScheduledSyncEngine(store, clock=self.clock, runner=runner)
        engine.add_plan(self.plan())
        engine.enable("plan-1", now=self.clock.now())
        due = engine.get("plan-1").next_run_at
        ok, reason = engine.begin_manual("手动同步进行中")
        self.assertTrue(ok)
        self.assertEqual(reason, "")
        self.assertTrue(engine.status().manual_busy)
        self.assertIn("手动同步进行中", engine.status().manual_reason)
        self.clock.set(due)
        report = engine.tick(now=due)
        self.assertEqual(report.outcomes[0].action, "skipped")
        self.assertIn("手动同步进行中", report.outcomes[0].reason)
        self.assertEqual(calls, [])
        self.assertGreater(engine.get("plan-1").next_run_at, due)
        refused = engine.run_now("plan-1", now=self.clock.now())
        self.assertFalse(refused.started)
        self.assertIn("手动同步进行中", refused.reason)
        engine.end_manual()
        self.assertFalse(engine.status().manual_busy)

        due2 = engine.get("plan-1").next_run_at
        self.clock.set(due2)
        holder = {}

        def run_tick():
            holder["report"] = engine.tick(now=due2)

        thread = threading.Thread(target=run_tick)
        thread.start()
        self.assertTrue(started.wait(5))
        ok, reason = engine.begin_manual("另一个手动操作")
        self.assertFalse(ok)
        self.assertIn("定时同步任务正在执行", reason)
        self.assertIn("plan-1", reason)
        release.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(holder["report"].outcomes[0].action, "ran")
        self.assertEqual(calls, ["scheduled"])
        ok, _ = engine.begin_manual("手动操作")
        self.assertTrue(ok)
        engine.end_manual()

    def test_overwrite_plans_clears_load_errors_and_blocks_bad_file(self):
        path = self.base / "scheduled.json"
        path.write_text(json.dumps({"version": 99, "plans": []}), encoding="utf-8")
        store = ss.PlanFileStore(path)
        engine = ss.ScheduledSyncEngine(store, clock=self.clock)
        self.assertTrue(engine.load_errors)
        self.assertIn("版本 99", "；".join(engine.load_errors))
        plan = self.plan()
        with self.assertRaisesRegex(ss.ScheduleError, "加载时存在错误"):
            engine.add_plan(plan)
        self.assertIsNone(engine.get("plan-1"))
        ordered = engine.overwrite_plans([plan])
        self.assertEqual([p.plan_id for p in ordered], ["plan-1"])
        self.assertEqual(engine.load_errors, ())
        self.assertEqual(engine.last_error, "")
        self.assertEqual(store.load_errors, ())
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 1)
        self.assertEqual([p["plan_id"] for p in data["plans"]], ["plan-1"])
        reloaded = ss.PlanFileStore(path).load()
        self.assertEqual(reloaded.errors, ())
        self.assertEqual([p.plan_id for p in reloaded.plans], ["plan-1"])

        symlink = self.base / "link.json"
        target = self.base / "target.json"
        target.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        symlink.symlink_to(target)
        link_store = ss.PlanFileStore(symlink)
        link_engine = ss.ScheduledSyncEngine(link_store, clock=self.clock)
        self.assertTrue(link_engine.load_errors)
        with self.assertRaisesRegex(ss.ScheduleError, "符号链接"):
            link_engine.overwrite_plans([plan])
        self.assertTrue(link_engine.load_errors)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["version"], 1)


class ReviewRound2Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        config = self.base / "config"
        config.write_text("[user]\n name = 本地测试\n email = test@example.invalid\n", encoding="utf-8")
        env = patch.dict(os.environ, GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM="1")
        env.start()
        self.addCleanup(env.stop)
        self.root = self.base / "workspace"
        self.root.mkdir()
        self.clock = FakeClock(1_700_000_000.0)

    def init_repo(self, name, *, initial=True):
        remote = self.base / f"{name}.git"
        run(self.base, "init", "--bare", "-b", "main", str(remote))
        path = self.root / name
        run(self.base, "clone", str(remote), str(path))
        if initial:
            (path / "README.md").write_text("v1\n", encoding="utf-8")
            run(path, "add", "README.md")
            run(path, "commit", "-m", "init")
            run(path, "push", "origin", "HEAD:refs/heads/main")
        return path, remote

    def write_commit(self, path, name, content):
        target = path / name
        target.write_text(content, encoding="utf-8")
        run(path, "add", name)
        run(path, "commit", "-m", f"update {name}")
        return run(path, "rev-parse", "HEAD")

    def engine(self, *, runner=None, scope_for=None, clock=None):
        return ss.ScheduledSyncEngine(
            ss.MemoryPlanStore(), clock=clock or self.clock, runner=runner,
            scope_for=scope_for)

    def enable(self, engine, plan_id, now=None):
        plan = engine.get(plan_id)
        engine.enable(
            plan_id, now=self.clock.now() if now is None else now,
            acknowledge_auto_snapshot=bool(plan.auto_snapshot))
        return engine.get(plan_id)

    def test_ready_scope_precheck_skips_before_git_side_effects(self):
        repo, remote = self.init_repo("proj")
        head = self.write_commit(repo, "ahead.txt", "ahead\n")
        remote_before = run(self.base, "ls-remote", str(remote), "refs/heads/main").split()[0]
        plan = ss.new_plan(self.root, ["proj"], "main", plan_id="ready-missing",
                           schedule_kind="daily", daily_time="09:00")
        scope = ss.WorkspaceScope(root=self.root, workspace_repos=())
        engine = self.engine(scope_for=lambda root: scope)
        engine.add_plan(plan)
        self.enable(engine, "ready-missing")
        with patch.object(relay, "inspect", side_effect=AssertionError("未就绪仓库不应 inspect")), \
                patch.object(relay, "fetch", side_effect=AssertionError("未就绪仓库不应 fetch")), \
                patch.object(relay, "preview", side_effect=AssertionError("未就绪仓库不应预览")), \
                patch.object(relay, "publish", side_effect=AssertionError("未就绪仓库不应推送")), \
                patch.object(relay, "run", side_effect=AssertionError("未就绪仓库不应执行 Git")):
            out = engine.run_now("ready-missing")
        self.assertTrue(out.started)
        item = out.batch.items[0]
        self.assertEqual((item.category, item.action), (ss.RESULT_SKIPPED, ss.ACTION_SKIP))
        self.assertIn("就绪仓库列表", item.reason)
        self.assertIn("地址清单不匹配", item.reason)
        self.assertIn("重新扫描", item.suggestion)
        self.assertFalse(out.batch.all_success)
        self.assertEqual(run(repo, "rev-parse", "HEAD"), head)
        self.assertEqual(run(self.base, "ls-remote", str(remote), "refs/heads/main").split()[0],
                         remote_before)

        # 自动快照模式同样在快照/提交/推送前跳过
        snap, snap_remote = self.init_repo("snap")
        (snap / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        snap_head = run(snap, "rev-parse", "HEAD")
        snap_before = run(self.base, "ls-remote", str(snap_remote), "refs/heads/main").split()[0]
        snap_plan = ss.new_plan(self.root, ["snap"], "main", plan_id="ready-snap",
                                schedule_kind="daily", daily_time="09:00", auto_snapshot=True)
        snap_scope = ss.WorkspaceScope(root=self.root, workspace_repos=())
        snap_engine = self.engine(scope_for=lambda root: snap_scope)
        snap_engine.add_plan(snap_plan)
        self.enable(snap_engine, "ready-snap")
        with patch.object(relay, "preview_snapshot", side_effect=AssertionError("不应预览快照")), \
                patch.object(relay, "save_snapshot", side_effect=AssertionError("不应提交快照")), \
                patch.object(relay, "publish", side_effect=AssertionError("不应推送")):
            out = snap_engine.run_now("ready-snap")
        item = out.batch.items[0]
        self.assertEqual((item.category, item.action), (ss.RESULT_SKIPPED, ss.ACTION_SKIP))
        self.assertIn("就绪仓库列表", item.reason)
        self.assertEqual(run(snap, "rev-parse", "HEAD"), snap_head)
        self.assertEqual(run(self.base, "ls-remote", str(snap_remote), "refs/heads/main").split()[0],
                         snap_before)
        self.assertTrue((snap / "dirty.txt").exists())
        self.assertNotIn("dirty.txt", run(snap, "ls-tree", "--name-only", "HEAD"))

        # 部分就绪：就绪仓正常执行，未就绪仓跳过，其他仓继续
        ready_repo, ready_remote = self.init_repo("ready")
        ready_head = self.write_commit(ready_repo, "ready.txt", "ready\n")
        unready, unready_remote = self.init_repo("unready")
        unready_head = self.write_commit(unready, "unready.txt", "unready\n")
        unready_remote_head = run(self.base, "ls-remote", str(unready_remote),
                                  "refs/heads/main").split()[0]
        plan_partial = ss.new_plan(self.root, ["ready", "unready"], "main",
                                   plan_id="ready-partial", schedule_kind="daily",
                                   daily_time="09:00")
        partial_scope = ss.WorkspaceScope(root=self.root, workspace_repos=("ready",))
        partial_engine = self.engine(scope_for=lambda root: partial_scope)
        partial_engine.add_plan(plan_partial)
        self.enable(partial_engine, "ready-partial")
        out = partial_engine.run_now("ready-partial")
        by_key = {item.repo_key: item for item in out.batch.items}
        self.assertEqual((by_key["ready"].category, by_key["ready"].action),
                         (ss.RESULT_SUCCESS, ss.ACTION_PUSH))
        self.assertEqual(by_key["ready"].commit, ready_head)
        self.assertEqual(by_key["unready"].category, ss.RESULT_SKIPPED)
        self.assertIn("就绪仓库列表", by_key["unready"].reason)
        self.assertEqual(run(self.base, "ls-remote", str(ready_remote), "refs/heads/main").split()[0],
                         ready_head)
        self.assertEqual(run(unready, "rev-parse", "HEAD"), unready_head)
        self.assertEqual(run(self.base, "ls-remote", str(unready_remote),
                             "refs/heads/main").split()[0], unready_remote_head)

        # 忽略检查优先于就绪检查，保持既有中文原因
        ignored_scope = ss.WorkspaceScope(root=self.root, ignored=("ready",),
                                          workspace_repos=())
        ignored_plan = ss.new_plan(self.root, ["ready"], "main", plan_id="ignored-first",
                                   schedule_kind="daily", daily_time="09:00")
        ignored_engine = self.engine(scope_for=lambda root: ignored_scope)
        ignored_engine.add_plan(ignored_plan)
        self.enable(ignored_engine, "ignored-first")
        out = ignored_engine.run_now("ignored-first")
        self.assertIn("忽略", out.batch.items[0].reason)
        self.assertNotIn("就绪仓库列表", out.batch.items[0].reason)

        # workspace_repos=None 保持旧契约兼容
        self.engine(scope_for=lambda root: ss.WorkspaceScope(root=self.root))
        compat_plan = ss.new_plan(self.root, ["ready"], "main", plan_id="ready-compat",
                                  schedule_kind="daily", daily_time="09:00")
        compat_engine = self.engine(scope_for=lambda root: ss.WorkspaceScope(root=self.root))
        compat_engine.add_plan(compat_plan)
        self.enable(compat_engine, "ready-compat")
        out = compat_engine.run_now("ready-compat")
        self.assertNotEqual(out.batch.items[0].category, ss.RESULT_SKIPPED)

    def test_multiple_due_plans_same_tick_consume_others_without_queueing(self):
        clock = FakeClock(1000.0)
        calls = []

        def runner(plan, context, scope):
            calls.append((plan.plan_id, context.due_at, context.now, clock.now()))
            clock.t += 600.0
            return make_batch(plan, context, clock)

        engine = self.engine(runner=runner, clock=clock)
        for plan_id in ("a", "b", "c"):
            engine.add_plan(ss.new_plan(self.root, ["proj"], "main", plan_id=plan_id,
                                        schedule_kind="interval", interval_minutes=60))
            self.enable(engine, plan_id, now=1000.0)
        due = engine.get("a").next_run_at
        self.assertEqual(engine.get("b").next_run_at, due)
        self.assertEqual(engine.get("c").next_run_at, due)
        clock.set(due)
        report = engine.tick(now=due)
        outcomes = {outcome.plan_id: outcome for outcome in report.outcomes}
        self.assertEqual(set(outcomes), {"a", "b", "c"})
        self.assertEqual((outcomes["a"].action, outcomes["a"].started), ("ran", True))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0], ("a", due, due, due))
        for plan_id in ("b", "c"):
            outcome = outcomes[plan_id]
            self.assertEqual((outcome.action, outcome.started), ("skipped", False))
            self.assertIn("同一轮检查", outcome.reason)
            self.assertIn("不排队", outcome.reason)
            self.assertEqual(outcome.due_at, due)
            self.assertEqual(outcome.slot_id, f"{plan_id}@{int(due)}")
            self.assertEqual(outcome.generation, 0)
            plan = engine.get(plan_id)
            self.assertEqual(plan.last_slot, f"{plan_id}@{int(due)}")
            self.assertEqual(plan.last_skip_at, due)
            self.assertIn("同一轮检查", plan.last_skip_reason)
            self.assertEqual(plan.generation, 0)
            self.assertGreater(plan.next_run_at, clock.now())
            self.assertEqual(plan.last_trigger, "")
        self.assertEqual(engine.get("a").generation, 1)
        self.assertEqual(engine.get("a").last_trigger, "scheduled")
        self.assertFalse(engine.is_busy())
        self.assertIsNone(engine.active_lease())
        # 同一时刻重复 tick 不重复执行/不重复消费
        self.assertEqual(engine.tick(now=due).outcomes, ())
        self.assertEqual(len(calls), 1)

        # 首个执行推进时钟越过被跳过计划的下一槽位时，其 next 仍推进到未来
        clock2 = FakeClock(5000.0)
        calls2 = []

        def runner2(plan, context, scope):
            calls2.append(plan.plan_id)
            clock2.t += 600.0
            return make_batch(plan, context, clock2)

        engine2 = self.engine(runner=runner2, clock=clock2)
        for plan_id in ("a", "b"):
            engine2.add_plan(ss.new_plan(self.root, ["proj"], "main", plan_id=plan_id,
                                         schedule_kind="interval", interval_minutes=5))
            self.enable(engine2, plan_id, now=5000.0)
        due2 = engine2.get("a").next_run_at
        clock2.set(due2)
        report = engine2.tick(now=due2)
        outcomes2 = {outcome.plan_id: outcome for outcome in report.outcomes}
        self.assertEqual(outcomes2["a"].action, "ran")
        self.assertEqual(outcomes2["b"].action, "skipped")
        self.assertEqual(calls2, ["a"])
        skipped_b = engine2.get("b")
        self.assertGreater(skipped_b.next_run_at, clock2.now())
        self.assertEqual(skipped_b.last_slot, f"b@{int(due2)}")
        self.assertEqual(skipped_b.last_skip_at, due2)
        self.assertIn("同一轮检查", skipped_b.last_skip_reason)

        # 混合暂停/未到期：仅到期计划执行，其他计划状态不变
        clock3 = FakeClock(1000.0)
        calls3 = []
        engine3 = self.engine(clock=clock3, runner=lambda plan, ctx, scope: (
            calls3.append(plan.plan_id) or make_batch(plan, ctx, clock3)))
        engine3.add_plan(ss.new_plan(self.root, ["proj"], "main", plan_id="due",
                                     schedule_kind="interval", interval_minutes=10))
        engine3.add_plan(ss.new_plan(self.root, ["proj"], "main", plan_id="paused",
                                     schedule_kind="interval", interval_minutes=10))
        engine3.add_plan(ss.new_plan(self.root, ["proj"], "main", plan_id="future",
                                     schedule_kind="interval", interval_minutes=10))
        self.enable(engine3, "due", now=1000.0)
        self.enable(engine3, "paused", now=1000.0)
        engine3.pause("paused")
        self.enable(engine3, "future", now=1200.0)
        future_next = engine3.get("future").next_run_at
        due3 = engine3.get("due").next_run_at
        clock3.set(due3)
        report = engine3.tick(now=due3)
        self.assertEqual([(o.plan_id, o.action) for o in report.outcomes], [("due", "ran")])
        self.assertEqual(calls3, ["due"])
        self.assertTrue(engine3.get("paused").paused)
        self.assertEqual(engine3.get("future").generation, 0)
        self.assertEqual(engine3.get("future").next_run_at, future_next)
        self.assertEqual(engine3.get("future").last_trigger, "")

        # 首个执行异常仍释放租约、消费其他同 tick 槽位，不继续执行第二个
        clock4 = FakeClock(1000.0)
        calls4 = []

        def failing_runner(plan, context, scope):
            calls4.append(plan.plan_id)
            clock4.t += 600.0
            raise RuntimeError("模拟执行异常")

        engine4 = self.engine(runner=failing_runner, clock=clock4)
        for plan_id in ("a", "b"):
            engine4.add_plan(ss.new_plan(self.root, ["proj"], "main", plan_id=plan_id,
                                         schedule_kind="interval", interval_minutes=60))
            self.enable(engine4, plan_id, now=1000.0)
        due4 = engine4.get("a").next_run_at
        clock4.set(due4)
        report = engine4.tick(now=due4)
        outcomes4 = {outcome.plan_id: outcome for outcome in report.outcomes}
        self.assertEqual(outcomes4["a"].action, "ran")
        self.assertEqual(outcomes4["a"].batch.items[0].category, ss.RESULT_FAILED)
        self.assertEqual(outcomes4["b"].action, "skipped")
        self.assertIn("同一轮检查", outcomes4["b"].reason)
        self.assertEqual(calls4, ["a"])
        self.assertFalse(engine4.is_busy())
        self.assertIsNone(engine4.active_lease())
        self.assertGreater(engine4.get("b").next_run_at, clock4.now())

        # 首个计划因作用域不可用未取得租约时，回退处理后续可执行计划
        root_b = self.base / "root-b"
        root_b.mkdir()
        clock5 = FakeClock(1000.0)
        calls5 = []
        scopes = {self.root: None, root_b: ss.WorkspaceScope(root=root_b)}
        engine5 = self.engine(
            clock=clock5, scope_for=lambda root: scopes.get(Path(root)),
            runner=lambda plan, ctx, scope: (calls5.append(plan.plan_id)
                                             or make_batch(plan, ctx, clock5)))
        engine5.add_plan(ss.new_plan(self.root, ["proj"], "main", plan_id="a",
                                     schedule_kind="interval", interval_minutes=30))
        engine5.add_plan(ss.new_plan(root_b, ["proj"], "main", plan_id="b",
                                     schedule_kind="interval", interval_minutes=30))
        self.enable(engine5, "a", now=1000.0)
        self.enable(engine5, "b", now=1000.0)
        due5 = engine5.get("a").next_run_at
        clock5.set(due5)
        report = engine5.tick(now=due5)
        outcomes5 = {outcome.plan_id: outcome for outcome in report.outcomes}
        self.assertEqual(outcomes5["a"].action, "skipped")
        self.assertIn("作用域", outcomes5["a"].reason)
        self.assertEqual(outcomes5["b"].action, "ran")
        self.assertEqual(calls5, ["b"])

    def test_scope_validator_rejects_stale_workspace_snapshot_before_lease(self):
        clock = FakeClock(1000.0)
        calls = []
        valid = [True]

        def runner(plan, context, scope):
            calls.append(plan.plan_id)
            return make_batch(plan, context, clock)

        engine = ss.ScheduledSyncEngine(
            ss.MemoryPlanStore(), clock=clock, runner=runner,
            scope_for=lambda root: ss.WorkspaceScope(root=self.root),
            scope_validator=lambda: valid[0])
        engine.add_plan(ss.new_plan(self.root, ["proj"], "main", plan_id="stale",
                                    schedule_kind="interval", interval_minutes=30))
        self.enable(engine, "stale", now=1000.0)
        due = engine.get("stale").next_run_at
        clock.set(due)
        valid[0] = False
        report = engine.tick(now=due)
        self.assertEqual(len(report.outcomes), 1)
        outcome = report.outcomes[0]
        self.assertEqual((outcome.action, outcome.started), ("skipped", False))
        self.assertIn("工作区范围", outcome.reason)
        self.assertIn("不排队", outcome.reason)
        self.assertEqual(calls, [])
        plan = engine.get("stale")
        self.assertEqual(plan.generation, 0)
        self.assertEqual(plan.last_slot, f"stale@{int(due)}")
        self.assertEqual(plan.last_skip_at, due)
        self.assertIn("工作区范围", plan.last_skip_reason)
        self.assertGreater(plan.next_run_at, due)
        self.assertFalse(engine.is_busy())
        # 版本恢复后下一槽位正常执行
        valid[0] = True
        next_due = plan.next_run_at
        clock.set(next_due)
        report = engine.tick(now=next_due)
        self.assertEqual(report.outcomes[0].action, "ran")
        self.assertEqual(calls, ["stale"])
        self.assertEqual(engine.get("stale").generation, 1)

    def test_run_now_validates_scope_and_plan_config_before_lease(self):
        clock = FakeClock(1000.0)
        calls = []
        valid = [True]
        holder = {}

        def scope_for(root):
            fn = holder.get("fn")
            return fn(root) if fn is not None else ss.WorkspaceScope(root=self.root)

        def runner(plan, context, scope):
            calls.append(plan.plan_id)
            return make_batch(plan, context, clock)

        store = ss.MemoryPlanStore()
        engine = ss.ScheduledSyncEngine(
            store, clock=clock, runner=runner, scope_for=scope_for,
            scope_validator=lambda: valid[0])
        engine.add_plan(ss.new_plan(self.root, ["proj"], "main", plan_id="p",
                                    schedule_kind="daily", daily_time="09:00"))
        self.enable(engine, "p", now=1000.0)
        before = engine.get("p")
        saves_before = store.save_count

        valid[0] = False
        out = engine.run_now("p", now=1000.0)
        self.assertFalse(out.started)
        self.assertIn("工作区范围", out.reason)
        self.assertEqual(calls, [])
        self.assertEqual(store.save_count, saves_before)
        after = engine.get("p")
        for field_name in ("generation", "last_slot", "next_run_at", "last_skip_reason",
                           "last_skip_at", "last_run_at", "last_trigger", "running_lease",
                           "running_trigger", "running_started_at"):
            self.assertEqual(getattr(after, field_name), getattr(before, field_name), field_name)
        self.assertFalse(engine.is_busy())

        def broken_validator():
            raise RuntimeError("校验器异常")

        engine.scope_validator = broken_validator
        out = engine.run_now("p", now=1000.0)
        self.assertFalse(out.started)
        self.assertIn("工作区范围", out.reason)
        self.assertEqual(calls, [])
        self.assertEqual(store.save_count, saves_before)

        engine.scope_validator = lambda: valid[0]
        valid[0] = True

        def flip_scope(root):
            valid[0] = False
            return ss.WorkspaceScope(root=self.root)

        holder["fn"] = flip_scope
        out = engine.run_now("p", now=1000.0)
        self.assertFalse(out.started)
        self.assertIn("工作区范围", out.reason)
        self.assertEqual(calls, [])
        self.assertEqual(store.save_count, saves_before)
        self.assertEqual(engine.get("p").generation, 0)
        self.assertEqual(engine.get("p").last_slot, "")

        valid[0] = True
        state = {}

        def mutate_config_scope(root):
            engine.set_auto_snapshot("p", True, acknowledged=True)
            state["saves"] = store.save_count
            return ss.WorkspaceScope(root=self.root)

        holder["fn"] = mutate_config_scope
        out = engine.run_now("p", now=1000.0)
        self.assertFalse(out.started)
        self.assertIn("计划配置", out.reason)
        self.assertEqual(calls, [])
        self.assertEqual(store.save_count, state["saves"])
        plan = engine.get("p")
        self.assertTrue(plan.auto_snapshot)
        self.assertEqual(plan.generation, 0)
        self.assertEqual(plan.last_trigger, "")
        self.assertEqual(plan.running_lease, "")
        self.assertEqual(plan.next_run_at, before.next_run_at)

        holder["fn"] = None
        out = engine.run_now("p", now=1000.0)
        self.assertTrue(out.started)
        self.assertEqual(calls, ["p"])
        self.assertEqual(engine.get("p").generation, 1)
        self.assertEqual(engine.get("p").last_trigger, "manual")

    def test_process_due_config_snapshot_mismatch_leaves_slot_for_latest_config(self):
        clock = FakeClock(1000.0)
        calls = []
        holder = {}
        engine = ss.ScheduledSyncEngine(
            ss.MemoryPlanStore(), clock=clock,
            runner=lambda plan, context, scope: (
                calls.append(plan.plan_id) or make_batch(plan, context, clock)),
            scope_for=lambda root: (
                (holder["fn"](root) if holder.get("fn") else ss.WorkspaceScope(root=root))))
        engine.add_plan(ss.new_plan(self.root, ["proj"], "main", plan_id="p",
                                    schedule_kind="daily", daily_time="09:00"))
        self.enable(engine, "p", now=1000.0)
        due = engine.get("p").next_run_at

        def mutate(root):
            engine.set_auto_snapshot("p", True, acknowledged=True)
            return ss.WorkspaceScope(root=self.root)

        holder["fn"] = mutate
        report = engine.tick(now=due)
        self.assertEqual(report.outcomes, ())
        self.assertEqual(calls, [])
        plan = engine.get("p")
        self.assertTrue(plan.auto_snapshot)
        self.assertEqual(plan.generation, 0)
        self.assertEqual(plan.last_slot, "")
        self.assertEqual(plan.next_run_at, due)

        holder["fn"] = None
        report = engine.tick(now=due)
        self.assertEqual(len(report.outcomes), 1)
        self.assertEqual(report.outcomes[0].action, "ran")
        self.assertEqual(calls, ["p"])
        self.assertEqual(engine.get("p").generation, 1)
        self.assertEqual(engine.get("p").last_trigger, "scheduled")

    def test_skip_busy_only_consumes_due_slots_without_executing(self):
        clock = FakeClock(1000.0)
        calls = []
        engine = ss.ScheduledSyncEngine(
            ss.MemoryPlanStore(), clock=clock,
            runner=lambda plan, context, scope: (
                calls.append(plan.plan_id) or make_batch(plan, context, clock)),
            scope_for=lambda root: ss.WorkspaceScope(root=root))
        for plan_id, minutes in (("plan-a", 1), ("plan-b", 2), ("paused", 1)):
            engine.add_plan(ss.new_plan(self.root, ["proj"], "main", plan_id=plan_id,
                                        schedule_kind="interval", interval_minutes=minutes))
            self.enable(engine, plan_id, now=1000.0)
        engine.pause("paused")
        clock.set(1120.0)
        report = engine.tick(1120.0, skip_busy_only=True, busy_plan_id="plan-a")
        self.assertEqual([(o.plan_id, o.action) for o in report.outcomes],
                         [("plan-b", "skipped")])
        outcome = report.outcomes[0]
        self.assertIn("已有计划 plan-a 正在执行", outcome.reason)
        self.assertIn("不排队", outcome.reason)
        self.assertEqual(outcome.due_at, 1120.0)
        self.assertEqual(outcome.slot_id, "plan-b@1120")
        self.assertEqual(outcome.generation, 0)
        self.assertEqual(calls, [])
        plan_b = engine.get("plan-b")
        self.assertEqual(plan_b.generation, 0)
        self.assertEqual(plan_b.last_slot, "plan-b@1120")
        self.assertEqual(plan_b.last_skip_at, 1120.0)
        self.assertIn("已有计划 plan-a 正在执行", plan_b.last_skip_reason)
        self.assertEqual(plan_b.next_run_at, 1240.0)
        self.assertEqual(plan_b.last_trigger, "")
        self.assertEqual(engine.get("plan-a").last_slot, "")
        self.assertTrue(engine.get("paused").paused)
        # 重复 skip-only 无新到期槽位不重复消费
        again = engine.tick(1120.0, skip_busy_only=True, busy_plan_id="plan-a")
        self.assertEqual(again.outcomes, ())
