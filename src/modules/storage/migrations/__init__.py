"""Schema 版本迁移注册表：一版本一文件。

纪律：
- **严格 +1**：``1..SCHEMA_VERSION`` 每个版本都必须在 ``SCHEMA_MIGRATIONS``
  内有条目，由守护测试（``tests/modules/storage/test_schema_version_upgrade.py``）
  断言完整性，杜绝"忘写迁移"静默通过。
- **一律升版本**：任何 DDL 变更（含 ``build_schema_sql()`` 能自动补齐的
  新表 / 新索引）都升 ``SCHEMA_VERSION`` 并补注册表条目；无数据变换的
  条目为显式 no-op 并注明该版本改了什么。
- **一版本一文件**：文件名 ``<版本>_<语义>.py``，每文件导出
  ``migrate(conn)``（原地修改、幂等）。
- **内容指纹**：迁移账本记录每个已执行版本的脚本内容指纹（sha256）；
  指纹从 ``_MIGRATION_MODULES`` 派生的 ``SCHEMA_MIGRATION_FILES`` 解析脚本
  文件路径后按文件内容计算，启动时与账本比对（见 ``database.py``）。
- 新建库的 DDL 已是最新形态；回调只需保证对旧库升级与重复执行安全
  （列存在性检查 / IF NOT EXISTS / IF EXISTS）。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import ModuleType
from typing import Callable, Dict

from src.modules.storage.migrations import (
    v1_initial_schema,
    v2_sim_runtime_tables,
    v3_memory_private_tables,
    v4_session_semantics,
    v5_event_llm_history_tables,
    v6_rundowns_replace_agenda,
    v7_drop_profiles_table,
    v8_llm_request_link,
    v9_drop_event_history_table,
    v10_payment_details_platform_identity,
    v11_drop_simulator_context_window,
    v12_llm_observation_and_profile_rename,
    v13_llm_context_breakdown,
    v14_llm_request_preview_column,
    v15_session_recaps_drop_viewer_facts,
    v16_llm_request_image_count,
    v17_rundown_rows_and_column_cleanup,
    v18_viewer_identity_mapping,
    v19_live_session_kind,
    v20_session_recap_settlement,
    v21_live_session_notebook,
    v22_game_creatures,
    v23_privacy_and_speech_delivery,
    v24_memory_ledger,
    v25_drop_legacy_memory,
    v26_game_save_columns,
    v27_rolling_archive,
    v28_archive_snapshots,
    v29_memory_index,
    v30_memory_review,
    v31_viewer_candidates,
    v32_game_players,
    v33_memory_edit_candidate,
    v34_viewer_candidate_word,
    v35_game_event_initiator,
    v36_delegation_own_words,
    v37_clip_segments,
    v38_game_social_facts,
    v39_memory_zones_lifecycle,
    v40_game_work_docs,
    v41_rundown_segment_mode_and_beats,
    v42_talk_cards,
    v43_archive_highlights,
    v44_session_notes_and_overview,
    v45_session_overview_backfill,
    v46_migration_ledger_content_hash,
    v47_viewer_self_candidates,
    v48_game_work_docs_pinned_rules,
    v49_live_chat_emotion,
    v50_agent_learned_skills,
    v51_memory_correction_progress,
    v52_game_player_aliases,
    v53_llm_request_session_link,
    v54_cross_promise_correction_trace,
    v55_game_problem_feedback,
    v56_game_problem_feedback_delivery,
    v57_game_problem_feedback_resolution,
    v58_replier_profile_name_value,
    v59_tool_calls,
    v60_viewer_engagement_details,
    v61_viewer_avatar_url,
    v62_game_player_identity_note,
    v63_game_work,
)

_MIGRATION_MODULES: Dict[int, ModuleType] = {
    1: v1_initial_schema,
    2: v2_sim_runtime_tables,
    3: v3_memory_private_tables,
    4: v4_session_semantics,
    5: v5_event_llm_history_tables,
    6: v6_rundowns_replace_agenda,
    7: v7_drop_profiles_table,
    8: v8_llm_request_link,
    9: v9_drop_event_history_table,
    10: v10_payment_details_platform_identity,
    11: v11_drop_simulator_context_window,
    12: v12_llm_observation_and_profile_rename,
    13: v13_llm_context_breakdown,
    14: v14_llm_request_preview_column,
    15: v15_session_recaps_drop_viewer_facts,
    16: v16_llm_request_image_count,
    17: v17_rundown_rows_and_column_cleanup,
    18: v18_viewer_identity_mapping,
    19: v19_live_session_kind,
    20: v20_session_recap_settlement,
    21: v21_live_session_notebook,
    22: v22_game_creatures,
    23: v23_privacy_and_speech_delivery,
    24: v24_memory_ledger,
    25: v25_drop_legacy_memory,
    26: v26_game_save_columns,
    27: v27_rolling_archive,
    28: v28_archive_snapshots,
    29: v29_memory_index,
    30: v30_memory_review,
    31: v31_viewer_candidates,
    32: v32_game_players,
    33: v33_memory_edit_candidate,
    34: v34_viewer_candidate_word,
    35: v35_game_event_initiator,
    36: v36_delegation_own_words,
    37: v37_clip_segments,
    38: v38_game_social_facts,
    39: v39_memory_zones_lifecycle,
    40: v40_game_work_docs,
    41: v41_rundown_segment_mode_and_beats,
    42: v42_talk_cards,
    43: v43_archive_highlights,
    44: v44_session_notes_and_overview,
    45: v45_session_overview_backfill,
    46: v46_migration_ledger_content_hash,
    47: v47_viewer_self_candidates,
    48: v48_game_work_docs_pinned_rules,
    49: v49_live_chat_emotion,
    50: v50_agent_learned_skills,
    51: v51_memory_correction_progress,
    52: v52_game_player_aliases,
    53: v53_llm_request_session_link,
    54: v54_cross_promise_correction_trace,
    55: v55_game_problem_feedback,
    56: v56_game_problem_feedback_delivery,
    57: v57_game_problem_feedback_resolution,
    58: v58_replier_profile_name_value,
    59: v59_tool_calls,
    60: v60_viewer_engagement_details,
    61: v61_viewer_avatar_url,
    62: v62_game_player_identity_note,
    63: v63_game_work,
}


# 回调表与脚本文件路径表都从模块表派生：版本号只登记一次
SCHEMA_MIGRATIONS: Dict[int, Callable[[sqlite3.Connection], None]] = {
    version: module.migrate for version, module in _MIGRATION_MODULES.items()
}

# 版本号 → 迁移脚本文件路径（内容指纹的取材来源；模块加载时 __file__ 已解析）
SCHEMA_MIGRATION_FILES: Dict[int, Path] = {
    version: Path(str(module.__file__)) for version, module in _MIGRATION_MODULES.items()
}

__all__ = ["SCHEMA_MIGRATIONS", "SCHEMA_MIGRATION_FILES"]
