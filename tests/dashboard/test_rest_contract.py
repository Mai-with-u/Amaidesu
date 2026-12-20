"""REST 契约抽样核对（契约测试）。

``dashboard/src/types/index.ts`` 的 interface 是后端 REST payload 的手抄副本，
后端改字段前端无编译告警。本测试把"前端依赖面"物化为清单——每个被前端消费的
端点，列出它实际读取的字段路径——并与后端 FastAPI 路由的 response_model 逐层
核对：前端依赖的每个字段必须真实存在于后端响应模型链上。

边界与取舍：

- 只比字段名存在性，不比类型（类型核对成本高收益低，先立存在性护栏）；
- 后端声明为 ``Dict[str, Any]`` 的透传字段（如 rundown 快照、streamer config）
  内部结构静态不可查，清单只收到该字段本身，深层形状由运行期行为保证；
- 清单覆盖的是"前端读了什么"的抽样，不是端点全集——补录新端点时把前端
  依赖的字段路径抄进 ``REST_CONTRACT`` 即可。

路径语法：点分段逐层下钻；列表（``List[T]``）与可空（``Optional[T]``）自动
解包到元素模型，字典（``Dict[str, T]``）解包到值模型；``*`` 段表示"字典键名
运行期确定、不校验具体键"，停在值模型上继续校验后续段。对联合模型（如时间线
条目 Union）字段命中任一成员即通过。失败信息携带端点标签、完整路径与断裂
位置，能直接定位到具体端点与字段名。
"""

from __future__ import annotations

from types import UnionType
from typing import Any, Union, get_args, get_origin

import pytest
from pydantic import BaseModel

from src.modules.dashboard.schemas import (
    agent as agent_schemas,
    avatar_tuning as avatar_tuning_schemas,
    background as background_schemas,
    clips as clips_schemas,
    component as component_schemas,
    config as config_schemas,
    debug as debug_schemas,
    event as event_schemas,
    commitments as commitments_schemas,
    llm as llm_schemas,
    logs as logs_schemas,
    players as players_schemas,
    problem_feedback as problem_feedback_schemas,
    review as review_schemas,
    rundown as rundown_schemas,
    session as session_schemas,
    simulator as simulator_schemas,
    skills as skills_schemas,
    streamer as streamer_schemas,
    system as system_schemas,
)
from src.modules.dashboard.api import tasks as tasks_api
from src.modules.dashboard.api import viewers as viewers_api

# 兼容两类联合注解写法：typing.Union（含 Optional）与 PEP 604 的 X | Y
_UNION_TYPES: tuple[Any, ...] = (Union, UnionType)

