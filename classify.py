"""交易类型识别、商户自动分类与手工覆写规则模块。"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from config import (
    ACCT_ALI_BAL,
    ACCT_ANT_WEALTH,
    ACCT_HUABEI,
    ACCT_REIMBURSE,
    ACCT_WX_LICAITONG,
    ACCT_WX_WALLET,
    ACCT_YUEBAO,
    ALIPAY_CAT_FALLBACK,
    AuditConfig,
)


def load_manual_overrides(path: Path) -> List[Dict[str, str]]:
    """读取用户手工覆写表（manual_overrides.csv），每次重跑保留人工修正。"""
    if not path.exists():
        return []
    rows: List[Dict[str, str]] = []
    with open(path, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            mk = (r.get("match_value") or "").strip()
            if not mk or mk.startswith("#"):
                continue
            rows.append({k.strip(): (v or "").strip() for k, v in r.items() if k})
    return rows


def match_manual_override(
    overrides: List[Dict[str, str]],
    entry_id: str,
    order_id: str,
    text: str,
) -> Optional[Dict[str, str]]:
    for ov in overrides:
        mtype = ov.get("match_type", "").lower()
        mval = ov.get("match_value", "")
        if mtype == "order_id" and order_id and mval in order_id:
            return ov
        if mtype == "entry_id" and entry_id and mval == entry_id:
            return ov
        if mtype == "keyword" and mval and mval.lower() in text.lower():
            return ov
    return None


def classify_expense_text(
    text: str,
    cfg: AuditConfig,
    alipay_cat: str = "",
    wechat_type: str = "",
) -> Tuple[str, str]:
    """根据商户名、商品说明、备注匹配支出分类。"""
    low = text.lower()
    for cat, sub, keywords in cfg.expense_category_rules:
        for kw in keywords:
            if kw.lower() in low:
                return cat, sub

    if wechat_type in ("微信红包", "微信红包（单发）", "群收款"):
        return "人情往来", "红包群收"
    if wechat_type == "转账":
        return "人情往来", "个人转账"

    if "收钱码收款" in text and alipay_cat in ("文化休闲", "运动户外"):
        return "其他", "个人收钱码"

    if alipay_cat in ALIPAY_CAT_FALLBACK:
        return ALIPAY_CAT_FALLBACK[alipay_cat]

    return "其他", ""


def classify_bank_direct(
    bank_account: str,
    amount_positive: bool,
    summary: str,
    channel: str,
    counterparty: str,
    counterparty_acct: str,
    remark: str,
    cfg: AuditConfig,
) -> Tuple[str, str, str, str, str, List[str]]:
    """对未匹配微信/支付宝的银行卡直发交易进行分类。

    返回: (entry_type, category, sub_category, from_acct, to_acct, tags)
    """
    full_text = f"{summary} {channel} {counterparty} {counterparty_acct} {remark}"
    tags: List[str] = []

    # 1. 工资 / 奖金（优先于公司报销判断，防止同一公司发工资和发报销冲突）
    if amount_positive and ("工资" in summary or "奖金" in summary or "工资" in remark):
        sub = "奖金" if "奖金" in summary else "工资"
        return "收入", "工资奖金", sub, "", "", tags

    # 2. 备用金 / 报销往来（单列往来核销，不计入日常收支）
    if any(k in full_text for k in cfg.reserve_fund_keywords):
        tags.append("备用金往来")
        if amount_positive:
            return "往来", "备用金往来", "", ACCT_REIMBURSE, bank_account, tags
        return "往来", "备用金往来", "", bank_account, ACCT_REIMBURSE, tags

    if any(k in full_text for k in cfg.reimbursement_keywords):
        tags.append("公司报销")
        if amount_positive:
            return "往来", "公司报销", "", ACCT_REIMBURSE, bank_account, tags
        return "往来", "公司报销", "", bank_account, ACCT_REIMBURSE, tags

    if not amount_positive and any(k.lower() in full_text.lower() for k in cfg.reimbursable_expense_keywords):
        tags.append("公司垫付")
        return "往来", "公司垫付", "", bank_account, ACCT_REIMBURSE, tags

    # 3. 银证转账 -> 转账/投资理财
    if any(k in full_text for k in cfg.securities_keywords):
        tags.append("银证转账")
        if amount_positive:
            return "转账", "投资理财", "证券转出", cfg.securities_account_name, bank_account, tags
        return "转账", "投资理财", "证券转入", bank_account, cfg.securities_account_name, tags

    # 4. 外部信用卡 / 白条还款 -> 支出/信用卡/白条消费
    cp_last4 = counterparty_acct[-4:] if len(counterparty_acct) >= 4 else ""
    if not amount_positive and (
        cp_last4 in cfg.external_credit_card_last4
        or counterparty_acct in cfg.external_credit_card_accounts
        or any(k in full_text for k in cfg.external_credit_keywords)
    ):
        tags.append("信用卡/白条还款")
        return "支出", "信用卡/白条消费", "", "", "", tags

    # 5. 银行利息
    if amount_positive and ("利息" in summary or "结息" in summary):
        return "收入", "利息收益", "银行利息", "", "", tags

    # 6. 银行卡 <-> 余额宝 / 蚂蚁财富 / 理财通 / 花呗还款
    if "支付宝-还款" in full_text:
        tags.append("花呗还款")
        return "转账", "花呗还款", "", bank_account, ACCT_HUABEI, tags

    if any(k in full_text for k in ("蚂蚁（杭州）基金", "蚂蚁(杭州)基金", "余额宝", "支付宝款项", "基金理财产品申")):
        tags.append("余额宝/基金流转")
        target = ACCT_ANT_WEALTH if ("基金理财产品申" in full_text and "余额宝" not in full_text) else ACCT_YUEBAO
        if amount_positive:
            return "转账", "投资理财", "理财赎回/提现", target, bank_account, tags
        return "转账", "投资理财", "理财申购/转入", bank_account, target, tags

    if "理财通" in full_text:
        tags.append("理财通")
        if amount_positive:
            return "转账", "投资理财", "理财通赎回", ACCT_WX_LICAITONG, bank_account, tags
        return "转账", "投资理财", "理财通转入", bank_account, ACCT_WX_LICAITONG, tags

    if "微信零钱提现" in full_text or "信零钱提现" in full_text:
        tags.append("微信提现")
        return "转账", "内部转账", "零钱提现", ACCT_WX_WALLET, bank_account, tags

    if summary in ("理财", "金融付款"):
        tags.append("待核实理财划转")
        if amount_positive:
            return "转账", "投资理财", "理财赎回", ACCT_ANT_WEALTH, bank_account, tags
        return "转账", "投资理财", "理财转入", bank_account, ACCT_ANT_WEALTH, tags

    # 7. 同名跨行转账（需在 config.local.json 中填写 owner_name 触发）
    if "跨行转" in summary and cfg.owner_name and cfg.owner_name in full_text:
        tags.append("同名跨行互转")
        if amount_positive:
            return "转账", "内部转账", "他行同名转入", "其他本人银行卡", bank_account, tags
        return "转账", "内部转账", "转出至他行同名", bank_account, "其他本人银行卡", tags

    # 8. 结汇 / 现金存取 / 开卡费
    if "结汇" in summary:
        tags.append("个人结汇")
        return "收入", "其他收入", "个人结汇", "", "", tags

    if "ATM取款" in summary:
        tags.append("现金取现")
        return "支出", "其他", "ATM取现", "", "", tags

    if "卡存" in summary:
        tags.append("现金存入")
        return "收入", "其他收入", "现金存入", "", "", tags

    if "开换卡费" in summary or "手续费" in summary or "年费" in summary:
        return "支出", "生活缴费", "银行费用", "", "", tags

    # 9. 银行退款/退货
    if amount_positive and summary in ("退款", "退货"):
        tags.append("银行退款")
        return "收入", "退款冲抵", "银行直退", "", "", tags

    # 10. 其他入账
    if amount_positive:
        tags.append("待核实入账")
        if "提现" in summary or "银联入账" in summary:
            return "收入", "其他收入", summary, "", "", tags
        return "收入", "红包转账", summary, "", "", tags

    # 11. 支出类关键词分类
    cat, sub = classify_expense_text(full_text, cfg)
    if cat == "其他":
        if summary in ("缴费",):
            cat, sub = "生活缴费", ""
        elif summary in ("还款",):
            cat, sub = "信用卡/白条消费", "自动扣款"
        elif summary in ("网转", "转账"):
            cat, sub = "人情往来", "银行转账"
            tags.append("待核实银行转账")
        elif summary in ("消费", "无卡支付", "自助消费", "网上快捷支付", "网络支付消费", "网联支付消费"):
            tags.append("未匹配快捷支付")
            cat, sub = "待核实快捷支付", summary
    else:
        if summary in ("消费", "无卡支付", "自助消费") and not counterparty:
            tags.append("未匹配快捷支付")

    return "支出", cat, sub, "", "", tags


def classify_third_party_neutral(
    platform: str,
    account: str,
    tx_type: str,
    counterparty: str,
    item: str,
    status: str,
    pay_method_raw: str,
) -> Optional[Tuple[str, str, str, str, str, List[str]]]:
    """解析微信/支付宝的「中性 / 不计收支」交易。"""
    if platform == "ALIPAY":
        if "收益发放" in item:
            return "收入", "利息收益", "余额宝收益", "", "", ["余额宝收益"]

        if "花呗" in item and ("还款" in item or status == "还款成功"):
            return "转账", "花呗还款", "", account or ACCT_YUEBAO, ACCT_HUABEI, ["花呗还款"]

        if tx_type == "投资理财" or any(k in item for k in ("余额宝-", "蚂蚁财富", "华安黄金", "转账收款到余额宝")):
            # 基金内部互转（如 A 基金[转换至]B 基金）不涉及余额宝进出，跳过避免重复计入
            if "[转换至]" in item or "基金转换" in item:
                return None
            if "转账收款到余额宝" in item or "余额宝-自动转入" in item:
                src = ACCT_ALI_BAL if (not pay_method_raw or pay_method_raw == "账户余额") else account
                return "转账", "投资理财", "余额宝转入", src, ACCT_YUEBAO, ["余额宝流转"]
            if "余额宝-单次转入" in item:
                src = account if account != ACCT_YUEBAO else ACCT_ALI_BAL
                return "转账", "投资理财", "余额宝转入", src, ACCT_YUEBAO, ["余额宝流转"]
            if "余额宝-转出到银行卡" in item or "余额宝-提现" in item:
                dst = account if account and account != ACCT_YUEBAO else "银行卡"
                return "转账", "投资理财", "余额宝提现", ACCT_YUEBAO, dst, ["余额宝流转"]
            if any(k in item for k in ("卖出至余额宝", "赎回至余额宝", "转出至余额宝", "卖出", "赎回")):
                dst = account if account else ACCT_YUEBAO
                return "转账", "投资理财", "基金赎回", ACCT_ANT_WEALTH, dst, ["基金流转"]
            if "买入" in item or "申购" in item or "转入" in item:
                src = account if account else ACCT_YUEBAO
                return "转账", "投资理财", "基金买入", src, ACCT_ANT_WEALTH, ["基金流转"]
            return "转账", "投资理财", "理财流转", account or ACCT_YUEBAO, ACCT_ANT_WEALTH, ["基金流转"]

    if platform == "WECHAT":
        if tx_type == "零钱提现":
            return "转账", "内部转账", "零钱提现", ACCT_WX_WALLET, account, ["提现"]
        if tx_type == "零钱充值":
            return "转账", "内部转账", "零钱充值", account, ACCT_WX_WALLET, ["充值"]
        if "理财通" in tx_type or "理财通" in counterparty:
            if "赎回" in tx_type or "转出" in tx_type:
                return "转账", "投资理财", "理财通赎回", ACCT_WX_LICAITONG, account, ["理财通"]
            return "转账", "投资理财", "理财通转入", account, ACCT_WX_LICAITONG, ["理财通"]
        if "零钱通" in tx_type or "零钱通" in counterparty:
            if "转出" in tx_type:
                return "转账", "内部转账", "零钱通转出", "微信零钱通", account, ["零钱通"]
            return "转账", "内部转账", "零钱通转入", account, "微信零钱通", ["零钱通"]

    return None
