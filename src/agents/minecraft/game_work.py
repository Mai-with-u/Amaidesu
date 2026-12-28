"""按本次角色现场保存游戏工作。所有变更在 Agent 事件循环上完成，通信交给调用方。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any
from uuid import uuid4

from src.agents.minecraft.maicraft import EXECUTE, GoalRun, MaicraftReply, goal_run_of


Record = dict[str, Any]


class GameWork:
    """受理前先记意图，随后把事件、查询和直接回复合并到同一目标。"""

    def __init__(self, path: Path | None = None) -> None:
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path) if path else ":memory:")
        self.db.execute("CREATE TABLE IF NOT EXISTS game_work (kind TEXT, id TEXT, value TEXT, PRIMARY KEY(kind,id))")
        # 进程重启时只装入仍有核实义务的操作，历史大回包留在磁盘按现场取。
        self.requests = {
            key: json.loads(value)
            for key, value in self.db.execute(
                "SELECT id,value FROM game_work WHERE kind='request' AND json_extract(value,'$.status') IN ('active','pending')"
            )
        }
        self.goals: dict[str, Record] = {}
        self.pending = self._read("notice")
        self.events: dict[str, Record] = {}
        self.previous = self._read("current")
        self.recovered: list[Record] = []
        self.held = self._read("control").get("stop", "")
        self.play = ""
        self.identity = {}
        self.work = ""
        self.execution = ""
        self.instruction = ""
        self.views: dict[int, Record] = {}
        self.conflicts = self._read("conflict")
        self.retry = {}
        self.take("", "")

    def _read(self, kind: str) -> Record:
        return {
            key: json.loads(value)
            for key, value in self.db.execute("SELECT id,value FROM game_work WHERE kind=?", (kind,))
        }

    def _save(self, kind: str, key: str, value: Any) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO game_work VALUES (?,?,?)", (kind, key, json.dumps(value, ensure_ascii=False))
        )

    def take(self, work: str, instruction: str) -> None:
        # 搁下再送达仍是同一件事，但不能复用前一次发令权。
        self.work = work or uuid4().hex
        self.execution = uuid4().hex
        self.instruction = instruction
        if instruction:
            with self.db:
                self._save(
                    "current",
                    "work",
                    dict(
                        work=self.work,
                        execution=self.execution,
                        instruction=instruction,
                        identity=self.identity,
                        play=self.play,
                    ),
                )

    def interrupt(self, records: list[Record]) -> None:
        # 下播只结束这一场的执行。保留原话与进度供续播核实，不能自动重放动作。
        with self.db:
            self._save("current", "interrupted", {"identity": self.identity, "records": records})
        self.previous["interrupted"] = {"identity": self.identity, "records": records}

    def stop(self, reason: str) -> None:
        self.held = reason
        with self.db:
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
            self.views.clear()
            # 目标号只在本现场解释。重进同一世界的旧记录仅供核对，不能自动认领。
            self.goals = {
                key: json.loads(value)
                for key, value in self.db.execute(
                    "SELECT id,value FROM game_work WHERE kind='goal' AND id LIKE ?", (play + "/%",)
                )
            }
            self.events = {
                key: json.loads(value)
                for key, value in self.db.execute(
                    "SELECT id,value FROM game_work WHERE kind='event' AND json_extract(value,'$.play_id')=?", (play,)
                )
            }
            self.recovered = [
                json.loads(value)
                for (value,) in self.db.execute(
                    "SELECT value FROM game_work WHERE kind='request' AND json_extract(value,'$.identity.world')=? "
                    "AND json_extract(value,'$.identity.uuid')=? AND json_extract(value,'$.status') IN ('pending','active')",
                    (world, player),
                )
            ]
            self.retry.clear()
        self.play = play
        self.identity = {"world": world, "uuid": player}
        return True

    def remember_view(self, data: Record) -> None:
        # 列表只用来绑定模型见过的修订，摘要不能替代完整结果。
        for item in data.get("goals", [data]):
            if item.get("play_id") == self.play and item.get("revision") and item.get("goal_id"):
                gid = item["goal_id"]
                if item["revision"] >= self.views.get(gid, {}).get("revision", 0):
                    self.views[gid] = {
                        k: item[k]
                        for k in ("goal_id", "revision", "state", "question", "ability", "stopping_for")
                        if k in item
                    }

    def decision(self) -> dict[int, Record]:
        # 每轮拿一份只读的现场依据。后台只替换条目，不能把旧回答移到下一问。
        return {gid: item for gid, item in self.views.items() if item.get("state") != "finished"}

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
        wire = {k: v for k, v in args.items() if k not in ("owner_key", "target_key", "request_key", "work_role")}
        if wire.get("play_id", self.play) != self.play:
            raise ValueError("角色已换现场，请重新查看目标")
        wire.update(request_key=key, play_id=self.play)
        operation = "execute" if name == EXECUTE else args.get("operation")
        goal = args["goal"] if isinstance(args.get("goal"), dict) else {}
        gid = args.get("goal_id")
        if operation != "execute":
            if operation not in ("pause", "resume", "answer", "cancel"):
                raise ValueError("核实与撤回由宿主按原请求处理")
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
            arguments=wire,
            label=goal.get("purpose") or goal.get("ability") or operation,
            status="pending",
            goal_id=gid,
            withdraw="",
        )
        with self.db:
            self._save("request", key, record)
        self.requests[key] = record
        return record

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
                    not r["withdraw"]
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
        with self.db:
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
                with self.db:
                    self._status(r, "rejected")
            return None
        data = {k: v for k, v in reply.data.items() if k not in ("disposition", "repeated")}
        if data.get("play_id", r["play"]) != r["play"]:
            return None
        disposition = reply.data.get("disposition", "accepted")
        if disposition == "unknown":
            return None
        run = goal_run_of(data)
        with self.db:
            if disposition in ("withdrawn", "rejected", "expired", "transferred"):
                self._status(r, disposition)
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
            if self.goals.get(f"{r['play']}/{run.goal_id}", {}).get("state") == "finished":
                self._status(r, "finished")
            return self._merge(data, r["play"], notify=not direct)

    def merge(self, data: Record) -> GoalRun | None:
        if data.get("play_id", self.play) != self.play:
            return None
        with self.db:
            return self._merge(data, self.play, notify=True)

    def _merge(self, data: Record, play: str, *, notify: bool) -> GoalRun | None:
        gid = data["goal_id"]
        ref = f"{play}/{gid}"
        old = self.goals.get(ref, {})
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
        if ref in self.conflicts and revision > old.get("revision", 0):
            self.conflicts.pop(ref)
            self.db.execute("DELETE FROM game_work WHERE kind='conflict' AND id=?", (ref,))
        if data == old:
            return None
        self.remember_view(data)
        self.goals[ref] = data
        self._save("goal", ref, data)
        if data.get("state") == "finished":
            for item in self.requests.values():
                if item["play"] == play and item["goal_id"] == gid and item["status"] == "active":
                    self._status(item, "finished")
        if old.get("state") == "finished" or (
            revision
            and old.get("revision") == revision
            and all(old.get(k) == data.get(k) for k in ("state", "question", "stopping_for"))
        ):
            return None
        if ref in self.pending and self.pending[ref].get("revision", 0) < revision:
            self.pending.pop(ref)
            self.db.execute("DELETE FROM game_work WHERE kind='notice' AND id=?", (ref,))
        if notify and data.get("state") in ("finished", "paused", "awaiting_answer"):
            self.pending[ref] = data
            self._save("notice", ref, data)
        return goal_run_of(data)

    def delivered(self, data: Record) -> None:
        ref = f"{data.get('play_id', self.play)}/{data['goal_id']}"
        if self.pending.get(ref) == data:
            with self.db:
                self.db.execute("DELETE FROM game_work WHERE kind='notice' AND id=?", (ref,))
            self.pending.pop(ref)

    def event(self, stream: str | None, event: Record) -> bool:
        if not event.get("play_id") or "cursor" not in event:
            return True
        key = f"{stream}/{event['cursor']}"
        if key in self.events:
            return False
        with self.db:
            self._save("event", key, event)
        self.events[key] = event
        return True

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
        interrupted = self.previous.get("interrupted", {})
        if self.identity and interrupted.get("identity") == self.identity and interrupted.get("records"):
            view["interrupted"] = interrupted["records"]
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
