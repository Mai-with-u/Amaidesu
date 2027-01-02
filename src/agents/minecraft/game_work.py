"""按本次角色现场保存游戏工作。所有变更在 Agent 事件循环上完成，通信交给调用方。"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from src.modules.logging import get_logger
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from src.modules.tools.tasks import TERMINAL_TASK_STATES, TaskRecord
from src.agents.minecraft.maicraft import AWAITING_ANSWER, EXECUTE, GoalRun, MaicraftReply, goal_run_of


logger = get_logger("MinecraftGameWork")
Record = dict[str, Any]


class GameWork:
    """受理前先记意图，随后把事件、查询和直接回复合并到同一目标。"""

    def __init__(self, repo: Any = None) -> None:
        self.repo = repo
        self._dirty = {}
        self._writer = None
        self.error = ""
        self.requests = {}
        self.goals = {}
        self.pending = {}
        self.events = {}
        self.inbox = {}
        self.previous = {}
        self.recovered = []
        self.held = ""
        self.play = ""
        self.identity = {}
        self.views = {}
        self._settled: set[int] = set()
        self.conflicts = {}
        self.retry = {}
        self.take("", "")

    async def restore(self, legacy: Path | None = None) -> None:
        if self.repo is None:
            return
        rows = await self.repo.restore(legacy)
        self.requests = rows.get("request", {})
        self.pending = rows.get("notice", {})
        self.inbox = rows.get("inbox", {})
        self.previous = rows.get("current", {})
        self.conflicts = rows.get("conflict", {})
        self.held = rows.get("control", {}).get("stop", "")

    async def load_visit(self, data: Record, current: Callable[[], bool] = lambda: True) -> bool:
        play = data.get("play_id")
        if not play or play == self.play or self.repo is None:
            return self.visit(data)
        rows = await self.repo.visit(play)
        if not current() or not self.visit(data):
            return False
        self.goals.update(rows.get("goal", {}))
        self.events.update(rows.get("event", {}))
        for data in self.goals.values():
            self.remember_view(data)
            if data.get("state") == "finished":
                self._settled.add(data["goal_id"])
        return True

    def _save(self, kind: str, key: str, value: Any) -> None:
        if self.repo is not None:
            self._dirty[kind, key] = deepcopy(value)
            self._schedule()

    def _schedule(self) -> None:
        # 同一段同步状态变化合为一个事务，工作线程只接触快照。
        if self._writer is None or self._writer.done():
            self._writer = asyncio.create_task(self._persist())

    async def _persist(self) -> None:
        while self._dirty:
            changes, self._dirty = self._dirty, {}
            try:
                await self.repo.save(changes)
            except Exception as exc:
                self._dirty = changes | self._dirty
                self.error = str(exc) or type(exc).__name__
                logger.warning("游戏工作尚未保存", exc=exc)
                return
            self.error = ""

    async def flush(self) -> bool:
        if self._dirty:
            self._schedule()
        if self._writer:
            await asyncio.shield(self._writer)
        return not self.error

    def _scope(self, identity: dict | None = None) -> str:
        identity = identity or self.identity
        return str((identity.get("world"), identity.get("uuid")))

    def checkpoint(self, record: TaskRecord) -> None:
        # 以原单号维护待办。下播只结束执行，主动撤单或明确交付才删除恢复依据。
        scope = self._scope()
        key = "board/" + scope
        entries = self.previous.setdefault(key, {})
        if record.status == "interrupted":
            return
        if record.status in TERMINAL_TASK_STATES:
            entries.pop(record.task_id, None)
            self.close_work(record.task_id)
            self.remove_interrupted(record.task_id)
        else:
            entries[record.task_id] = dict(
                task_id=record.task_id,
                tool=record.tool,
                provider=record.provider,
                initiator=record.initiator,
                snapshot=deepcopy(record.snapshot),
                status=record.status,
            )
        self._save("current", key, entries)

    def board(self) -> list[Record]:
        return list(self.previous.get("board/" + self._scope(), {}).values()) if self.identity else []

    def interrupted_records(self) -> list[Record]:
        """当前角色身份对应的持久化中断委派清单副本；未认出角色或无记录时为空。"""
        interrupted = self.previous.get("interrupted", {})
        if self.identity and interrupted.get("identity") == self.identity and interrupted.get("records"):
            return [dict(item) for item in interrupted["records"] if isinstance(item, dict)]
        return []

    def remove_interrupted(self, task_id: str) -> bool:
        """从持久化的中断委派清单移除指定编号；清单清空时同步删除持久化键。"""
        interrupted = self.previous.get("interrupted")
        if not isinstance(interrupted, dict):
            return False
        records = interrupted.get("records")
        if not isinstance(records, list):
            return False
        remaining = [item for item in records if not (isinstance(item, dict) and item.get("task_id") == task_id)]
        if len(remaining) == len(records):
            return False
        if remaining:
            updated = {**interrupted, "records": remaining}
            self.previous["interrupted"] = updated
            self._save("current", "interrupted", updated)
        else:
            self.previous.pop("interrupted", None)
            self._save("current", "interrupted", None)
        return True

    def clear_delegation(self, task_id: str) -> bool:
        """从待办恢复清单与中断清单同步移除指定委派，并关闭关联工作记录。"""
        removed = False
        scope = self._scope()
        board_key = "board/" + scope
        entries = self.previous.get(board_key)
        if isinstance(entries, dict) and task_id in entries:
            updated_entries = dict(entries)
            updated_entries.pop(task_id, None)
            self.previous[board_key] = updated_entries
            self._save("current", board_key, updated_entries)
            removed = True
        if self.remove_interrupted(task_id):
            removed = True
        work_key = "work/" + scope
        if self.previous.get(work_key, {}).get("work") == task_id:
            self.close_work(task_id)
        return removed

    def close_work(self, work: str) -> None:
        key = "work/" + self._scope()
        if self.previous.get(key, {}).get("work") == work:
            self.previous.pop(key)
            self._save("current", key, None)

    def take(self, work: str, instruction: str) -> None:
        # 搁下再送达仍是同一件事，但不能复用前一次发令权。
        self.work = work or uuid4().hex
        self.execution = uuid4().hex
        self.instruction = instruction
        if instruction:
            self._remember_take()

    def _remember_take(self) -> None:
        record = dict(
            work=self.work,
            execution=self.execution,
            instruction=self.instruction,
            identity=self.identity,
            play=self.play,
        )
        key = "work/" + self._scope()
        self.previous[key] = record
        self._save("current", key, record)
        self._save("execution", self.execution, record)

    def interrupt(self, records: list[Record]) -> None:
        # 下播只结束这一场的执行。保留原话与进度供续播核实，不能自动重放动作。
        self._save("current", "interrupted", {"identity": self.identity, "records": records})
        self.previous["interrupted"] = {"identity": self.identity, "records": records}

    def stop(self, reason: str) -> None:
        self.held = reason
        self._save("control", "stop", reason)

    def visit(self, data: Record) -> bool:
        play = data.get("play_id")
        world = (data.get("world") or {}).get("id")
        player = data.get("uuid")
        if data.get("goal_protocol") != 1 or not (play and world and player):
            return False
        if play == self.play and self.identity != {"world": world, "uuid": player}:
            return False
        if play != self.play:
            if self.play:
                self.take("", "")
            self.views.clear()
            self._settled.clear()
            # 目标号只在本现场解释。重进同一世界的旧记录仅供核对，不能自动认领。
            self.goals = {}
            self.events = {}
            self.recovered = [
                r
                for r in self.requests.values()
                if r["status"] in ("pending", "active") and r["identity"] == {"world": world, "uuid": player}
            ]
            self.retry.clear()
        first = not self.play
        self.play = play
        self.identity = {"world": world, "uuid": player}
        if first:
            # 首次认出现场前已经收到的指令在这里补上归属。
            for kind in ("board", "work"):
                key = kind + "/" + self._scope()
                early = kind + "/" + str((None, None))
                if early in self.previous:
                    self.previous[key] = {**self.previous.get(key, {}), **self.previous.pop(early)}
                    self._save("current", key, self.previous[key])
                    self._save("current", early, None)
            if self.instruction:
                self._remember_take()
        return True

    def claim_finished(self, run: GoalRun) -> bool:
        # 同一现场的终态只能结算一次。后到的详情仍合并进现场事实。
        play = run.data.get("play_id")
        if not play:
            return True
        if play != self.play or run.goal_id in self._settled:
            return False
        self._settled.add(run.goal_id)
        return True

    def retire_decision(self, gid: int) -> None:
        # 同一现场的死亡决策编号只发一次。保留已了结的编号，防止在途的旧查询把问题挂回来。
        if gid < 0:
            self.views.pop(gid, None)
            self._settled.add(gid)

    def open_decisions(self) -> set[int]:
        return {gid for gid in self.views if gid < 0}

    def reconcile_decisions(self, data: Record, before: set[int]) -> None:
        # 只核对发查询前已知的决策。新问题可能在列表返回前到达，普通目标还要等详情结算。
        if data.get("play_id") == self.play and isinstance(data.get("goals"), list):
            seen = {row.get("goal_id") for row in data["goals"] if isinstance(row, dict)}
            for gid in before - seen:
                self.retire_decision(gid)

    def remember_view(self, data: Record) -> None:
        # 列表只用来绑定模型见过的修订，摘要不能替代完整结果。
        for item in data.get("goals", [data]):
            if item.get("play_id") == self.play and item.get("revision") and item.get("goal_id"):
                gid = item["goal_id"]
                if gid < 0:
                    if item.get("state") == "finished":
                        self.retire_decision(gid)
                    if gid in self._settled:
                        continue
                before = self.views.get(gid, {})
                if item["revision"] >= before.get("revision", 0):
                    same = before if item["revision"] == before.get("revision") else {}
                    view = {
                        k: item[k]
                        for k in ("goal_id", "revision", "state", "question", "ability", "stopping_for")
                        if k in item
                    }
                    self.views[gid] = {**same, **view}

    def decision(self) -> dict[int, Record]:
        # 每轮拿一份只读的现场依据。后台只替换条目，不能把旧回答移到下一问。
        return {
            gid: item
            for gid, item in self.views.items()
            if item.get("state") != "finished" and (gid > 0 or item.get("state") == AWAITING_ANSWER)
        }

    def start(
        self,
        name: str,
        args: Record,
        *,
        purpose: str,
        round_id: str,
        call_id: str,
        source: str = "minecraft-react",
        decision: dict[int, Record] | None = None,
    ) -> Record:
        key = uuid4().hex
        wire = {
            k: v
            for k, v in args.items()
            if k not in ("owner_key", "target_key", "request_key", "work_role", "photo_for")
        }
        if wire.get("play_id", self.play) != self.play:
            raise ValueError("角色已换现场，请重新查看目标")
        wire.update(request_key=key, play_id=self.play)
        operation = "execute" if name == EXECUTE else args.get("operation")
        goal = args["goal"] if isinstance(args.get("goal"), dict) else {}
        gid = args.get("goal_id")
        if operation != "execute":
            if operation not in ("pause", "resume", "answer", "cancel"):
                raise ValueError("核实与撤回由宿主按原请求处理")
            # 模型思考期间可能已经自动复活。拒绝这一次过期回答，下一轮直接看新现场。
            if operation == "answer" and isinstance(gid, int) and gid < 0 and gid in self._settled:
                raise ValueError("这次死亡恢复已结束，无需再回答")
            view = (decision or {}).get(gid, {})
            revision = args.get("revision", view.get("revision"))
            if decision is not None and (
                revision != view.get("revision") or (operation == "answer" and not view.get("question"))
            ):
                raise ValueError("请按本轮看见的问题和修订操作")
            if revision is None:
                raise ValueError("请先查看该目标及其当前问题，再决定怎样控制")
            wire["revision"] = revision
            owner = self.owner(gid)
            if owner:
                wire["owner_key"] = owner["key"]
        replacement = args.get("replace")
        if isinstance(replacement, dict):
            expected = (decision or {}).get(replacement.get("goal_id"), {}).get("revision")
            revision = replacement.get("revision", expected)
            if not revision or (decision is not None and revision != expected):
                raise ValueError("请先查看要替换的主目标")
            wire["replace"] = {**replacement, "revision": revision}
        record = dict(
            key=key,
            play=self.play,
            identity=self.identity,
            work=self.work if source != "minecraft-host" else key,
            execution=self.execution,
            instruction=self.instruction if source != "minecraft-host" else "",
            round=round_id,
            call=call_id,
            operation=operation,
            source=source,
            role=purpose,
            # 委托关系留在宿主的目标记录中，异步完成和重新查询共用它。
            photo_for=args.get("photo_for"),
            arguments=wire,
            label=goal.get("purpose") or goal.get("ability") or operation,
            status="pending",
            goal_id=gid,
            withdraw="",
        )
        self._save("request", key, record)
        self.requests[key] = record
        return record

    def photo_for(self, gid: int) -> int | None:
        """完成时执行权已释放，按原始拍摄请求取用途，恢复或查询不改变归属。"""
        for record in reversed(self.requests.values()):
            if record["play"] == self.play and record["goal_id"] == gid and record["operation"] == "execute":
                return record.get("photo_for")
        return None

    def owner(self, gid: int) -> Record | None:
        return next(
            (
                r
                for r in reversed(self.requests.values())
                if r["play"] == self.play
                and r["goal_id"] == gid
                and r["operation"] in ("execute", "resume")
                and r["status"] == "active"
            ),
            None,
        )

    def belongs(self, gid: int, *, include_interaction: bool = False) -> bool:
        for r in reversed(self.requests.values()):
            if r["play"] == self.play and r["goal_id"] == gid and r["operation"] in ("execute", "resume"):
                return (
                    r["status"] != "transferred"
                    and not r["withdraw"]
                    and r["work"] == self.work
                    and r["execution"] == self.execution
                    and (include_interaction or r["role"] != "interaction")
                )
        return True

    def selected(self, work: str | None = None) -> list[Record]:
        return [
            r
            for r in self.requests.values()
            if r["play"] == self.play and r["status"] in ("pending", "active") and (work is None or work == r["work"])
        ]

    def retract(self, records: list[Record]) -> None:
        # 急停和换活不会因为进程在撤回中途退出而丢失。
        for r in records:
            if not r["withdraw"]:
                r["confirmed"] = False
                r["withdraw"] = uuid4().hex
            self._save("request", r["key"], r)

    def _status(self, r: Record, status: str) -> None:
        r["status"] = status
        self._save("request", r["key"], r)

    def settle(self, r: Record, reply: MaicraftReply, *, direct: bool = False) -> GoalRun | None:
        """没有可信答复时保留核实义务，迟到的受理答复只能补充已知事实。"""
        if not reply.ok:
            if (
                direct
                and r["status"] == "pending"
                and reply.error_code
                and reply.error_code
                not in {"no_reply", "internal_error", "busy", "too_large", "not_connected", "timeout"}
            ):
                self._status(r, "rejected")
            return None
        data = {k: v for k, v in reply.data.items() if k not in ("disposition", "repeated")}
        if data.get("play_id", r["play"]) != r["play"]:
            return None
        data.pop("affected_goal", None)
        for field in ("affected_goal_id", "reason"):
            if field in data:
                r[field] = data.pop(field)
        self._save("request", r["key"], r)
        disposition = reply.data.get("disposition", "accepted")
        if disposition == "unknown":
            return None
        run = goal_run_of(data)
        if disposition in ("withdrawn", "rejected", "expired", "transferred"):
            if run:
                r["goal_id"] = run.goal_id
            self._status(r, disposition)
            if disposition == "transferred" and run:
                return self._merge(run.data, r["play"], notify=True)
            return None
        if run is None:
            if direct and data and "goal_id" not in data:
                self._status(r, "finished")
            return None
        r["goal_id"] = run.goal_id
        if r["status"] == "pending":
            if r["operation"] in ("execute", "resume"):
                old = self.owner(run.goal_id) if self.play == r["play"] else None
                known = self.goals.get(f"{r['play']}/{run.goal_id}", {})
                if old and old is not r and known.get("revision", 0) > data.get("revision", 0):
                    self._status(r, "transferred")
                    return None
                if old and old is not r:
                    self._status(old, "transferred")
                self._status(r, "active")
            else:
                self._status(r, "finished")
        if r["status"] == "active" and self.goals.get(f"{r['play']}/{run.goal_id}", {}).get("state") == "finished":
            self._status(r, "finished")
        return self._merge(data, r["play"], notify=r.get("source") != "minecraft-host")

    def merge(self, data: Record) -> GoalRun | None:
        if data.get("play_id", self.play) != self.play:
            return None
        return self._merge(data, self.play, notify=True)

    def _merge(self, data: Record, play: str, *, notify: bool) -> GoalRun | None:
        run = goal_run_of(data)
        if not run:
            return None
        data = run.data
        gid = data["goal_id"]
        ref = f"{play}/{gid}"
        old = self.goals.get(ref, {})
        if play == self.play and data.get("state") == "finished" and "self_brief" not in data:
            brief = self.brief(gid)
            if brief:
                data = {**data, "self_brief": brief}
        revision = data.get("revision", 0)
        if old.get("revision", 0) > revision or (old.get("state") == "finished" and data.get("state") != "finished"):
            return None
        if old and revision and old.get("revision") == revision:
            if old.get("state") != data.get("state") or (
                old.get("result", {}).get("status")
                and data.get("result", {}).get("status")
                and old["result"]["status"] != data["result"]["status"]
            ):
                # 状态矛盾时保留两份依据，交回核实循环，不能在事务回滚时丢掉证据。
                self.conflicts[ref] = [old, data]
                self._save("conflict", ref, [old, data])
                return None
            data = {**old, **data}
            if old.get("result") and data.get("result"):
                data["result"] = {**old["result"], **data["result"]}
        if ref in self.conflicts and revision > old.get("revision", 0):
            self.conflicts.pop(ref)
            self._save("conflict", ref, None)
        if data == old:
            return None
        self.remember_view(data)
        self.goals[ref] = data
        self._save("goal", ref, data)
        if data.get("state") == "finished":
            for item in self.requests.values():
                if item["play"] == play and item["goal_id"] == gid and item["status"] == "active":
                    self._status(item, "finished")
        if old.get("state") == "finished":
            # 补全同一条尚未消费的结果，旧推理只能确认它实际读到的版本。
            key = f"{ref}/{old.get('revision', 0)}/finished"
            if key in self.pending:
                self._notice(key, data)
            return None
        if (
            revision
            and old.get("revision") == revision
            and all(old.get(k) == data.get(k) for k in ("state", "question", "stopping_for"))
        ):
            return None
        if notify and data.get("state") in ("finished", "paused", "awaiting_answer"):
            # 同一编号能多次发问或暂停。每个修订独立等待实际消费，后一次变化不能删掉前一次事实。
            self._notice(self.notice_key(data), data)
        return goal_run_of(data)

    @staticmethod
    def notice_key(data: Record) -> str:
        return f"{data.get('play_id')}/{data['goal_id']}/{data.get('revision', 0)}/{data['state']}"

    def _notice(self, key: str, data: Record) -> None:
        self.pending[key] = data
        self._save("notice", key, data)

    def body_notice(self, event: Record, message: str, *, idle: bool) -> str:
        if not self.play or event.get("play_id") != self.play or "cursor" not in event:
            return ""
        key = f"{self.play}/body/{event.get('stream_id')}/{event['cursor']}/{event['kind']}"
        self._notice(key, dict(play_id=self.play, kind=event["kind"], message=message, idle=idle))
        return key

    def notices(self) -> dict[str, Record]:
        return {key: value for key, value in self.pending.items() if value.get("play_id") == self.play}

    def acknowledge(self, notices: dict[str, Record]) -> None:
        for key, value in notices.items():
            if self.pending.get(key) == value:
                self._save("notice", key, None)
                self.pending.pop(key)

    def event(self, stream: str | None, event: Record, *, observe_only: bool = False) -> str | None:
        if not event.get("play_id") or "cursor" not in event:
            return ""
        key = f"{event['play_id']}/{stream}/{event['cursor']}"
        if key in self.events:
            return key if key in self.inbox else None
        self._save("event", key, event)
        self.events[key] = event
        # 结束事件可能晚于按键核实。补入当时的角色状态，不能再次触发物品或公屏结算。
        if event.get("kind") == "finished" and event.get("self_brief"):
            ref = f"{event['play_id']}/{event.get('goal_id')}"
            goal = self.goals.get(ref)
            if goal and goal.get("state") == "finished":
                self._merge({**goal, "self_brief": event["self_brief"]}, event["play_id"], notify=False)
        if not observe_only:
            self.inbox[key] = event
            self._save("inbox", key, event)
        return key

    def page(self, stream: str | None, cursor: int) -> None:
        if self.play:
            self._save("current", "cursor/" + self.play, dict(stream=stream, cursor=cursor))

    def processed(self, key: str) -> None:
        if self.inbox.pop(key, None) is not None:
            self._save("inbox", key, None)

    def brief(self, gid: int) -> str:
        return next(
            (
                e["self_brief"]
                for e in reversed(self.events.values())
                if e.get("play_id") == self.play and e.get("goal_id") == gid and e.get("self_brief")
            ),
            "",
        )

    def snapshot(self) -> Record:
        """面板与模型看到同一份执行事实，不展示通信键和旧角色的原话。"""
        view: Record = {}
        previous = self.previous.get("work/" + self._scope(), self.previous.get("work", {}))
        if self.identity and previous.get("identity") == self.identity and previous.get("execution") != self.execution:
            view["previous_work"] = {
                "work": previous.get("work"),
                "instruction": previous.get("instruction"),
                "state": "执行中断，先核实现场，等待重新接手",
            }
        interrupted_records = self.interrupted_records()
        if interrupted_records:
            view["interrupted"] = interrupted_records
        if self.error:
            view["storage"] = "记录尚未保存，操作仍待核实"
        if self.held:
            view["operator_stop"] = self.held
        for r in self.selected():
            goal = self.goals.get(f"{self.play}/{r['goal_id']}", {})
            item = {"action": r["label"], "goal_id": r["goal_id"], "state": goal.get("state", "待核实")}
            if r["withdraw"]:
                item["stop"] = goal.get("stopping_for") or "待核实"
            if r["execution"] != self.execution:
                item["previous_instruction"] = r["instruction"]
            view.setdefault("interactions" if r["role"] == "interaction" else "actions", []).append(item)
        for r in self.recovered:
            if r["play"] != self.play and r["identity"] == self.identity:
                view.setdefault("previous_visit", []).append(
                    {
                        "instruction": r["instruction"],
                        "action": r["label"],
                        "state": "上次离开时未确认，请查看存盘和当前现场",
                    }
                )
        return view
