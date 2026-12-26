"""解说要点证据核对、计划一致性与已播事实纠偏提醒。"""

from __future__ import annotations

from src.agents.minecraft.statement_guard import OutspokenClaimLedger, review_commentary


def test_commentary_rejects_weak_evidence_claims_for_connection_water_and_production() -> None:
    assert review_commentary("漏斗已经接上了", evidence_texts=["摆放了漏斗"]) is not None
    assert review_commentary("机器已经进水了", evidence_texts=["桶变空了"]) is not None
    assert review_commentary("机器有电，已经正常生产了", evidence_texts=["供电成功，机器通电"]) is not None
    assert review_commentary("已经炼出 4 块铁锭", evidence_texts=["熔炉交互成功，生效 1 次"]) is not None

    assert review_commentary("漏斗已经接通了", evidence_texts=["连接成功：漏斗已接通"]) is None
    assert review_commentary("机器进水了", evidence_texts=["机器进水确认"]) is None
    assert review_commentary("已经炼出 4 块铁锭", evidence_texts=["经 smelt 炼出 4 块铁锭"]) is None
    assert review_commentary("准备把漏斗接上", evidence_texts=[]) is None


def test_commentary_rejects_stale_death_plan_when_actual_step_is_travel() -> None:
    stale = review_commentary(
        "我直接死回营地床边",
        evidence_texts=[],
        step_goals=["maicraft:travel"],
    )
    assert stale is not None and "不属于" not in stale
    assert (
        review_commentary(
            "我直接死回营地床边",
            evidence_texts=[],
            step_goals=["maicraft:suicide"],
        )
        is None
    )
    assert review_commentary("我直接死回营地床边", evidence_texts=[], step_goals=[]) is None
    assert (
        review_commentary(
            "我直接死回营地床边",
            evidence_texts=[],
            step_goals=[],
            active_goals=["maicraft:travel"],
        )
        is not None
    )
    assert (
        review_commentary(
            "已经重生回到营地了",
            evidence_texts=[],
            step_goals=[],
            recent_death=False,
        )
        is not None
    )


def test_commentary_blocks_s100_water_and_s104_funnel_claims_until_real_evidence() -> None:
    """S100 桶变空不能证机器进水；S104 放置漏斗只证明放上，不证明贴合/接通。"""
    bucket_only = "water_bucket 未放进方块，拆解/转化成 minecraft:bucket ×1"
    assert review_commentary("水已经灌进电解分离器，能接流体了", evidence_texts=[bucket_only]) is not None
    assert review_commentary("机器已经进水了", evidence_texts=[bucket_only]) is not None
    assert review_commentary("水通了", evidence_texts=["流体进了它，没倒在地上，桶空了留在手上"]) is None

    funnel_place = "build：把安山漏斗装在工作盆南面（-339,66,68），facing=south、extracting=false"
    assert review_commentary("进料漏斗总算装到工作盆南面了", evidence_texts=[funnel_place]) is None
    assert review_commentary("漏斗已经接通了", evidence_texts=[funnel_place]) is not None
    assert review_commentary("网络通了", evidence_texts=["已经接着，机器在转；stress=352.0/512.0"]) is None
    assert review_commentary("机器有电，已经正常生产了", evidence_texts=[funnel_place]) is not None


def test_outspoken_claim_correction_only_for_real_contradiction_once() -> None:
    ledger = OutspokenClaimLedger()
    ledger.record_spoken("经 smelt 炼出 4 块铁锭", at_ms=1_000)
    notices = ledger.scan_evidence(["经 smelt 炼出 2 块铁锭"], now_ms=2_000)
    assert len(notices) == 1 and "correction=True" in notices[0]
    assert ledger.scan_evidence(["经 smelt 炼出 2 块铁锭"], now_ms=3_000) == []

    # 纯持有数量随消耗变化属于状态变化，不当作需要纠偏的已播错误
    hold_ledger = OutspokenClaimLedger()
    hold_ledger.record_spoken("背包里有 4 根铜线", at_ms=1_000)
    assert hold_ledger.scan_evidence(["身上现在有 2 根铜线"], now_ms=2_000) == []

    # 更正后不再对旧要点重复提醒
    ledger.record_spoken("经 smelt 炼出 5 块铁锭", at_ms=3_000)
    ledger.record_spoken("刚到营地", at_ms=4_000, correction=True)
    assert ledger.scan_evidence(["经 smelt 炼出 1 块铁锭"], now_ms=5_000) == []


