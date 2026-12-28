"""统一证据语义：回执解析与声明核对的最小复现夹具。

这些夹具来自场次 100、103、104 复盘里暴露的回执形态，但字段内容为脱敏后的最小复现，
不冒充原始日志；它们固定住“持有 / 交互 / 生产 / 范围性声明”之间的证据强度边界。
"""

from __future__ import annotations

from src.modules.storage.evidence import (
    assess_claim,
    format_self_observation,
    parse_evidence,
)


def _status(claim: str, record: str, *, event_type: str = "task_succeeded", purpose: str = "") -> str | None:
    observations = parse_evidence(record, event_type=event_type, purpose=purpose)
    assessment = assess_claim(claim, observations, raw_text=record, purpose=purpose)
    return assessment.status if assessment is not None else None


def test_s100_smelted_count_and_held_count_do_not_replace_each_other() -> None:
    """炼出 30 块、身上现在 56 块：30 只能证明炼出 30，56 只能证明当前持有 56。"""
    message = "结果：拿到了：这次经 smelt 拿到 30 个minecraft:iron_ingot，身上现在有 56 个｜目的：把粗铁炼成铁锭"
    observations = parse_evidence(message, event_type="task_succeeded", purpose="把粗铁炼成铁锭")
    assert {item.action for item in observations} == {"produce", "hold"}

    assert assess_claim("炼出 30 个铁锭", observations, raw_text=message).status == "confirmed"
    assert assess_claim("背包里有 56 个铁锭", observations, raw_text=message).status == "confirmed"
    assert assess_claim("炼出 56 个铁锭", observations, raw_text=message).status != "confirmed"
    assert assess_claim("背包里有 30 个铁锭", observations, raw_text=message).status != "confirmed"


def test_s100_crafted_circuit_and_mined_raw_gold_are_recognized_with_exact_counts() -> None:
    """S100 高级控制电路 ×2、粗金 ×6 走 craft/mine 来源时能核实，数量不符仍判冲突。"""
    circuit = "结果：这次经 craft 拿到 2 个高级控制电路｜目的：给灌注机备高级控制电路"
    assert _status("拿到 2 个高级控制电路", circuit, purpose="给灌注机备高级控制电路") == "confirmed"
    assert _status("拿到 3 个高级控制电路", circuit, purpose="给灌注机备高级控制电路") == "contradicted"

    raw_gold = "结果：这次经 mine 拿到 6 个粗金｜目的：开采粗金"
    assert _status("拿到 6 个粗金", raw_gold, purpose="开采粗金") == "confirmed"


def test_s103_smelted_food_and_crafted_machine_are_recognized() -> None:
    """烤马铃薯经 smelt 获得、冲压机经 craft 获得，都能被声明核对认到。"""
    potato = "结果：这次经 smelt 拿到 8 个minecraft:baked_potato｜目的：把马铃薯烤熟"
    assert _status("烤好 8 个烤马铃薯", potato, purpose="把马铃薯烤熟") == "confirmed"

    press = "结果：这次经 craft 拿到 1 个create:mechanical_press｜目的：给生产线做冲压机"
    assert _status("冲压机拿到了", press, purpose="给生产线做冲压机") == "confirmed"
    assert _status("冲压机拿到了 2 台", press, purpose="给生产线做冲压机") == "contradicted"

    mixer = "结果：这次经 craft 拿到 1 个create:mechanical_mixer｜目的：给生产线做搅拌机"
    assert _status("搅拌机拿到了", mixer, purpose="给生产线做搅拌机") == "confirmed"


def test_s104_inventory_observation_proves_holding_but_not_production() -> None:
    """observe self 的两根铜线能证明当前持有，不能单独证明铜线由轧机产出。"""
    message = format_self_observation(
        inventory=[{"item": "createaddition:copper_wire", "name": "铜线", "count": 2}],
        mainhand="createaddition:copper_wire",
    )
    observations = parse_evidence(message, event_type="inventory_observed")
    assert assess_claim("背包里有两根铜线", observations, raw_text=message).status == "confirmed"
    assert assess_claim("背包里有 3 根铜线", observations, raw_text=message).status == "contradicted"
    assert assess_claim("轧机压出两根铜线", observations, raw_text=message).status != "confirmed"


