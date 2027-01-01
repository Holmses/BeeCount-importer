"""跨平台对账去重、退款冲正、余额宝收益按月折叠与银行余额闭环核验引擎。"""

from __future__ import annotations

import calendar
import re
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from typing import Dict, List, Optional, Set, Tuple

from classify import (
    classify_bank_direct,
    classify_expense_text,
    classify_third_party_neutral,
    load_manual_overrides,
    match_manual_override,
)
from config import ACCT_REIMBURSE, ACCT_WX_WALLET, ACCT_YUEBAO, AuditConfig
from parsers import ZERO, BankFileAudit, BankTx, ThirdPartyTx


@dataclass
class LedgerEntry:
    """统一总账分录（支持完整溯源与审计校验）。"""

    entry_id: str
    dt: datetime
    entry_type: str  # "支出" | "收入" | "转账" | "往来" | "退款冲抵"
    category: str
    sub_category: str
    amount: Decimal
    raw_amount: Decimal
    refunded_amount: Decimal = ZERO
    account: str = ""
    from_account: str = ""
    to_account: str = ""
    source: str = ""
    counterparty: str = ""
    item: str = ""
    remark: str = ""
    tags: List[str] = field(default_factory=list)
    order_id: str = ""
    orig_order_id: str = ""
    bank_tx_id: str = ""
    tp_tx_id: str = ""
    is_refund: bool = False
    is_interest_daily: bool = False
    is_unmatched_bank_payment: bool = False
    audit_status: str = "ACTIVE"
    bank_account_affected: str = ""
    bank_cashflow: Decimal = ZERO
    tp_status: str = ""

    @property
    def year(self) -> str:
        return self.dt.strftime("%Y")

    @property
    def month(self) -> str:
        return self.dt.strftime("%Y-%m")


@dataclass
class BankCoverageWindow:
    bank_account: str
    min_date: date
    max_date: date
    opening_balance: Decimal
    closing_balance: Decimal
    raw_total_in: Decimal
    raw_total_out: Decimal
    raw_net_change: Decimal
    tx_count: int
    matched_count: int = 0
    unmatched_direct_count: int = 0
    unmatched_payment_count: int = 0
    unmatched_payment_sum: Decimal = ZERO
    ledger_raw_cashflow_sum: Decimal = ZERO


@dataclass
class RefundLink:
    orig: LedgerEntry
    ref: LedgerEntry
    xref: Optional[LedgerEntry] = None


@dataclass
class ReconcileResult:
    all_entries: List[LedgerEntry]
    clean_entries: List[LedgerEntry]
    bank_audits: List[BankFileAudit]
    bank_windows: Dict[str, BankCoverageWindow]
    stats: Dict[str, object]
    refund_links: List[RefundLink] = field(default_factory=list)


def _tp_signed_impact_on_bank(tp: ThirdPartyTx) -> Optional[Decimal]:
    if tp.is_refund:
        return tp.amount
    if tp.direction == "支出":
        return -tp.amount
    if tp.direction == "收入":
        return tp.amount
    if tp.platform == "WECHAT":
        if tp.tx_type == "零钱提现":
            return tp.amount - tp.fee_amount
        if "理财通" in tp.tx_type or "零钱充值" in tp.tx_type:
            return tp.amount if ("赎回" in tp.tx_type or "转出" in tp.tx_type) else -tp.amount
    if tp.platform == "ALIPAY":
        if "转出到银行卡" in tp.item or "提现" in tp.item or "卖出" in tp.item or "赎回" in tp.item:
            return tp.amount
        if "花呗" in tp.item or "买入" in tp.item or "转入" in tp.item or "申购" in tp.item:
            return -tp.amount
    return None


def _bank_platform_hint(b: BankTx) -> str:
    txt = f"{b.summary} {b.counterparty} {b.remark}"
    if "支付宝" in txt or "蚂蚁" in txt or "余额宝" in txt:
        return "ALIPAY"
    if "财付通" in txt or "微信" in txt or "理财通" in txt:
        return "WECHAT"
    return ""


def _build_bank_coverage_windows(bank_txs: List[BankTx]) -> Dict[str, BankCoverageWindow]:
    by_acct: Dict[str, List[BankTx]] = defaultdict(list)
    for b in bank_txs:
        by_acct[b.bank_account].append(b)

    windows: Dict[str, BankCoverageWindow] = {}
    for acct, txs in by_acct.items():
        txs.sort(key=lambda x: (x.dt, x.seq))
        tot_in = sum((t.amount for t in txs if t.amount > ZERO), ZERO)
        tot_out = sum((-t.amount for t in txs if t.amount < ZERO), ZERO)
        open_bal = txs[0].balance - txs[0].amount
        close_bal = txs[-1].balance
        windows[acct] = BankCoverageWindow(
            bank_account=acct,
            min_date=txs[0].dt.date(),
            max_date=txs[-1].dt.date(),
            opening_balance=open_bal,
            closing_balance=close_bal,
            raw_total_in=tot_in,
            raw_total_out=tot_out,
            raw_net_change=tot_in - tot_out,
            tx_count=len(txs),
        )
    return windows


