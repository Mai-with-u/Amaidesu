"""模型、图纸和公屏共用的游戏请求入口。只有发起时的执行还能继续发令。"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from collections.abc import Awaitable
from typing import Any

from src.agents.minecraft.game_work import Record
from src.agents.minecraft.config import MINECRAFT_PROFILE
from src.agents.minecraft.maicraft import EXECUTE, GOAL, GoalRun, MaicraftReply, reply_of
from src.agents.minecraft.stop_receipt import GoalStopOutcome
from src.modules.tools.models import ToolInvocation

# 子协程继承调用时的身份，旧的图纸生成和公屏分片不会取得下一轮权限。
issuing = ContextVar("minecraft_issuing", default=None)


def refused(message: str) -> MaicraftReply:
    return MaicraftReply(
        ok=False, error_message=message, raw={"ok": False, "error": {"code": "not_sent", "message": message}}
    )


class ActionMixin:
    """发令权与请求核实分开，停手之后仍能收到最终变化。"""

    def _wait_owner(self, run: GoalRun) -> str:
        # 已交付或别件的互动仍有自己的到点通知，不阻塞眼前工作。
        return self._work.work if self._work.belongs(run.goal_id) else ""

    def _waiting_for(self) -> tuple[list[int], list, list, list[int]]:
        pending = [gid for gid in self._goals.tracked_ids() if self._work.belongs(gid)]
        actionable = [gid for gid in self._goal_records.actionable_goal_ids() if gid in pending]
        if actionable:
            return [], [], [], actionable
        return (
            pending,
            self._furnace_waits.waiting(self._work.work),
            self._wait_progress.active_timers(self._work.work),
            [],
        )

    async def _read_visit(self) -> Record | None:
        # 并发重连只接纳最新读取，防止旧现场晚到后切回旧角色。
        self._visit_seq += 1
        seq = self._visit_seq
        before = self._work.open_decisions()
        reply = await self._call_maicraft(GOAL, {"operation": "list"})
        if seq != self._visit_seq:
            return None
        if not reply.ok:
            self._visit_ready = False
            return None
        previous = self._work.play
        identity = self._work.identity
        ready = await self._work.load_visit(reply.data, lambda: seq == self._visit_seq)
        if seq != self._visit_seq:
            return None
        self._visit_ready = ready
        if not self._visit_ready:
            return None
        if previous == self._work.play:
            self._work.reconcile_decisions(reply.data, before)
        if previous and previous != self._work.play:
            self._release_epoch += 1
            self._drawing_builder.cancel()
            self._goals.clear()
            self._goal_records.leave_visit()
            self._wait_progress.reset()
            self._furnace_waits.forget_world()
            if identity != self._work.identity:
                # 同一世界换角色也要交回工作，不能把上一人的交付依据带入下一轮。
                self._delegations.suspend()
                self._task_instructions.clear()
                self._mc_state.clear_todos_for_new_task()
                self._recent_tool_receipts.clear()
                self._known_places_mutating_goals.clear()
                self._last_self_coords = None
                self._last_position = None
                self._last_task_instruction_task_id = None
                self._pending_handover_summary = ""
                self._set_open_question("")
                # 新角色不继承另一人的原始委派或未闭合的工具组。
                self._messages[:] = [self._system_message()]
                self._recent_history.clear()
                self._history_archive.clear()
                self._prefix_guard.expect_rewrite("切换角色，重新读取目标")
                self._recent_evidence.clear()
                self._short_term_memory.clear_session()
                self._wake_queue.clear()
                self._task_run_state.finished = True
            self._seen_sequence_chat_goals.clear()
            self._inject_wakeup_message("[系统] 角色已重新进入世界，先看现场。存盘目标需要明确恢复。")
        if previous != self._work.play and self._live_active:
            self._delegations.restore(self._work.board())
        self._check_due.set()
        return reply.data

    async def _submit_action(
        self, name: str, args: Record, *, round_id: str = "", source: str = "minecraft-react", role: str | None = None
    ) -> MaicraftReply:
        work = self._work
        origin = issuing.get()
        epoch, execution, call_id = origin[:3] if origin else (self._release_epoch, work.execution, "")
        role = role or ("interaction" if self._interaction_only else args.get("work_role", "work"))
        if not self._live_active:
            return refused("已经收工，未执行")
        if (not work.play or not self._visit_ready) and not await self._read_visit():
            return refused("没有确认角色身份或目标协议，请检查连接并升级 MaiCraftMod。仍能观察和交流。")
        if epoch != self._release_epoch or execution != work.execution:
            return refused("本次执行已交接，未发出")
        if work.held and not (name == EXECUTE and self._public_speech(args)):
            return refused(f"操作员叫停了动作，等明确继续。{work.held}")
        if (
            name == EXECUTE
            and not self._public_speech(args)
            and any(
                r["status"] == "pending"
                and r["role"] != "interaction"
                and (
                    r["withdraw"]
                    or r["arguments"].get("goal") == args.get("goal")
                    or r["arguments"].get("plan_id")
                    and r["arguments"].get("plan_id") == args.get("plan_id")
                )
                for r in work.selected()
            )
        ):
            return refused("此前操作的受理情况尚未核实，先查看现场，不能重复动手")
        try:
            record = work.start(
                name,
                args,
                purpose=role,
                round_id=round_id,
                call_id=call_id,
                source=source,
                decision=origin[3] if origin else None,
            )
        except ValueError as exc:
            return refused(str(exc))
        key = record["key"]
        self._sending.add(key)
        try:
            # 下达必须先登记。写盘期间也能被叫停，回到事件循环后复核本次发令权。
            if (
                not await work.flush()
                or epoch != self._release_epoch
                or execution != work.execution
                or record["withdraw"]
            ):
                work._status(record, "rejected")
                return refused("登记失败或本次执行已交接，未发出")
            if source == "minecraft-host":
                reply = await self._call_maicraft(name, record["arguments"])
            else:
                result = await self._tool_registry.invoke(
                    ToolInvocation(
                        tool_name=name,
                        arguments=record["arguments"],
                        source=source,
                        round_id=round_id,
                        caller_profile=MINECRAFT_PROFILE,
                        invoking_agent="minecraft",
                    )
                )
                reply = reply_of(result)
            run = await self._accept_reply(record, reply, direct=True)
            if epoch != self._release_epoch or execution != work.execution or record["play"] != work.play:
                return refused("执行已结束，实际效果已留给原工作核实")
            # 旧版在自动复活后查不到原编号。只消费明确失效的回答，连接失败仍可再核实。
            gid = args.get("goal_id")
            if args.get("operation") == "answer" and reply.error_code == "unknown_id" and isinstance(gid, int):
                work.retire_decision(gid)
            if not reply.ok and reply.error_code == "main_goal_conflict":
                await self._read_visit()
            if reply.ok:
                work.remember_view(reply.data)
                if (
                    run
                    and not run.finished
                    and any(
                        e.get("goal_id") == run.goal_id
                        and e.get("play_id") == work.play
                        and e.get("kind") in ("finished", "asked", "paused")
                        for e in work.events.values()
                    )
                ):
                    # 提前事件已经登记，主动取回最新目标供本次回执吸收。
                    fresh = await self._call_maicraft(
                        GOAL, {"operation": "get", "goal_id": run.goal_id, "play_id": work.play}
                    )
                    if fresh.ok and fresh.data.get("goal_id") == run.goal_id:
                        await self._accept_reply(record, fresh, direct=True)
                        if execution != work.execution or epoch != self._release_epoch:
                            return refused("执行已交接，核实结果已留给原工作")
                        work.remember_view(fresh.data)
                if reply.data.get("goal_id"):
                    latest = work.goals.get(f"{work.play}/{reply.data['goal_id']}")
                    if latest and latest != reply.data:
                        reply.data = {
                            **latest,
                            **{
                                k: v
                                for k, v in reply.data.items()
                                if k in ("affected_goal", "affected_goal_id", "repeated")
                            },
                        }
                        reply.raw = {**reply.raw, "data": reply.data}
            return reply
        finally:
            self._sending.discard(key)
            if record["status"] in ("active", "pending"):
                work.retry.setdefault(key, (self._clock() + 1, 0))
            self._check_due.set()

    @staticmethod
    def _public_speech(args: Record) -> bool:
        # 只允许已经独立提交的普通公屏交流，命令、序列和实体交互仍需发令权。
        goal = args["goal"] if isinstance(args.get("goal"), dict) else {}
        message = (goal.get("parameters") or {}).get("message", "")
        return (
            goal.get("ability") in ("chat", "maicraft:chat")
            and not goal.get("target")
            and isinstance(message, str)
            and message.strip()
            and not message.lstrip().startswith("/")
        )

    async def _query_game_task(self, name: str, args: Record) -> MaicraftReply:
        play = args.get("play_id")
        data = self._work.goals.get(f"{play}/{args['goal_id']}")
        if not play or play != self._work.play or not data:
            return refused("没有这个现场的目标记录")
        return MaicraftReply(ok=True, data=data)

    async def _accept_reply(self, record: Record, reply: MaicraftReply, *, direct: bool = False) -> GoalRun | None:
        # 替换、拒绝和按键复查都可能同时带回原目标。先记录两边事实，再通知原目标的观察者。
        work = self._work
        run = work.settle(record, reply, direct=direct)
        if direct and run and record["execution"] == work.execution and not record["withdraw"]:
            self._notice_queued(run)
        affected = reply.data.get("affected_goal") if reply.ok else None
        if (
            isinstance(affected, dict)
            and record["play"] == work.play
            and reply.data.get("play_id", work.play) == work.play
            and affected.get("play_id") == work.play
            and affected.get("goal_id") == reply.data.get("affected_goal_id")
        ):
            change = work.merge(affected)
            if change and self._goals.tracking(change.goal_id):
                if change.finished:
                    self._goals.untrack(change.goal_id)
                await self._on_goal_changed(change, False, work.brief(change.goal_id))
        return run

    async def _recheck(self, r: Record) -> MaicraftReply:
        args = {"operation": "request", "play_id": r["play"], "target_key": r["key"]}
        if r["withdraw"] and not r.get("confirmed"):
            args.update(operation="withdraw", request_key=r["withdraw"])
        reply = await asyncio.wait_for(self._call_maicraft(GOAL, args), self._cancel_goal_timeout_s)
        if args["operation"] == "withdraw" and reply.ok and reply.data.get("disposition") not in (None, "unknown"):
            r["confirmed"] = True
        run = await self._accept_reply(r, reply)
        if not reply.ok and reply.error_code == "main_goal_conflict":
            self._visit_ready = False
        if self._work.play == r["play"] and r["goal_id"] and r["status"] in ("expired", "transferred") and not run:
            gid = r["goal_id"]
            if self._work.owner(gid) is None and self._goals.tracking(gid):
                self._goals.untrack(gid)
                self._goal_records.forget(gid)
                self._inject_wakeup_message(f"[系统] 目标 {gid} 已交接或详情已回收，请重新查看现场。")
        if run and self._work.play == r["play"]:
            if run.finished:
                self._goals.untrack(run.goal_id)
            if r["status"] == "transferred" and not self._work.owner(run.goal_id):
                self._goals.untrack(run.goal_id)
                self._goal_records.forget(run.goal_id)
                self._goal_records.update_task_records(run)
            elif r.get("source") == "minecraft-host":
                # 主播直发的公屏由独立确认流程与核实循环共同观察，不能变成游戏模型的新任务。
                if run.finished:
                    await self._publish_streamer_chat(run)
            elif r["execution"] != self._work.execution or r["withdraw"]:
                self._goal_records.update_task_records(run)
                if run.finished and r["withdraw"] and args["operation"] == "request":
                    await self._emit_stop_receipt(f"{r['label']}已结束，实际结果：{run.summary or run.result_status}")
                if run.finished:
                    self._goal_records.forget(run.goal_id)
            elif not self._goals.tracking(run.goal_id) and not run.finished:
                self._track_goal(run)
            else:
                await self._on_goal_changed(run, False, self._work.brief(run.goal_id))
            if r.get("source") == "minecraft-host":
                self._work.acknowledge({k: v for k, v in self._work.notices().items() if v == run.data})
        return reply

    async def _verification_loop(self) -> None:
        # 按各请求的截止时间唤醒。事件长轮询、某一笔慢查询和运营急停各走自己的通道。
        while self._running:
            self._check_due.clear()
            delay = None
            if self._visit_ready:
                await self._reconcile_actions()
                due = [
                    self._work.retry.get(r["key"], (0, 0))[0]
                    for r in self._work.selected()
                    if r["key"] not in self._checks and r["key"] not in self._sending
                ]
                if due and min(due) != float("inf") and len(self._checks) < 4:
                    delay = max(0, min(due) - self._clock())
            try:
                await asyncio.wait_for(self._check_due.wait(), delay)
            except TimeoutError:
                pass

    async def _verify_one(self, r: Record, attempt: int) -> None:
        key = r["key"]
        unreachable = False
        try:
            reply = await self._recheck(r)
            unreachable = not reply.ok or reply.data.get("disposition") == "unknown"
        except Exception as exc:
            unreachable = True
            self._logger.warning(f"游戏动作仍待核实：{exc}")
        finally:
            if r["status"] in ("active", "pending") and self._work.play == r["play"]:
                # 未能取得任何事实时，等重连或主动查看再核实。仍有进展的目标继续独立轮询。
                failures = attempt + 1 if unreachable else 0
                if failures >= 6:
                    self._work.retry[key] = (float("inf"), failures)
                    self._inject_wakeup_message(
                        f"[系统] {r['label']}结果未知，重连或查看现场后再核实，不能认定已完成或已停止。"
                    )
                else:
                    self._work.retry[key] = (self._clock() + (2**attempt if unreachable else 5), failures)
            else:
                self._work.retry.pop(key, None)
            self._checks.pop(key, None)
            self._check_due.set()

    async def _reconcile_actions(self) -> None:
        work = self._work
        for r in work.selected():
            if len(self._checks) >= 4:
                break
            key = r["key"]
            due, attempt = work.retry.get(key, (0, 0))
            if key in self._checks or key in self._sending or due > self._clock():
                continue
            self._checks[key] = asyncio.create_task(self._verify_one(r, attempt))
        for ref, (_, conflict) in list(work.conflicts.items()):
            if conflict.get("play_id") == work.play and ref not in work.retry:
                work.retry[ref] = (float("inf"), 0)
                self._background_cleanup(self._goals.refresh(conflict["goal_id"]))
        self._queue_unread()

    def _notice_queued(self, run: GoalRun) -> None:
        # 同步工具回执和事件回调都已经安排本轮阅读。只有交接或重启后才需要补唤醒。
        key = self._work.notice_key(run.data)
        if key in self._work.pending:
            self._notified[key] = self._release_epoch

    def _queue_unread(self) -> None:
        # 内存只负责唤醒，通知保留到包含它的推理请求成功返回。交接清队列后仍能重新提示。
        if not self._live_active:
            return
        notices = self._work.notices()
        unread = [key for key in notices if self._notified.get(key) != self._release_epoch]
        if unread:
            wake = self._wake_even_idle if any(notices[k].get("idle") for k in unread) else self._inject_wakeup_message
            wake(f"[游戏核实] 有 {len(unread)} 条现场变化，按当前修订判断，交接后的变化不计入原工作。")
            self._notified = {key: self._release_epoch for key in notices}

    async def _withdraw_actions(self, work_id: str | None = None) -> GoalStopOutcome:
        return await self._withdraw(self._retire(work_id))

    def _retire(self, work_id: str | None) -> list[Record]:
        # 在交接决定内截取原请求，后台运行时即使同件重新送达也不扩大撤回范围。
        records = self._work.selected(work_id)
        self._work.retract(records)
        return records

    def _background_cleanup(self, operation: Awaitable[Any]) -> None:
        async def run() -> None:
            try:
                await operation
            except Exception as exc:
                self._logger.warning(f"交接收尾仍待核实：{exc}")

        task = asyncio.create_task(run())
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_tasks.discard)

    async def _withdraw(self, records: list[Record]) -> GoalStopOutcome:
        outcome = GoalStopOutcome()

        async def withdraw(record: Record) -> None:
            label = record["label"]
            try:
                reply = await self._recheck(record)
            except Exception as exc:
                self._logger.warning(f"撤回{label}仍待核实：{exc}")
                outcome.not_stopped.append(label)
                return
            facts = reply.data
            if facts.get("stop_unconfirmed"):
                outcome.not_stopped.append(label)
            elif record["status"] in ("withdrawn", "rejected") or (
                facts.get("state") == "finished" and facts.get("result", {}).get("status") == "cancelled"
            ):
                outcome.stopped.append(label)
            elif facts.get("state") == "finished":
                outcome.completed.append(label)
            elif facts.get("stopping_for"):
                outcome.stopping.append(label)
            else:
                outcome.not_stopped.append(label)

        await asyncio.gather(*(withdraw(r) for r in records))
        return outcome

    async def resume_actions(self) -> bool:
        if not self._work.held:
            return False
        self._release_epoch += 1
        self._work.stop("")
        self._work.take(self._work.work, self._work.instruction)
        self._wake_even_idle("[系统] 操作员明确允许继续，请先查看现场和未确认变化，再决定下一步。")
        return True