def test_s104_interaction_receipt_cannot_prove_product() -> None:
    """只证明交互成功的回执不能撑住“产物已经产出”。"""
    record = "rolling_mill 确认生效了 1 次"
    observations = parse_evidence(record, event_type="task_succeeded")
    assert observations and observations[0].action == "interaction"
    assert assess_claim("压出两根铜线", observations, raw_text=record).status == "insufficient"
    assert assess_claim("交互成功", observations, raw_text=record).status == "confirmed"


def test_scope_claim_needs_matching_scope_evidence() -> None:
    """“基本遮盖完成”这种范围性声明不能由一条局部施工记录直接证实。"""
    record = "给东侧线缆装上了一段遮盖板"
    observations = parse_evidence(record, event_type="milestone")
    assessment = assess_claim("线缆基本遮盖完成", observations, raw_text=record)
    assert assessment is not None and assessment.status == "partial"


def test_empty_or_unparsed_evidence_returns_no_structured_verdict() -> None:
    assert parse_evidence("") == ()
    assert assess_claim("门装好了", (), raw_text="") is None


def test_wrong_object_negated_connection_and_machine_connect_receipts() -> None:
    """中文物品名对不上只给软指引不判硬冲突；否定句不当正连接；机器连接成功回执可识别。"""
    wrong_item = assess_claim(
        "拿到 2 个金锭",
        parse_evidence("拿到了 2 个铁锭", event_type="task_succeeded"),
        raw_text="拿到了 2 个铁锭",
    )
    assert wrong_item is not None and wrong_item.status == "partial"
    assert "换回执里的物品名" in (wrong_item.reason or "")
    assert parse_evidence("那只漏斗根本没贴着搅拌盆，悬在水上", event_type="milestone") == ()
    assert parse_evidence("未接通，设备断开", event_type="task_succeeded") == ()

    net = parse_evidence("已经接着，机器在转；overstressed=false，stress=352.0/512.0，members=41")
    assert [item.action for item in net] == ["connect"]
    assert assess_claim("网络通了", net, raw_text="已经接着，机器在转；stress=352.0/512.0") is not None
    assert assess_claim("网络通了", net, raw_text="已经接着，机器在转；stress=352.0/512.0").status == "confirmed"

    placed = parse_evidence("build：把安山漏斗装在工作盆南面（-339,66,68），facing=south、extracting=false")
    assert [item.action for item in placed] == ["place"]
    assert assess_claim("装到工作盆南面了", placed).status == "confirmed"
    assert assess_claim("漏斗接通了", placed).status != "confirmed"


def test_negated_question_hypothetical_and_reported_receipts_are_not_action_evidence() -> None:
    """否定、疑问、假设与转述不是已完成动作，不能解析成正向观察。"""
    for message in (
        "没拿到 2 个铁锭",
        "漏斗接通了吗？",
        "如果漏斗接通了，机器就能转",
        "小百合说漏斗已经接通了",
        "玩家甲说他帮我把漏斗接通了",
        "没有把漏斗接通",
    ):
        assert parse_evidence(message, event_type="task_succeeded") == (), message


def test_multi_item_receipt_and_mismatched_quantities_are_checked_per_item() -> None:
    """同一句多物品按物品逐项核对；数量被别项顶替或物品名不同不能确认。"""
    record = "拿到了 2 个铁锭和 3 根铜线"
    observations = parse_evidence(record, event_type="task_succeeded")
    assert assess_claim("拿到 2 个铁锭和 3 根铜线", observations, raw_text=record).status == "confirmed"
    assert assess_claim("拿到 2 个铁锭", observations, raw_text=record).status == "confirmed"
    assert assess_claim("拿到 3 根铜线", observations, raw_text=record).status == "confirmed"
    assert assess_claim("拿到 2 个铜线", observations, raw_text=record).status == "contradicted"
    wrong_item = assess_claim("拿到 2 个金锭", observations, raw_text=record)
    assert wrong_item is not None and wrong_item.status == "partial"
    assert "换回执里的物品名" in (wrong_item.reason or "")