# 前端依赖面清单：端点标签 → (后端 response_model, 前端读取的字段路径)。
# 字段路径从 TS interface 手抄——抄写动作本身就是"前端依赖面"的过目登记，
# 后端删改其中任一字段会让对应条目变红，强制前端同步。
REST_CONTRACT: list[tuple[str, type[BaseModel], tuple[str, ...]]] = [
    (
        "systemApi.getStatus → GET /system/status",
        system_schemas.SystemStatusResponse,
        (
            "running",
            "uptime_ms",
            "version",
            "python_version",
            "groups.*.enabled",
            "groups.*.started",
            "groups.*.total",
            "event_bus.total_events",
        ),
    ),
    (
        "systemApi.getHealth → GET /system/health",
        system_schemas.HealthResponse,
        ("status", "timestamp_ms"),
    ),
    (
        "componentApi.getAll → GET /components",
        component_schemas.ComponentListResponse,
        (
            "collectors.name",
            "collectors.type",
            "collectors.is_started",
            "collectors.is_enabled",
            "agents.name",
            "agents.is_started",
            "agents.is_enabled",
        ),
    ),
    (
        "configApi.getConfig → GET /config",
        config_schemas.ConfigResponse,
        ("config",),
    ),
    (
        "configApi.saveBatch → POST /config/batch",
        config_schemas.BatchConfigUpdateResponse,
        (
            "success",
            "message",
            "requires_restart",
            "results.key",
            "results.success",
            "errors.key",
            "errors.message",
        ),
    ),
    (
        "eventsApi.list → GET /events",
        event_schemas.EventListResponse,
        (
            "events.type",
            "events.timestamp_ms",
            "events.data",
            "events.id",
            "total",
            "has_more",
            "has_more_newer",
        ),
    ),
    (
        "debugApi.getEventBusStats → GET /debug/event-bus/stats",
        debug_schemas.EventBusStatsResponse,
        ("total_events", "total_subscribers", "events_by_name"),
    ),
    (
        "llmApi.getUsage → GET /llm/usage（Dict 值模型）",
        llm_schemas.LLMUsageStatsResponse,
        (
            "model_name",
            "total_prompt_tokens",
            "total_completion_tokens",
            "total_tokens",
            "total_calls",
            "total_cost",
            "cache_hit_tokens",
            "cache_miss_tokens",
            "cache_hit_rate",
            "first_call_time",
            "last_call_time",
            "last_updated",
            "context_window",
            "last_call_prompt_tokens",
        ),
    ),
    (
        "llmApi.getUsageSummary → GET /llm/usage/summary",
        llm_schemas.LLMUsageSummaryResponse,
        (
            "total_cost",
            "total_prompt_tokens",
            "total_completion_tokens",
            "total_tokens",
            "total_calls",
            "cache_hit_tokens",
            "cache_miss_tokens",
            "cache_hit_rate",
            "model_count",
        ),
    ),
    (
        "llmApi.getStatistics → GET /llm/history/statistics",
        llm_schemas.LLMHistoryStatisticsResponse,
        (
            "total_requests",
            "successful_requests",
            "failed_requests",
            "success_rate",
            "total_prompt_tokens",
            "total_completion_tokens",
            "total_tokens",
            "total_cost",
            "cache_hit_tokens",
            "cache_miss_tokens",
            "cache_hit_rate",
            "avg_latency_ms",
            "model_stats.count",
            "model_stats.total_tokens",
            "model_stats.total_cost",
            "model_stats.cache_hit_rate",
        ),
    ),
    (
        "llmApi.testModel → POST /llm/models/test",
        llm_schemas.LLMModelTestResponse,
        (
            "ok",
            "latency_ms",
            "model",
            "finish_reason",
            "error",
        ),
    ),
    (
        "agentsApi.listAgents → GET /agents",
        agent_schemas.AgentListResponse,
        (
            "agents.name",
            "agents.description",
            "agents.state",
            "agents.heartbeat_ms",
            "agents.is_alive",
            "agents.restart_count",
            "agents.enabled",
        ),
    ),
    (
        "agentsApi.getAgentState → GET /agents/{name}/state",
        agent_schemas.AgentStateResponse,
        ("name", "state", "heartbeat_ms", "is_alive", "restart_count"),
    ),
    (
        "agentsApi.cancelAgentTask → POST /agents/{name}/tasks/{id}/cancel",
        agent_schemas.AgentCancelTaskResponse,
        ("cancelled",),
    ),
    (
        "agentsApi.getAgentLeadState|switchAgentLead → GET|POST /agents/lead",
        agent_schemas.LeadStateResponse,
        (
            "mode",
            "lead_agent",
            "override",
            "enabled",
            "candidates",
            "ready_candidates",
            "candidate_readiness.name",
            "candidate_readiness.ready",
            "candidate_readiness.state",
            "candidate_readiness.reason",
            "candidate_readiness.items.label",
            "candidate_readiness.items.ok",
            "since_ms",
            "reason",
        ),
    ),
    (
        "agentsApi.getAgentMemo → GET /agents/{name}/memo",
        agent_schemas.AgentMemoResponse,
        (
            "name",
            "notebook",
            "todos.content",
            "todos.status",
            "reports",
            "notebook_from_last_session",
            "notebook_write_count",
            "notebook_updated_at_ms",
            "pinned_rules",
            "session_rules",
            "pending_escalation",
        ),
    ),
    (
        "liveSessionsApi.list → GET /live-sessions",
        session_schemas.SessionListResponse,
        (
            "items.live_session_id",
            "items.source",
            "items.kind",
            "items.title",
            "items.notes",
            "items.room_id",
            "items.platform",
            "items.started_at_ms",
            "items.ended_at_ms",
            "items.message_count",
            "items.is_active",
            "items.settled_at_ms",
            "items.settle_attempts",
            "items.reviewed_at_ms",
            "items.overview",
            "active_session_id",
            "total",
        ),
    ),
    (
        "liveSessionsApi.update → PATCH /live-sessions/{id}",
        session_schemas.SessionActionResponse,
        ("success", "detail"),
    ),
    (
        "liveSessionsApi.open → POST /live-sessions/open",
        session_schemas.SessionOpenResponse,
        (
            "live_session_id",
            "plan_report.items.group",
            "plan_report.items.name",
            "plan_report.items.action",
            "plan_report.items.result",
            "plan_report.items.detail",
            "plan_report.config_error",
        ),
    ),
    (
        "liveSessionsApi.close → POST /live-sessions/{id}/close",
        session_schemas.SessionActionResponse,
        ("success", "detail"),
    ),
    (
        "liveSessionsApi.setKind → PATCH /live-sessions/{id}/kind",
        session_schemas.SessionActionResponse,
        ("success", "detail"),
    ),
    (
        "liveSessionsApi.prelive → GET /live-sessions/prelive",
        session_schemas.PreliveStateResponse,
        (
            "active",
            "kind",
            "title",
            "stream_url",
            "ends_at_ms",
            "remaining_ms",
            "duration_ms",
            "maintenance",
            "maintenance_live_pk",
        ),
    ),
    (
        "liveSessionsApi.timeline → GET /live-sessions/{id}/timeline",
        session_schemas.SessionTimelineResponse,
        (
            "live_session_id",
            "items.kind",
            "items.ts_ms",
            "items.event_type",
            "items.data",
            "items.message_id",
            "has_more",
            "events_pruned",
        ),
    ),
    (
        "liveSessionsApi.rundownExecution → GET /live-sessions/{id}/rundown-execution",
        session_schemas.SessionRundownExecutionResponse,
        (
            "live_session_id",
            "rundown_id",
            "segments.seg_id",
            "segments.seg_title",
            "segments.entered_at_ms",
            "segments.left_at_ms",
            "segments.dwell_ms",
            "segments.expected_ms",
            "segments.pause_ms",
            "pause_total_ms",
            "transitions_count",
        ),
    ),
    (
        "rundownApi.getState → GET /rundown/state",
        rundown_schemas.RundownStateResponse,
        (
            "available",
            "message",
            "snapshot",
            "transitions",
            "segments.id",
            "segments.title",
            "segments.task_description",
            "segments.expected_ms",
            "segments.min_duration_ms",
            "segments.notes",
            "config.rundown_id",
        ),
    ),
    (
        "streamerApi.getStatus → GET /streamer/status",
        streamer_schemas.StreamerStatusResponse,
        ("available", "message", "config", "statistics"),
    ),
    (
        "viewersApi.list → GET /viewers",
        viewers_api.ViewerListResponse,
        (
            "total",
            "items.viewer_id",
            "items.user_id",
            "items.user_name",
            "items.link_status",
            "items.message_count",
            "items.gift_count",
            "items.replied_count",
            "items.interaction_count",
            "items.paid_count",
            "items.paid_amount",
            "items.last_active_ms",
        ),
    ),
    (
        "viewersApi.insights → GET /viewers/insights",
        viewers_api.ViewerInsightsResponse,
        (
            "total_viewers",
            "active_today",
            "active_week",
            "active_month",
            "active_older",
            "never_replied",
            "gift_viewers",
            "daily_danmaku.day",
            "daily_danmaku.count",
        ),
    ),
    (
        "viewersApi.detail → GET /viewers/{viewerId}",
        viewers_api.ViewerDetailResponse,
        (
            "viewer_id",
            "user_id",
            "account_id",
            "open_id",
            "open_app_id",
            "user_name",
            "names.user_name",
            "names.first_seen_ms",
            "names.last_seen_ms",
            "link_status",
            "link_candidate.viewer_id",
            "link_candidate.user_name",
            "message_count",
            "replied_count",
            "paid_amount",
            "paid_count",
            "last_active_ms",
            "first_seen_ms",
            "gift_total_count",
            "sc_total_amount",
            "sc_total_count",
            "session_count",
            "linked_players.player_id",
            "linked_players.game",
            "linked_players.name",
        ),
    ),
    (
        "viewersApi.pending → GET /viewers/pending",
        viewers_api.PendingViewersResponse,
        (
            "total",
            "items.viewer_id",
            "items.user_name",
            "items.account_id",
            "items.open_id",
            "items.message_count",
            "items.interaction_count",
            "items.paid_amount",
            "items.last_active_ms",
            "items.candidate.viewer_id",
            "items.candidate.user_name",
            "items.candidate_account_id",
            "items.candidate_open_id",
            "items.candidate_name_seen_ms",
            "items.candidate_message_count",
            "items.candidate_interaction_count",
            "items.candidate_paid_amount",
            "items.candidate_last_active_ms",
            "items.candidate_names",
        ),
    ),
    (
        "viewersApi.merge|keepSeparate|unlink → POST /viewers/{viewerId}/merge|keep|unlink",
        viewers_api.IdentityActionResponse,
        ("viewer_id",),
    ),
    (
        "viewersApi.getForgetListCount → GET /viewers/forget-list",
        viewers_api.ForgetListCountResponse,
        ("count",),
    ),
    (
        "clipsApi.getConfig → GET /clips/config",
        clips_schemas.ClipConfigResponse,
        (
            "assembled",
            "config",
            "config.enabled",
            "config.recording_dir",
            "config.ffmpeg_path",
            "config.output_dir",
            "config.llm_profile",
            "config.reencode",
            "config.min_segment_seconds",
            "config.max_segment_seconds",
            "recording_dir_exists",
        ),
    ),
    (
        "clipsApi.saveConfig → POST /clips/config",
        clips_schemas.ClipConfigApplyResponse,
        ("success", "message", "assembled", "recording_dir_exists"),
    ),
    (
        "clipsApi.preparePreviews → POST /clips/preview/prepare",
        clips_schemas.PreviewPrepareResponse,
        ("started",),
    ),
    (
        "clipsApi.listSessions → GET /clips/sessions",
        clips_schemas.ClippedSessionListResponse,
        (
            "sessions",
            "sessions.*.live_session_id",
            "sessions.*.started_at_ms",
            "sessions.*.ended_at_ms",
            "sessions.*.title",
            "sessions.*.file_count",
        ),
    ),
    (
        "clipsApi.listRecordings → GET /clips/sessions/{id}/recordings",
        clips_schemas.SessionRecordingsResponse,
        (
            "live_session_id",
            "files",
            "files.*.path",
            "files.*.file_name",
            "files.*.started_at_ms",
            "files.*.title",
            "unmatched_files",
            "unmatched_files.*.path",
            "unmatched_files.*.file_name",
            "unmatched_files.*.size_bytes",
            "unmatched_files.*.mtime_ms",
            "unmatched_files.*.duration_s",
            "unmatched_files.*.inferred_start_ms",
            "unmatched_files.*.inferred_end_ms",
        ),
    ),
    (
        "clipsApi.listSegments → GET /clips/sessions/{id}/segments",
        clips_schemas.SegmentListResponse,
        (
            "live_session_id",
            "segments",
            "segments.*.id",
            "segments.*.live_session_id",
            "segments.*.origin",
            "segments.*.start_ms",
            "segments.*.end_ms",
            "segments.*.title",
            "segments.*.reason",
            "segments.*.status",
            "segments.*.output_path",
            "segments.*.error_message",
            "segments.*.created_at_ms",
            "segments.*.updated_at_ms",
        ),
    ),
    (
        "clipsApi.select → POST /clips/sessions/{id}/select",
        clips_schemas.SelectResponse,
        ("accepted",),
    ),
    (
        "clipsApi.recordingsCatalog → GET /clips/recordings/catalog",
        clips_schemas.CatalogEntryInfo,
        (
            "file_name",
            "size_bytes",
            "mtime_ms",
            "duration_s",
            "inferred_start_ms",
            "inferred_end_ms",
            "started_at_ms",
            "started_at_source",
            "matched_session_ids",
            "assigned_session_id",
        ),
    ),
    (
        "clipsApi.sessionDensity → GET /clips/sessions/{id}/density",
        clips_schemas.SessionDensityResponse,
        ("live_session_id", "bucket_ms", "started_at_ms", "counts"),
    ),
    (
        "clipsApi.revealOutput → POST /clips/outputs/reveal",
        clips_schemas.OutputRevealResponse,
        ("opened",),
    ),
    (
        "clipsApi.cut → POST /clips/sessions/{id}/cut",
        clips_schemas.CutResponse,
        ("accepted",),
    ),
    (
        "reviewApi.get → GET /review",
        review_schemas.SessionReviewResponse,
        (
            "session.live_session_id",
            "window_start_ms",
            "window_end_ms",
            "chips",
            "speech",
            "decisions",
            "llm",
            "waterline",
            "game",
            "viewers.top_speakers.viewer_id",
            "viewers.top_speakers.user_name",
            "viewers.top_speakers.message_count",
            "tasks",
            "tts",
            "tools",
            "compare.distribution",
            "gaps",
            "degraded",
        ),
    ),
    (
        "commitmentsApi.listCommitments → GET /memory/commitments",
        commitments_schemas.CommitmentListResponse,
        (
            "items.id",
            "items.what",
            "items.quote",
            "items.viewer_id",
            "items.viewer_name",
            "items.game",
            "items.status",
            "items.created_session_id",
            "items.close_quote",
            "items.created_at_ms",
            "items.updated_at_ms",
            "total",
            "open_count",
            "void_count",
        ),
    ),
    (
        "commitmentsApi.listArchive → GET /memory/archive/{liveSessionId}",
        commitments_schemas.ArchiveListResponse,
        (
            "live_session_id",
            "items.id",
            "items.live_session_id",
            "items.text",
            "items.quote",
            "items.evidence_chat_id",
            "items.human_locked",
            "items.in_snapshot",
            "items.lasting",
            "items.pinned",
            "reviewed_at_ms",
            "settled",
            "snapshot_session_id",
            "snapshot_pinned_count",
            "snapshot_pinned_max",
        ),
    ),
    (
        "commitmentsApi.getSettleState → GET /memory/settle",
        commitments_schemas.SettleListResponse,
        (
            "pending_count",
            "max_attempts",
            "items.live_session_id",
            "items.title",
            "items.started_at_ms",
            "items.ended_at_ms",
            "items.settled_at_ms",
            "items.settle_attempts",
            "items.settle_report.failure_reason",
            "items.settle_report.unregistered.kind",
            "items.archive_count",
            "items.reviewed_at_ms",
            "items.settle_report.candidates_listed",
            "items.settle_report.candidates_personal_dropped",
            "review_pending_count",
        ),
    ),
    (
        "commitmentsApi.listCandidates → GET /memory/candidates",
        commitments_schemas.CandidateListResponse,
        (
            "items.id",
            "items.kind",
            "items.title",
            "items.viewer_quote",
            "items.reply_quote",
            "items.game",
            "items.save_name",
            "items.status",
            "items.decided_at_ms",
            "pending_count",
        ),
    ),
    (
        "playersApi.list → GET /memory/players",
        players_schemas.PlayerListResponse,
        (
            "items.id",
            "items.game",
            "items.name",
            "items.former_names",
            "items.saves.save_id",
            "items.saves.save_name",
            "items.saves.online_mode",
            "items.last_seen_ms",
            "items.interactions",
            "items.linked_viewers.viewer_id",
            "items.linked_viewers.user_name",
            "items.forget_requested_at_ms",
        ),
    ),
    (
        "playersApi.listCandidates → GET /memory/players/candidates",
        players_schemas.PlayerCandidateListResponse,
        (
            "items.id",
            "items.player_name",
            "items.title",
            "items.player_quote",
            "items.reply_quote",
            "items.reply_in",
            "items.status",
            "items.decided_at_ms",
            "pending_count",
        ),
    ),
    (
        "simulatorApi.listPersonas → GET /simulator/personas",
        simulator_schemas.PersonaListResponse,
        (
            "personas.user_id",
            "personas.user_nickname",
            "personas.role",
            "personas.personality",
            "personas.speaking_style",
            "personas.fans_medal_level",
            "personas.guard_level",
            "personas.is_temporary",
            "personas.is_active",
            "personas.messages_generated",
            "is_available",
        ),
    ),
    (
        "simulatorApi.listGifts → GET /simulator/gifts",
        simulator_schemas.GiftListResponse,
        (
            "gifts.gift_id",
            "gifts.gift_name",
            "gifts.category",
            "gifts.weight",
            "gifts.data_type",
            "gifts.unit_price",
            "gifts.sc_amount_rmb",
            "is_available",
        ),
    ),
    (
        "simulatorApi.listReplayDates → GET /simulator/replay/dates",
        simulator_schemas.ReplayDatesResponse,
        ("dates.date", "dates.danmaku_count"),
    ),
    (
        "skillsApi.getSnapshot → GET /skills",
        skills_schemas.SkillsSnapshotResponse,
        (
            "entries.name",
            "entries.description",
            "entries.category",
            "entries.origin",
            "entries.agents",
            "entries.path",
            "entries.uri",
            "remote.observable",
            "remote.agent_running",
            "remote.remote_loaded",
            "remote.remote_count",
        ),
    ),
    (
        "skillsApi.fetchBody → GET /skills/{name}/body",
        skills_schemas.SkillBodyResponse,
        ("name", "path", "content", "source"),
    ),
    (
        "backgroundTasksApi.list → GET /background-tasks",
        background_schemas.BackgroundTaskListResponse,
        (
            "tasks.task_id",
            "tasks.title",
            "tasks.state",
            "tasks.progress_text",
            "tasks.started_at_ms",
            "tasks.output_chars",
            "tasks.output_tail",
            "tasks.progress_lines.label",
            "tasks.progress_lines.progress_text",
            "tasks.progress_lines.output_chars",
            "tasks.progress_lines.output_tail",
        ),
    ),
    (
        "tasksApi.listTasks → GET /tasks",
        tasks_api.TaskSnapshotResponse,
        (
            "running.task_id",
            "running.instruction",
            "running.status",
            "running.initiator",
            "running.executor",
            "running.owner_agent",
            "running.summary",
            "running.created_at_ms",
            "running.updated_at_ms",
            "finished.task_id",
            "finished.status",
        ),
    ),
    (
        "problemFeedbackApi.list → GET /problem-feedback",
        problem_feedback_schemas.ProblemFeedbackListResponse,
        (
            "items.id",
            "items.live_session_id",
            "items.game",
            "items.source",
            "items.kind",
            "items.intent",
            "items.observed",
            "items.save_id",
            "items.save_name",
            "items.has_snapshot",
            "items.created_at_ms",
            "total",
        ),
    ),
    (
        "problemFeedbackApi.getDetail → GET /problem-feedback/{feedbackId}",
        problem_feedback_schemas.ProblemFeedbackDetailResponse,
        (
            "id",
            "live_session_id",
            "game",
            "source",
            "kind",
            "intent",
            "observed",
            "save_id",
            "save_name",
            "has_snapshot",
            "created_at_ms",
            "evidence",
        ),
    ),
    (
        "problemFeedbackApi.listDeliveries → GET /problem-feedback/{feedbackId}/deliveries",
        problem_feedback_schemas.ProblemFeedbackDeliveryListResponse,
        (
            "items.id",
            "items.feedback_id",
            "items.channel",
            "items.success",
            "items.error",
            "items.issue_url",
            "items.created_at_ms",
        ),
    ),
    (
        "problemFeedbackApi.getIssueDraft → GET /problem-feedback/{feedbackId}/issue-draft",
        problem_feedback_schemas.ProblemFeedbackIssueDraftResponse,
        (
            "repo",
            "title",
            "body",
        ),
    ),
    (
        "logsApi.list → GET /logs",
        logs_schemas.LogQueryResponse,
        (
            "entries.timestamp",
            "entries.level",
            "entries.module",
            "entries.message",
            "entries.exception",
            "total",
            "has_more_older",
            "has_more_newer",
            "persist_available",
            "window_start_ms",
        ),
    ),
    (
        "avatarTuningApi.getProfile → GET /avatar/tuning",
        avatar_tuning_schemas.AvatarTuningProfileResponse,
        (
            "fields.key",
            "fields.value",
            "fields.title",
            "fields.description",
            "fields.type",
            "fields.min",
            "fields.max",
            "fields.advanced",
            "recipes.*.family",
            "recipes.*.offsets",
            "recipes.*.motion",
            "recipes.*.default_offsets",
            "recipes.*.default_motion",
            "recipes.*.overridden",
            "recipe_keys.key",
            "recipe_keys.span",
            "motion_range",
            "channels.name",
            "channels.min",
            "channels.max",
            "calibrations.driver",
            "calibrations.items.key",
            "calibrations.items.value",
            "calibrations.items.title",
            "actions.name",
            "actions.kind",
            "actions.description",
            "unsaved",
        ),
    ),
    (
        "avatarTuningApi.getState → GET /avatar/tuning/state",
        avatar_tuning_schemas.AvatarTuningStateResponse,
        (
            "frame",
            "emotion",
            "mood.valence",
            "mood.arousal",
            "thinking",
            "speaking",
            "manual",
            "drivers",
            "running",
            "loop.fps",
            "loop.max_gap_ms",
            "loop.stalls",
        ),
    ),
    (
        "avatarTuningApi.patchConfig → PATCH /avatar/tuning/config",
        avatar_tuning_schemas.TuningConfigPatchResponse,
        ("config",),
    ),
    (
        "avatarTuningApi.putRecipe|resetRecipe → PUT|DELETE /avatar/tuning/recipes/{emotion}",
        avatar_tuning_schemas.AvatarTuningRecipeView,
        (
            "family",
            "offsets",
            "motion",
            "default_offsets",
            "default_motion",
            "overridden",
        ),
    ),
    (
        "avatarTuningApi.preview → POST /avatar/tuning/preview",
        avatar_tuning_schemas.TuningPreviewResponse,
        ("outcome",),
    ),
    (
        "avatarTuningApi.act → POST /avatar/tuning/act",
        avatar_tuning_schemas.TuningSuccessResponse,
        ("success",),
    ),
    (
        "avatarTuningApi.calibrate → PATCH /avatar/tuning/calibration/{driver}",
        avatar_tuning_schemas.CalibrationPatchResponse,
        ("values",),
    ),
    (
        "avatarTuningApi.save → POST /avatar/tuning/save",
        avatar_tuning_schemas.TuningSaveResponse,
        (
            "success",
            "saved",
            "target_file",
        ),
    ),
]