def test_outspoken_claim_ledger_notices_explicit_water_and_placement_denials_once() -> None:
    """后续现场明确否定进水/贴合时提醒一次自然更正；同一错误不重复提醒。"""
    water = OutspokenClaimLedger()
    water.record_spoken("刚把水灌进电解分离器，能接流体了", at_ms=1_000)
    notices = water.scan_evidence(["只差给电解分离器灌水，我正挪过去"], now_ms=2_000)
    assert len(notices) == 1 and "correction=True" in notices[0]
    assert water.scan_evidence(["只差给电解分离器灌水"], now_ms=3_000) == []

    funnel = OutspokenClaimLedger()
    funnel.record_spoken("进料漏斗总算装到工作盆南面了", at_ms=1_000)
    notices = funnel.scan_evidence(["那只安山漏斗是孤零零悬在水上的，根本没贴着搅拌盆侧面"], now_ms=2_000)
    assert len(notices) == 1 and "没有贴住" in notices[0]
    assert funnel.scan_evidence(["根本没贴着搅拌盆侧面"], now_ms=3_000) == []


def test_commentary_allows_negation_question_hypothesis_reported_and_plan_language() -> None:
    """尚未接通、疑问、假设、转述他人与计划表达不按已完成宣称拒回。"""
    funnel_place = "build：把安山漏斗装在工作盆南面（-339,66,68），facing=south、extracting=false"
    for text in (
        "漏斗还没接通",
        "漏斗接通了吗？",
        "如果漏斗接通了，机器就能转了",
        "接下来打算把漏斗接上，线材已经备好了",
        "小百合说漏斗已经接通了",
        "玩家甲说他帮我把漏斗接通了",
        "机器没进水",
    ):
        assert review_commentary(text, evidence_texts=[funnel_place]) is None, text


def test_commentary_rejects_negative_or_unrelated_water_production_evidence() -> None:
    """进水/生产门槛不接受否定句、空桶放置或别台机器的产物当证据。"""
    assert review_commentary("机器已经进水了", evidence_texts=["没有把水灌进去"]) is not None
    assert review_commentary("机器已经进水了", evidence_texts=["已把空水桶放在地上"]) is not None
    assert review_commentary("压机已经正常生产了", evidence_texts=["经 craft 做出 1 个木箱"]) is not None
    assert review_commentary("机器已经正常生产了", evidence_texts=["这次没有炼出钢锭"]) is not None
    assert review_commentary("机器正在正常生产", evidence_texts=[]) is not None
    assert review_commentary("西墙砌好了，东墙也装上了门", evidence_texts=["西墙砌好了"]) is not None


def test_outspoken_claim_ledger_ignores_plans_and_mixed_produce_hold_receipts() -> None:
    """计划句不进入已播事实账本；持有数量受生产回执影响也不触发错误更正。"""
    plan_ledger = OutspokenClaimLedger()
    plan_ledger.record_spoken("准备把漏斗装好", at_ms=1_000)
    assert plan_ledger.scan_evidence(["漏斗没装上，悬空着"], now_ms=2_000) == []

    hold_ledger = OutspokenClaimLedger()
    hold_ledger.record_spoken("背包里有 4 根铜线", at_ms=1_000)
    mixed = "这次经 smelt 拿到 2 个createaddition:copper_wire，身上现在有 2 个"
    assert hold_ledger.scan_evidence([mixed], now_ms=2_000) == []


def test_displacing_an_item_into_water_is_not_machine_water_supply() -> None:
    assert review_commentary("现在正在把充能石英丢进水里转成水晶") is None
    assert review_commentary("碎片和金锭已经投进水边的工作盆了") is None
    assert review_commentary("水已经灌进电解分离器", evidence_texts=["桶变空了"]) is not None