def reconcile_all(
    bank_txs: List[BankTx],
    bank_audits: List[BankFileAudit],
    wechat_txs: List[ThirdPartyTx],
    alipay_txs: List[ThirdPartyTx],
    cfg: AuditConfig,
) -> ReconcileResult:
    """主对账编排函数。"""
    overrides = load_manual_overrides(cfg.overrides_path)
    windows = _build_bank_coverage_windows(bank_txs)
    tracked_banks: Set[str] = set(windows.keys())

    # 纠正支付宝中偶发错标为“支出”的余额宝单次/自动转入
    for tp in alipay_txs:
        if tp.direction == "支出" and (
            tp.tx_type == "投资理财" or "余额宝-单次转入" in tp.item or "余额宝-自动转入" in tp.item
        ):
            tp.direction = "中性"

    tp_all: List[ThirdPartyTx] = sorted(wechat_txs + alipay_txs, key=lambda x: x.dt)

    tp_by_bank: Dict[str, List[int]] = defaultdict(list)
    tp_empty_pm_inv: List[int] = []
    # 若第三方支付方式缺少卡号尾号（如微信理财通仅写「工商银行储蓄卡」），且该行仅追踪一张卡，自动归并到该卡
    unique_bank_prefix: Dict[str, str] = {}
    prefix_groups: Dict[str, List[str]] = defaultdict(list)
    for b_acct in tracked_banks:
        base_name = re.sub(r"\(\d{4}\)$", "", b_acct)
        prefix_groups[base_name].append(b_acct)
    for base_name, accts in prefix_groups.items():
        if len(accts) == 1:
            unique_bank_prefix[base_name] = accts[0]

    for idx, tp in enumerate(tp_all):
        if tp.account not in tracked_banks and tp.account in unique_bank_prefix:
            tp.account = unique_bank_prefix[tp.account]
        if tp.account in tracked_banks:
            tp_by_bank[tp.account].append(idx)
        elif tp.platform == "ALIPAY" and tp.tx_type == "投资理财" and tp.pay_method_raw == "":
            tp_empty_pm_inv.append(idx)

    # =========================================================================
    # 阶段 1：银行流水 <-> 微信/支付宝 快捷支付交叉匹配（去重 + 信息补全）
    # =========================================================================
    matched_bank_to_tp: Dict[str, Tuple[int, str]] = {}
    matched_tp_to_bank: Dict[int, BankTx] = {}

    def try_match_pass(
        exact_amt_only: bool,
        time_sec_limit: int,
        day_limit_notime: int,
        allow_refund_wide: bool = False,
        allow_withdraw_fee: bool = False,
        allow_empty_pm_inv: bool = False,
    ) -> None:
        for b in bank_txs:
            if b.tx_id in matched_bank_to_tp or b.amount == ZERO:
                continue
            b_full = f"{b.summary} {b.counterparty} {b.counterparty_acct} {b.remark}"
            if any(k in b.summary for k in ("工资", "奖金", "利息", "结息", "银证转账", "报销款", "ATM取款", "卡存", "开户", "开换卡费", "个人结汇")):
                continue
            cp_last4 = b.counterparty_acct[-4:] if len(b.counterparty_acct) >= 4 else ""
            if (
                cp_last4 in cfg.external_credit_card_last4
                or b.counterparty_acct in cfg.external_credit_card_accounts
                or any(k in b_full for k in cfg.reserve_fund_keywords)
                or any(k in b_full for k in cfg.securities_keywords)
                or any(k in b_full for k in cfg.external_credit_keywords)
            ):
                continue

            acct = b.bank_account
            candidates = list(tp_by_bank.get(acct, []))
            if allow_empty_pm_inv and b.summary in ("理财", "金融付款", "消费") and b.amount < ZERO:
                candidates.extend(tp_empty_pm_inv)

            hint = _bank_platform_hint(b)
            best_idx: Optional[int] = None
            best_score: Tuple[int, float, float] = (999, 1e18, 1e18)
            best_reason = ""

            for tp_idx in candidates:
                if tp_idx in matched_tp_to_bank:
                    continue
                tp = tp_all[tp_idx]
                if hint and tp.platform != hint:
                    continue

                exp_impact = _tp_signed_impact_on_bank(tp)
                if exp_impact is None or (b.amount > ZERO) != (exp_impact > ZERO):
                    continue

                abs_b = abs(b.amount)
                abs_tp = tp.amount
                amt_diff = abs(abs_b - abs_tp)
                reason = ""

                if exact_amt_only:
                    if amt_diff <= Decimal("0.01"):
                        reason = "EXACT"
                    elif allow_withdraw_fee and tp.platform == "WECHAT" and tp.tx_type == "零钱提现" and b.amount > ZERO:
                        fee_est = abs_tp - abs_b
                        if ZERO <= fee_est <= max(Decimal("1.00"), (abs_tp * Decimal("0.002")).quantize(Decimal("0.01"))):
                            reason = f"WX_WITHDRAW_FEE({fee_est})"
                        else:
                            continue
                    else:
                        continue
                else:
                    if tp.has_promo_discount and ZERO < (abs_tp - abs_b) <= max(Decimal("50.00"), abs_tp * Decimal("0.5")):
                        reason = f"PROMO_DIFF({abs_tp - abs_b})"
                    else:
                        continue

                if b.has_time:
                    sec_diff = abs((tp.dt - b.dt).total_seconds())
                    limit = time_sec_limit
                    if allow_refund_wide and (tp.is_refund or b.summary in ("退款", "退货")):
                        limit = max(limit, 86400 * 7)
                    elif allow_refund_wide and (
                        "转出到银行卡" in tp.item or "提现" in tp.item or "赎回" in tp.item or tp.tx_type == "零钱提现"
                    ):
                        limit = max(limit, 86400 * 2)
                    if sec_diff > limit:
                        continue
                    time_metric = sec_diff
                else:
                    day_diff = abs((tp.dt.date() - b.dt.date()).days)
                    dlim = day_limit_notime
                    if allow_refund_wide and (tp.is_refund or "转出" in tp.item or "赎回" in tp.item):
                        dlim = max(dlim, 3)
                    if day_diff > dlim:
                        continue
                    time_metric = float(day_diff * 86400)

                plat_pen = 0 if (not hint or tp.platform == hint) else 1
                score = (plat_pen, float(amt_diff), time_metric)
                if score < best_score:
                    best_score = score
                    best_idx = tp_idx
                    best_reason = reason

            if best_idx is not None:
                matched_bank_to_tp[b.tx_id] = (best_idx, best_reason)
                matched_tp_to_bank[best_idx] = b

    try_match_pass(exact_amt_only=True, time_sec_limit=180, day_limit_notime=0, allow_withdraw_fee=True)
    try_match_pass(exact_amt_only=True, time_sec_limit=1800, day_limit_notime=1, allow_withdraw_fee=True)
    try_match_pass(exact_amt_only=False, time_sec_limit=600, day_limit_notime=1)
    try_match_pass(exact_amt_only=True, time_sec_limit=21600, day_limit_notime=2, allow_refund_wide=True, allow_withdraw_fee=True)
    try_match_pass(exact_amt_only=True, time_sec_limit=7200, day_limit_notime=1, allow_empty_pm_inv=True)

    # 合并付款（购物车多单同秒合单）匹配：如淘宝/饿了么/12306 多笔同时间戳订单在银行卡合并为 1 笔扣款
    merged_bank_ids: Set[str] = set()
    merged_tp_to_bank: Dict[int, BankTx] = {}
    for b in bank_txs:
        if b.tx_id in matched_bank_to_tp or b.amount >= ZERO:
            continue
        acct = b.bank_account
        hint = _bank_platform_hint(b)
        abs_b = abs(b.amount)

        # 按 (platform, 精确到秒的时间戳) 分组尚未匹配的同卡支出订单
        groups: Dict[Tuple[str, datetime], List[int]] = defaultdict(list)
        for tp_idx in tp_by_bank.get(acct, []):
            if tp_idx in matched_tp_to_bank or tp_idx in merged_tp_to_bank:
                continue
            tp = tp_all[tp_idx]
            if tp.direction != "支出" or tp.is_refund:
                continue
            if hint and tp.platform != hint:
                continue
            if b.has_time:
                if abs((tp.dt - b.dt).total_seconds()) > 600:
                    continue
            else:
                if abs((tp.dt.date() - b.dt.date()).days) > 1:
                    continue
            groups[(tp.platform, tp.dt)].append(tp_idx)

        # 查找合单总额精确等于银行单笔扣款金额的组（至少 2 笔子单）
        for (_plat, _gdt), idxs in groups.items():
            if len(idxs) < 2:
                continue
            grp_sum = sum((tp_all[i].amount for i in idxs), ZERO)
            if abs(grp_sum - abs_b) <= Decimal("0.01"):
                merged_bank_ids.add(b.tx_id)
                for i in idxs:
                    merged_tp_to_bank[i] = b
                break

    # =========================================================================
    # 阶段 2：构建统一总账分录
    # =========================================================================
    entries: List[LedgerEntry] = []
    entry_seq = 0

    def next_id(prefix: str) -> str:
        nonlocal entry_seq
        entry_seq += 1
        return f"{prefix}-{entry_seq:06d}"

    for idx, tp in enumerate(tp_all):
        matched_b = matched_tp_to_bank.get(idx)
        merged_b = merged_tp_to_bank.get(idx)
        linked_b = matched_b or merged_b
        src_label = f"{tp.platform}+{linked_b.bank_account[:4]}" if linked_b else tp.platform
        # 合并付款每条子单保留自身金额（合计等于 merged_b.amount），单笔匹配则锁定银行实扣额
        effective_amt = abs(matched_b.amount) if matched_b else tp.amount
        bank_acct_aff = linked_b.bank_account if linked_b else ""
        if matched_b:
            bank_cf = matched_b.amount
        elif merged_b:
            bank_cf = -tp.amount
        else:
            bank_cf = ZERO

        extra_note_parts = []
        tags = []
        if tp.has_promo_discount:
            tags.append("组合支付")
        if merged_b:
            tags.append("合并付款")
        if matched_b and abs(matched_b.amount) != tp.amount:
            diff = tp.amount - abs(matched_b.amount)
            if tp.tx_type == "零钱提现" and diff > ZERO:
                extra_note_parts.append(f"[提现原额¥{tp.amount}，到账¥{abs(matched_b.amount)}，手续费¥{diff}]")
            else:
                extra_note_parts.append(f"[订单¥{tp.amount}，银行实扣¥{abs(matched_b.amount)}，立减¥{diff}]")
        if tp.remark:
            extra_note_parts.append(tp.remark)

        desc_text = f"{tp.counterparty} {tp.item} {tp.tx_type} {tp.remark}".strip()

        if tp.is_refund:
            tags.append("退款")
            entries.append(
                LedgerEntry(
                    entry_id=next_id("REF"),
                    dt=tp.dt,
                    entry_type="退款冲抵",
                    category="退款冲抵",
                    sub_category="",
                    amount=effective_amt,
                    raw_amount=effective_amt,
                    account=tp.account,
                    source=src_label,
                    counterparty=tp.counterparty,
                    item=tp.item,
                    remark=" ".join(extra_note_parts).strip(),
                    tags=tags,
                    order_id=tp.order_id,
                    orig_order_id=tp.orig_order_id,
                    bank_tx_id=matched_b.tx_id if matched_b else "",
                    tp_tx_id=tp.tx_id,
                    is_refund=True,
                    bank_account_affected=bank_acct_aff,
                    bank_cashflow=bank_cf,
                    tp_status=tp.status,
                )
            )
            continue

        if tp.direction == "中性":
            res = classify_third_party_neutral(
                tp.platform, tp.account, tp.tx_type, tp.counterparty, tp.item, tp.status, tp.pay_method_raw
            )
            if not res:
                continue
            etype, cat, sub, from_a, to_a, ntags = res
            tags = list(dict.fromkeys(tags + ntags))
            is_daily_int = tp.platform == "ALIPAY" and "收益发放" in tp.item

            if matched_b and etype == "转账":
                if matched_b.amount < ZERO and (not from_a or from_a == ACCT_YUEBAO) and tp.pay_method_raw == "":
                    from_a = matched_b.bank_account
                elif matched_b.amount > ZERO and (not to_a or to_a == "银行卡"):
                    to_a = matched_b.bank_account

            entries.append(
                LedgerEntry(
                    entry_id=next_id("INT" if is_daily_int else "TRF"),
                    dt=tp.dt,
                    entry_type=etype,
                    category=cat,
                    sub_category=sub,
                    amount=effective_amt,
                    raw_amount=effective_amt,
                    account=tp.account if etype == "收入" else "",
                    from_account=from_a if etype == "转账" else "",
                    to_account=to_a if etype == "转账" else "",
                    source=src_label,
                    counterparty=tp.counterparty,
                    item=tp.item,
                    remark=" ".join(extra_note_parts).strip(),
                    tags=tags,
                    order_id=tp.order_id,
                    bank_tx_id=matched_b.tx_id if matched_b else "",
                    tp_tx_id=tp.tx_id,
                    is_interest_daily=is_daily_int,
                    bank_account_affected=bank_acct_aff,
                    bank_cashflow=bank_cf,
                    tp_status=tp.status,
                )
            )

            fee = tp.fee_amount
            if matched_b and tp.tx_type == "零钱提现" and (tp.amount - abs(matched_b.amount)) > ZERO:
                fee = tp.amount - abs(matched_b.amount)
            if tp.tx_type == "零钱提现" and fee > ZERO:
                entries.append(
                    LedgerEntry(
                        entry_id=next_id("FEE"),
                        dt=tp.dt,
                        entry_type="支出",
                        category="生活缴费",
                        sub_category="提现手续费",
                        amount=fee,
                        raw_amount=fee,
                        account=ACCT_WX_WALLET,
                        source=tp.platform,
                        counterparty="微信零钱提现手续费",
                        item=f"提现至{tp.account}手续费",
                        remark="",
                        tags=["手续费"],
                        order_id=f"{tp.order_id}#FEE" if tp.order_id else "",
                        tp_tx_id=tp.tx_id,
                    )
                )
            continue

        if tp.direction == "支出":
            is_reserve_out = any(k in desc_text for k in cfg.reserve_fund_keywords)
            is_reimb_out = any(k.lower() in desc_text.lower() for k in cfg.reimbursable_expense_keywords)
            if is_reserve_out or is_reimb_out:
                cat_out = "备用金往来" if is_reserve_out else "公司垫付"
                entries.append(
                    LedgerEntry(
                        entry_id=next_id("RMB"),
                        dt=tp.dt,
                        entry_type="往来",
                        category=cat_out,
                        sub_category="",
                        amount=effective_amt,
                        raw_amount=effective_amt,
                        from_account=tp.account,
                        to_account=ACCT_REIMBURSE,
                        source=src_label,
                        counterparty=tp.counterparty,
                        item=tp.item,
                        remark=" ".join(extra_note_parts).strip(),
                        tags=list(dict.fromkeys(tags + [cat_out])),
                        order_id=tp.order_id,
                        bank_tx_id=linked_b.tx_id if linked_b else "",
                        tp_tx_id=tp.tx_id,
                        bank_account_affected=bank_acct_aff,
                        bank_cashflow=bank_cf,
                        tp_status=tp.status,
                    )
                )
                continue

            cat, sub = classify_expense_text(
                desc_text,
                cfg,
                alipay_cat=tp.tx_type if tp.platform == "ALIPAY" else "",
                wechat_type=tp.tx_type if tp.platform == "WECHAT" else "",
            )
            if "红包" in tp.tx_type:
                tags.append("红包")
            entries.append(
                LedgerEntry(
                    entry_id=next_id("EXP"),
                    dt=tp.dt,
                    entry_type="支出",
                    category=cat,
                    sub_category=sub,
                    amount=effective_amt,
                    raw_amount=effective_amt,
                    account=tp.account,
                    source=src_label,
                    counterparty=tp.counterparty,
                    item=tp.item,
                    remark=" ".join(extra_note_parts).strip(),
                    tags=list(dict.fromkeys(tags)),
                    order_id=tp.order_id,
                    bank_tx_id=linked_b.tx_id if linked_b else "",
                    tp_tx_id=tp.tx_id,
                    bank_account_affected=bank_acct_aff,
                    bank_cashflow=bank_cf,
                    tp_status=tp.status,
                )
            )
            continue

        if tp.direction == "收入":
            if any(k in desc_text for k in cfg.reserve_fund_keywords) or any(k in desc_text for k in cfg.reimbursement_keywords):
                is_res = any(k in desc_text for k in cfg.reserve_fund_keywords)
                cat_w = "备用金往来" if is_res else "公司报销"
                entries.append(
                    LedgerEntry(
                        entry_id=next_id("RMB"),
                        dt=tp.dt,
                        entry_type="往来",
                        category=cat_w,
                        sub_category="",
                        amount=effective_amt,
                        raw_amount=effective_amt,
                        from_account=ACCT_REIMBURSE,
                        to_account=tp.account,
                        source=src_label,
                        counterparty=tp.counterparty,
                        item=tp.item,
                        remark=" ".join(extra_note_parts).strip(),
                        tags=list(dict.fromkeys(tags + [cat_w])),
                        order_id=tp.order_id,
                        bank_tx_id=matched_b.tx_id if matched_b else "",
                        tp_tx_id=tp.tx_id,
                        bank_account_affected=bank_acct_aff,
                        bank_cashflow=bank_cf,
                        tp_status=tp.status,
                    )
                )
                continue

            if "红包" in tp.tx_type or "红包" in tp.item:
                cat, sub = "红包转账", "红包"
                tags.append("红包")
            elif "转账" in tp.tx_type or "群收款" in tp.tx_type or "二维码收款" in tp.tx_type or "转账" in tp.item:
                cat, sub = "红包转账", "个人转账"
            else:
                cat, sub = "其他收入", tp.tx_type
            entries.append(
                LedgerEntry(
                    entry_id=next_id("INC"),
                    dt=tp.dt,
                    entry_type="收入",
                    category=cat,
                    sub_category=sub,
                    amount=effective_amt,
                    raw_amount=effective_amt,
                    account=tp.account,
                    source=src_label,
                    counterparty=tp.counterparty,
                    item=tp.item,
                    remark=" ".join(extra_note_parts).strip(),
                    tags=list(dict.fromkeys(tags)),
                    order_id=tp.order_id,
                    bank_tx_id=matched_b.tx_id if matched_b else "",
                    tp_tx_id=tp.tx_id,
                    bank_account_affected=bank_acct_aff,
                    bank_cashflow=bank_cf,
                    tp_status=tp.status,
                )
            )

    for b in bank_txs:
        if b.tx_id in matched_bank_to_tp or b.tx_id in merged_bank_ids:
            windows[b.bank_account].matched_count += 1
            continue
        if b.amount == ZERO:
            entries.append(
                LedgerEntry(
                    entry_id=next_id("OPEN"),
                    dt=b.dt,
                    entry_type="转账",
                    category="开户",
                    sub_category="",
                    amount=ZERO,
                    raw_amount=ZERO,
                    account=b.bank_account,
                    source=b.bank_account[:4],
                    counterparty=b.counterparty,
                    item=b.summary,
                    remark=b.remark,
                    bank_tx_id=b.tx_id,
                    audit_status="ZERO_OPEN",
                    bank_account_affected=b.bank_account,
                    bank_cashflow=ZERO,
                )
            )
            continue

        etype, cat, sub, from_a, to_a, btags = classify_bank_direct(
            bank_account=b.bank_account,
            amount_positive=(b.amount > ZERO),
            summary=b.summary,
            channel=b.channel,
            counterparty=b.counterparty,
            counterparty_acct=b.counterparty_acct,
            remark=b.remark,
            cfg=cfg,
        )
        is_bank_refund = b.amount > ZERO and b.summary in ("退款", "退货")
        is_unmatched_pay = "未匹配快捷支付" in btags

        if is_unmatched_pay:
            windows[b.bank_account].unmatched_payment_count += 1
            windows[b.bank_account].unmatched_payment_sum += abs(b.amount)
        else:
            windows[b.bank_account].unmatched_direct_count += 1

        src_code = "ICBC" if "工商" in b.bank_account else ("BOC" if "中国银行" in b.bank_account else "NINGBO")
        item_desc = b.summary
        if b.counterparty and b.counterparty not in item_desc:
            item_desc = f"{b.summary}-{b.counterparty}"

        entries.append(
            LedgerEntry(
                entry_id=next_id("BNK"),
                dt=b.dt,
                entry_type="退款冲抵" if is_bank_refund else etype,
                category="退款冲抵" if is_bank_refund else cat,
                sub_category=sub,
                amount=abs(b.amount),
                raw_amount=abs(b.amount),
                account=b.bank_account if etype in ("支出", "收入") or is_bank_refund else "",
                from_account=from_a if etype in ("转账", "往来") else "",
                to_account=to_a if etype in ("转账", "往来") else "",
                source=src_code,
                counterparty=b.counterparty or b.channel,
                item=item_desc,
                remark=b.remark or f"渠道:{b.channel}",
                tags=btags,
                bank_tx_id=b.tx_id,
                is_refund=is_bank_refund,
                is_unmatched_bank_payment=is_unmatched_pay,
                bank_account_affected=b.bank_account,
                bank_cashflow=b.amount,
            )
        )

    # =========================================================================
    # 阶段 3：手工覆写（自动处理 支出/收入 <-> 往来 的账户方向转换）
    # =========================================================================
    override_applied = 0
    for e in entries:
        if e.audit_status != "ACTIVE":
            continue
        full_txt = f"{e.counterparty} {e.item} {e.remark}"
        ov = match_manual_override(overrides, e.entry_id, e.order_id, full_txt)
        if ov:
            old_type = e.entry_type
            new_type = ov.get("entry_type") or old_type
            if new_type == "往来" and old_type in ("支出", "收入") and e.account:
                if old_type == "支出":
                    e.from_account = e.account
                    e.to_account = ACCT_REIMBURSE
                else:
                    e.from_account = ACCT_REIMBURSE
                    e.to_account = e.account
                e.account = ""
            elif new_type in ("支出", "收入", "退款冲抵") and old_type in ("往来", "转账"):
                e.account = e.from_account if e.from_account != ACCT_REIMBURSE else e.to_account
                e.from_account = ""
                e.to_account = ""
            e.entry_type = new_type
            if ov.get("category"):
                e.category = ov["category"]
            if ov.get("sub_category"):
                e.sub_category = ov["sub_category"]
            if ov.get("remark_append"):
                e.remark = f"{e.remark} {ov['remark_append']}".strip()
            e.tags = list(dict.fromkeys(e.tags + ["手工覆写"]))
            override_applied += 1

    # =========================================================================
    # 阶段 4：退款自动冲正
    # =========================================================================
    refund_stats = {
        "total_refund_rows": 0,
        "total_refund_amount": ZERO,
        "full_offset_pairs": 0,
        "partial_offset_refunds": 0,
        "unmatched_refunds": 0,
        "unmatched_refund_amount": ZERO,
    }

    exp_by_order: Dict[str, List[LedgerEntry]] = defaultdict(list)
    active_expenses: List[LedgerEntry] = []
    refund_entries: List[LedgerEntry] = []

    for e in entries:
        if e.audit_status != "ACTIVE":
            continue
        if e.is_refund:
            refund_entries.append(e)
        elif e.entry_type == "支出":
            active_expenses.append(e)
            if e.order_id:
                exp_by_order[e.order_id].append(e)

    refund_stats["total_refund_rows"] = len(refund_entries)
    refund_stats["total_refund_amount"] = sum((r.amount for r in refund_entries), ZERO)

    cross_account_refund_transfers: List[LedgerEntry] = []
    refund_links: List[RefundLink] = []

    def apply_refund_to_expense(orig: LedgerEntry, ref: LedgerEntry) -> None:
        orig.refunded_amount += ref.amount
        if abs(orig.raw_amount - orig.refunded_amount) <= Decimal("0.01"):
            orig.amount = ZERO
            orig.audit_status = "OFFSET_FULL"
            ref.audit_status = "OFFSET_FULL"
            orig.remark = f"{orig.remark} [已全额退款冲抵 ¥{orig.refunded_amount}]".strip()
            ref.remark = f"{ref.remark} [冲抵原记录 {orig.entry_id}]".strip()
            refund_stats["full_offset_pairs"] += 1
        else:
            orig.amount = (orig.raw_amount - orig.refunded_amount).quantize(Decimal("0.01"))
            ref.audit_status = "OFFSET_PARTIAL_REFUND"
            orig.tags = list(dict.fromkeys(orig.tags + ["部分退款已冲减"]))
            orig.remark = re.sub(r"\s*\[原¥[\d.]+，已退¥[\d.]+，净¥[\d.]+\]", "", orig.remark)
            orig.remark = f"{orig.remark} [原¥{orig.raw_amount}，已退¥{orig.refunded_amount}，净¥{orig.amount}]".strip()
            ref.remark = f"{ref.remark} [冲减原记录 {orig.entry_id}]".strip()
            refund_stats["partial_offset_refunds"] += 1

        # 若原付款账户与退款到账账户不同（如工行付款、退款退进微信零钱），补记一笔跨账户内部转账，确保两张账户余额同时 ¥0.00 精准闭环
        xref_entry: Optional[LedgerEntry] = None
        if orig.account and ref.account and orig.account != ref.account:
            xref_entry = LedgerEntry(
                entry_id=next_id("XREF"),
                dt=ref.dt,
                entry_type="转账",
                category="内部转账",
                sub_category="跨账户退款划转",
                amount=ref.amount,
                raw_amount=ref.amount,
                from_account=orig.account,
                to_account=ref.account,
                source=ref.source,
                counterparty=ref.counterparty or orig.counterparty,
                item=f"跨账户退款划转（原{orig.account}付款，退至{ref.account}）",
                remark=f"对应原单 {orig.entry_id} 与退款 {ref.entry_id}",
                tags=["跨账户退款"],
                audit_status="ACTIVE",
            )
            cross_account_refund_transfers.append(xref_entry)

        refund_links.append(RefundLink(orig=orig, ref=ref, xref=xref_entry))

    # 4A. 支付宝精确原单号冲正
    for ref in refund_entries:
        if ref.audit_status != "ACTIVE":
            continue
        if ref.orig_order_id and ref.orig_order_id in exp_by_order:
            candidates = [
                e
                for e in exp_by_order[ref.orig_order_id]
                if e.audit_status == "ACTIVE" and (e.raw_amount - e.refunded_amount) + Decimal("0.01") >= ref.amount
            ]
            if candidates:
                apply_refund_to_expense(candidates[0], ref)

    # 4B. 微信退款智能配对（支持商户退款与“转账-退款”对方为 "/"）
    for ref in refund_entries:
        if ref.audit_status != "ACTIVE" or not ref.source.startswith("WECHAT"):
            continue
        best_orig: Optional[LedgerEntry] = None
        best_rank = (999, 1e18)
        cp_r = ref.counterparty.replace("平台商户", "").strip()
        is_transfer_ref = cp_r in ("", "/") or "转账" in ref.item or "退还" in ref.tp_status

        for orig in active_expenses:
            if orig.audit_status != "ACTIVE" or not orig.source.startswith("WECHAT"):
                continue
            remaining = orig.raw_amount - orig.refunded_amount
            if remaining + Decimal("0.01") < ref.amount:
                continue
            dt_diff = (ref.dt - orig.dt).total_seconds()
            if dt_diff < -300 or dt_diff > 86400 * 90:
                continue

            has_ref_status = "退款" in orig.tp_status or "退还" in orig.tp_status
            exact_full = abs(remaining - ref.amount) <= Decimal("0.01")
            cp_o = orig.counterparty.replace("平台商户", "").strip()
            same_cp = bool(cp_r and cp_r != "/" and cp_o and (cp_r == cp_o or cp_r in cp_o or cp_o in cp_r))

            if same_cp:
                rank = (
                    0 if (has_ref_status and exact_full) else (1 if has_ref_status else (2 if exact_full else 3)),
                    abs(dt_diff),
                )
            elif is_transfer_ref and has_ref_status and exact_full and dt_diff <= 86400 * 7:
                rank = (1, abs(dt_diff))
            else:
                continue

            if rank < best_rank:
                best_rank = rank
                best_orig = orig
        if best_orig is not None:
            apply_refund_to_expense(best_orig, ref)

    # 4C. 银行直退配对同卡同金额未匹配支出
    for ref in refund_entries:
        if ref.audit_status != "ACTIVE" or ref.source not in ("ICBC", "BOC", "NINGBO"):
            continue
        best_orig = None
        best_diff = 1e18
        for orig in active_expenses:
            if orig.audit_status != "ACTIVE" or orig.source != ref.source:
                continue
            if orig.bank_account_affected != ref.bank_account_affected:
                continue
            remaining = orig.raw_amount - orig.refunded_amount
            if abs(remaining - ref.amount) > Decimal("0.01"):
                continue
            dt_diff = (ref.dt - orig.dt).total_seconds()
            if -300 <= dt_diff <= 86400 * 90 and dt_diff < best_diff:
                best_diff = dt_diff
                best_orig = orig
        if best_orig is not None:
            apply_refund_to_expense(best_orig, ref)

    for ref in refund_entries:
        if ref.audit_status == "ACTIVE":
            ref.tags = list(dict.fromkeys(ref.tags + ["未匹配原单退款"]))
            refund_stats["unmatched_refunds"] += 1
            refund_stats["unmatched_refund_amount"] += ref.amount

    # =========================================================================
    # 阶段 5：余额宝 0.01 元日收益按月折叠为 1 条
    # =========================================================================
    interest_by_month: Dict[str, List[LedgerEntry]] = defaultdict(list)
    for e in entries:
        if e.audit_status == "ACTIVE" and e.is_interest_daily:
            interest_by_month[e.month].append(e)

    folded_interest_entries: List[LedgerEntry] = []
    folded_raw_count = 0
    for ym, items in sorted(interest_by_month.items()):
        total_int = sum((x.amount for x in items), ZERO)
        for x in items:
            x.audit_status = "FOLDED_INTEREST"
        folded_raw_count += len(items)
        y_i, m_i = map(int, ym.split("-"))
        last_day = calendar.monthrange(y_i, m_i)[1]
        folded_interest_entries.append(
            LedgerEntry(
                entry_id=next_id("INTM"),
                dt=datetime(y_i, m_i, last_day, 23, 59, 0),
                entry_type="收入",
                category="利息收益",
                sub_category="余额宝收益",
                amount=total_int,
                raw_amount=total_int,
                account=ACCT_YUEBAO,
                source="ALIPAY",
                counterparty="余额宝",
                item=f"余额宝月度收益汇总（{ym}，共{len(items)}笔）",
                remark="已自动按月汇总每日收益",
                tags=["余额宝月度汇总"],
                audit_status="ACTIVE",
            )
        )

    all_entries = entries + folded_interest_entries + cross_account_refund_transfers
    all_entries.sort(key=lambda x: (x.dt, x.entry_id))
    clean_entries = [e for e in all_entries if e.audit_status == "ACTIVE" and e.amount > ZERO]

    # =========================================================================
    # 阶段 6：银行卡余额闭环数学验算
    # =========================================================================
    for acct, win in windows.items():
        win.ledger_raw_cashflow_sum = sum(
            (e.bank_cashflow for e in entries if e.bank_account_affected == acct and e.bank_tx_id),
            ZERO,
        )

    stats = {
        "bank_tx_total": len(bank_txs),
        "bank_matched_to_tp": len(matched_bank_to_tp) + len(merged_bank_ids),
        "wechat_tx_total": len(wechat_txs),
        "alipay_tx_total": len(alipay_txs),
        "override_applied": override_applied,
        "folded_interest_raw_rows": folded_raw_count,
        "folded_interest_monthly_rows": len(folded_interest_entries),
        "clean_entry_count": len(clean_entries),
        "refund_stats": refund_stats,
    }

    return ReconcileResult(
        all_entries=all_entries,
        clean_entries=clean_entries,
        bank_audits=bank_audits,
        bank_windows=windows,
        stats=stats,
        refund_links=refund_links,
    )