def _contained_models(annotation: Any) -> list[type[BaseModel]]:
    """解包注解，返回它承载的响应模型集合。

    ``Optional[T]`` / ``List[T]`` / ``Dict[str, T]`` 逐层解包到 T；联合注解
    （如时间线条目的五成员 Union）收集全部成员模型。
    """
    origin = get_origin(annotation)
    if origin in _UNION_TYPES:
        models: list[type[BaseModel]] = []
        for arg in get_args(annotation):
            models.extend(_contained_models(arg))
        return models
    if origin in (list, dict):
        value_arg = get_args(annotation)[0 if origin is list else 1]
        return _contained_models(value_arg)
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return [annotation]
    return []


def _walk_fields(model: type[BaseModel], path: str, label: str) -> None:
    """沿字段路径逐段下钻，任一段缺失即断言失败并指明断裂位置。"""
    segments = path.split(".")
    candidates: list[type[BaseModel]] = [model]
    walked: list[str] = []
    for index, segment in enumerate(segments):
        if segment == "*":
            # 字典键名运行期确定：跳过键校验，候选停在当前值模型上
            continue
        hits = [m for m in candidates if segment in m.model_fields]
        assert hits, (
            f"{label}：前端依赖字段 '{path}' 在后端 response_model 上不存在"
            f"（断裂于 '{'.'.join(walked + [segment])}' 段，候选模型 "
            f"{[m.__name__ for m in candidates]}）——后端字段变更需同步前端类型"
        )
        walked.append(segment)
        if index == len(segments) - 1:
            return
        candidates = [nested for hit in hits for nested in _contained_models(hit.model_fields[segment].annotation)]
        assert candidates, (
            f"{label}：字段路径 '{path}' 在 '{'.'.join(walked)}' 处到达标量/无模型字典，"
            "无法继续下钻——检查清单路径是否抄错"
        )


@pytest.mark.parametrize(("label", "model", "fields"), REST_CONTRACT, ids=[entry[0] for entry in REST_CONTRACT])
def test_frontend_fields_exist_in_response_model(label: str, model: type[BaseModel], fields: tuple[str, ...]) -> None:
    """端点的每个前端依赖字段都必须存在于后端 response_model 链上。"""
    assert fields, f"{label}：依赖面清单为空等于没有护栏，请补录前端读取的字段路径"
    for path in fields:
        _walk_fields(model, path, label)