def test_chinese_claim_name_needs_matching_name_in_receipt_or_purpose() -> None:
    """纯英文物品 ID 不能把中文名不符的声明确认成已获得；目的里带中文名才可核对。"""
    record = "这次经 smelt 拿到 2 个minecraft:iron_ingot"
    observations = parse_evidence(record, event_type="task_succeeded")
    wrong = assess_claim("拿到 2 个金锭", observations, raw_text=record)
    assert wrong is not None and wrong.status != "confirmed"
    right = assess_claim("拿到 2 个铁锭", observations, raw_text=record, purpose="把粗铁炼成铁锭")
    assert right is not None and right.status == "confirmed"


def test_chinese_alias_without_match_gets_soft_guidance() -> None:
    """中文别名对不上（栏柱 vs 橡木栅栏）走软指引不再硬拒：这类叫法差异与真捏造词面无法区分。"""
    record = "拿到了 2 个橡木栅栏"
    observations = parse_evidence(record, event_type="task_succeeded")
    assessment = assess_claim("拿到 2 根栏柱", observations, raw_text=record)
    assert assessment is not None
    assert assessment.status == "partial"
    assert "换回执里的物品名" in (assessment.reason or "")


def test_english_id_claim_mismatch_keeps_hard_conflict() -> None:
    """英文注册 ID 声明对不上回执仍是硬冲突：词面可判，真捏造不因软指引漏出。"""
    record = "这次经 smelt 拿到 2 个minecraft:iron_ingot"
    observations = parse_evidence(record, event_type="task_succeeded")
    assessment = assess_claim("拿到 2 个minecraft:gold_ingot", observations, raw_text=record)
    assert assessment is not None
    assert assessment.status == "contradicted"
    assert assessment.reason == "回执里的物品与声明不一致"


def test_self_observation_binds_count_to_item_and_does_not_double_count_mainhand() -> None:
    """主手与背包合并读数要按物品绑定数量，同一个铜线不能主手再加一次。"""
    message = format_self_observation(
        inventory=[
            {"item": "minecraft:bread", "name": "面包", "count": 5},
            {"item": "createaddition:copper_wire", "name": "铜线", "count": 2},
        ],
        mainhand="createaddition:copper_wire",
    )
    observations = parse_evidence(message, event_type="inventory_observed")
    assert assess_claim("背包里有 2 根铜线", observations, raw_text=message).status == "confirmed"
    assert assess_claim("背包里有 1 个面包", observations, raw_text=message).status == "contradicted"
    assert assess_claim("背包里有 3 根铜线", observations, raw_text=message).status == "contradicted"


def test_multi_object_and_machine_claims_need_matching_subject() -> None:
    """一条局部记录不能确认多对象/多状态或另一台机器的产物。"""
    conn = parse_evidence("接通一台抽水机", event_type="milestone")
    assert assess_claim("两台抽水机都接通了", conn, raw_text="接通一台抽水机").status != "confirmed"
    assert assess_claim("接通一台抽水机", conn, raw_text="接通一台抽水机").status == "confirmed"

    wall = parse_evidence("西墙砌好了", event_type="milestone")
    assert assess_claim("西墙砌好了，东墙也装上了门", wall, raw_text="西墙砌好了").status != "confirmed"

    press = parse_evidence("轧机压出 2 根铜线", event_type="task_succeeded")
    assert assess_claim("冲压机压出两根铜线", press, raw_text="轧机压出 2 根铜线").status != "confirmed"