def build_incremental_entries(
    res: ReconcileResult,
    since_dt: datetime,
    until_dt: datetime,
) -> Tuple[List[LedgerEntry], Dict[str, object]]:
    """从全量对账结果中提取 [since_dt, until_dt] 增量分录（具备跨期退款与收益折叠的严格余额守恒保护）。

    核心守恒定理（任意按时间无缝切分的多批增量导入之和，与全量一次性导入的每个账户余额误差恒为 ¥0.00）：
      1. 同期内退款（原单与退款均在窗口内）：沿用全量冲抵结果（含跨账户 XREF 转账）。
      2. 跨期退回（原单在窗口外、退款在窗口内）：原单已在前期导入（或将在后期导入），本期不能吞掉退款，
         也不能重复扣减原账户（丢弃对应 XREF），而是将退款保留为 1 笔「退款冲抵（收入/退款）」入账至实际收款账户。
      3. 跨期未退（原单在窗口内、退款在窗口外）：本期按窗口内已发生的退款重新计算原单净额，不提前扣除窗口外退款。
      4. 余额宝月度收益折叠：若某月全部日收益均落在窗口内，沿用 INTM 月汇总；若为月中切分，仅汇总窗口内日收益。
    """

    def in_window(dt: datetime) -> bool:
        return since_dt <= dt <= until_dt

    # 1. 分析退款配对关系
    links_by_orig: Dict[str, List[RefundLink]] = defaultdict(list)
    skip_xref_ids: Set[str] = set()
    cross_period_refunds: List[LedgerEntry] = []

    for link in res.refund_links:
        links_by_orig[link.orig.entry_id].append(link)
        orig_in = in_window(link.orig.dt)
        ref_in = in_window(link.ref.dt)
        if ref_in and not orig_in:
            # 跨期退款落入本期：丢弃跨账户 XREF，直接将退款作为本期退款收入入账至 ref.account
            if link.xref is not None:
                skip_xref_ids.add(link.xref.entry_id)
            orig_day = link.orig.dt.strftime("%Y-%m-%d")
            clean_rem = re.sub(r"\s*\[冲[抵减]原记录 [^\]]+\]", "", link.ref.remark).strip()
            new_rem = f"{clean_rem} [跨期退款保留入账，原单 {orig_day} {link.orig.entry_id}]".strip()
            cross_period_refunds.append(
                replace(
                    link.ref,
                    entry_type="退款冲抵",
                    category="退款冲抵",
                    sub_category="跨期退款入账",
                    amount=link.ref.amount,
                    audit_status="ACTIVE",
                    remark=new_rem,
                    tags=list(dict.fromkeys(link.ref.tags + ["跨期退款"])),
                )
            )

    # 2. 处理余额宝月度收益折叠（兼容整月与月中切分）
    folded_daily_by_month: Dict[str, List[LedgerEntry]] = defaultdict(list)
    for e in res.all_entries:
        if e.audit_status == "FOLDED_INTEREST" and e.is_interest_daily:
            folded_daily_by_month[e.month].append(e)

    partial_interest_months: Set[str] = set()
    partial_interest_entries: List[LedgerEntry] = []
    for ym, items in sorted(folded_daily_by_month.items()):
        in_items = [x for x in items if in_window(x.dt)]
        y_i, m_i = map(int, ym.split("-"))
        last_day = calendar.monthrange(y_i, m_i)[1]
        intm_dt = datetime(y_i, m_i, last_day, 23, 59, 0)
        if len(in_items) == len(items) and in_window(intm_dt):
            continue
        partial_interest_months.add(ym)
        if in_items:
            tot_int = sum((x.amount for x in in_items), ZERO)
            if tot_int > ZERO:
                max_dt = max(x.dt for x in in_items)
                partial_interest_entries.append(
                    LedgerEntry(
                        entry_id=f"INTM-PART-{ym}",
                        dt=max_dt,
                        entry_type="收入",
                        category="利息收益",
                        sub_category="余额宝收益",
                        amount=tot_int,
                        raw_amount=tot_int,
                        account=ACCT_YUEBAO,
                        source="ALIPAY",
                        counterparty="余额宝",
                        item=f"余额宝区间收益汇总（{ym}，共{len(in_items)}笔）",
                        remark="区间增量汇总每日收益",
                        tags=["余额宝区间汇总"],
                        audit_status="ACTIVE",
                    )
                )

    # 3. 收集窗口内所有常规有效分录 + 跨期原单净额还原
    inc_entries: List[LedgerEntry] = []
    restored_orig_count = 0
    restored_orig_amount = ZERO

    for e in res.all_entries:
        if e.entry_id in skip_xref_ids:
            continue
        # 跳过已被部分区间替换的整月 INTM
        if e.entry_id.startswith("INTM-") and e.month in partial_interest_months:
            continue

        # 带有退款关联的原支出单（可能因窗口外退款而被标记为 OFFSET_FULL 或提前扣减）
        if e.entry_id in links_by_orig and in_window(e.dt):
            links = links_by_orig[e.entry_id]
            out_of_window_ref = sum((l.ref.amount for l in links if not in_window(l.ref.dt)), ZERO)
            if out_of_window_ref > ZERO:
                in_window_ref = sum((l.ref.amount for l in links if in_window(l.ref.dt)), ZERO)
                net_amt = (e.raw_amount - in_window_ref).quantize(Decimal("0.01"))
                if net_amt > Decimal("0.01"):
                    clean_rem = re.sub(r"\s*\[(?:已全额退款冲抵|原¥)[^\]]+\]", "", e.remark).strip()
                    if in_window_ref > ZERO:
                        clean_rem = f"{clean_rem} [原¥{e.raw_amount}，本期已退¥{in_window_ref}，净¥{net_amt}]".strip()
                    inc_entries.append(
                        replace(
                            e,
                            amount=net_amt,
                            refunded_amount=in_window_ref,
                            audit_status="ACTIVE",
                            remark=clean_rem,
                        )
                    )
                    restored_orig_count += 1
                    restored_orig_amount += out_of_window_ref
                continue

        if e.audit_status == "ACTIVE" and e.amount > ZERO and in_window(e.dt):
            inc_entries.append(e)

    inc_entries.extend(cross_period_refunds)
    inc_entries.extend(partial_interest_entries)
    inc_entries.sort(key=lambda x: (x.dt, x.entry_id))

    inc_stats: Dict[str, object] = {
        "since": since_dt.strftime("%Y-%m-%d"),
        "until": until_dt.strftime("%Y-%m-%d"),
        "entry_count": len(inc_entries),
        "cross_period_refund_count": len(cross_period_refunds),
        "cross_period_refund_amount": sum((x.amount for x in cross_period_refunds), ZERO),
        "skipped_xref_count": len(skip_xref_ids),
        "restored_orig_count": restored_orig_count,
        "restored_orig_amount": restored_orig_amount,
    }
    return inc_entries, inc_stats
