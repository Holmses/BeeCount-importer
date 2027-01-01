#!/usr/bin/env python3
"""BeeCount（蜜蜂记账）多平台账单对账审计与清洗导入一键流水线。

用法：
    python3 audit_pipeline.py --data-dir ./data --output-dir ./output
    python3 audit_pipeline.py --data-dir /path/to/statements --config ./config.local.json
"""

from __future__ import annotations

import argparse
import calendar
import csv
import re
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from config import ACCT_REIMBURSE, BEECOUNT_HEADERS, AuditConfig, load_config
from parsers import (
    ZERO,
    parse_alipay_csv,
    parse_boc_pdfs,
    parse_icbc_pdfs,
    parse_ningbo_pdfs,
    parse_wechat_xlsx,
)
from reconcile import LedgerEntry, ReconcileResult, build_incremental_entries, reconcile_all


def fmt_money(val: Decimal) -> str:
    return f"¥{val:,.2f}"


def _beecount_account_name(acct: str) -> str:
    """将账户名标准化为 BeeCount 简洁账户名（去掉卡号尾号括号）。"""
    if not acct:
        return ""
    return re.sub(r"\(\d{4}\)$", "", acct).strip()


def _beecount_category(e: LedgerEntry) -> str:
    """映射到 BeeCount（蜜蜂记账）原生一级分类名称。"""
    cat, sub = e.category, e.sub_category
    if e.entry_type == "支出":
        if cat == "交通出行":
            return "交通"
        if cat == "学习订阅":
            return "学习"
        if cat == "运动娱乐":
            return "运动" if sub == "运动健身" else "娱乐"
        if cat == "人情往来":
            return "红包" if ("红包" in e.tags or "红包" in e.item) else "转账"
        if cat == "信用卡/白条消费":
            return "信用卡消费"
        if cat == "待核实快捷支付":
            return "其他"
        return cat
    if e.entry_type == "收入":
        if cat == "工资奖金":
            return "奖金" if sub == "奖金" else "工资"
        if cat == "利息收益":
            return "利息收入"
        if cat == "红包转账":
            return "红包" if ("红包" in e.tags or sub == "红包") else "转账"
        return cat
    if e.entry_type == "退款冲抵":
        return "退款"
    if e.entry_type == "转账":
        if cat == "投资理财":
            return "投资"
        if cat == "内部转账":
            return "转账"
        return cat
    if e.entry_type == "往来":
        return cat
    return cat


def write_beecount_csv(path: Path, entries: List[LedgerEntry]) -> int:
    """导出严格兼容 BeeCount（蜜蜂记账）12 列格式的 CSV（UTF-8-BOM + LF）。"""
    count = 0
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(BEECOUNT_HEADERS)
        for e in entries:
            if e.audit_status != "ACTIVE" or e.amount <= ZERO:
                continue

            if e.entry_type in ("转账", "往来"):
                b_type = "转账"
                b_acct = ""
                b_from = _beecount_account_name(e.from_account)
                b_to = _beecount_account_name(e.to_account)
            elif e.entry_type == "退款冲抵":
                b_type = "收入"
                b_acct = _beecount_account_name(e.account)
                b_from = ""
                b_to = ""
            else:
                b_type = e.entry_type
                b_acct = _beecount_account_name(e.account)
                b_from = ""
                b_to = ""

            note_parts = [p for p in [e.counterparty, e.item, e.remark] if p]
            dedup_parts: List[str] = []
            for p in note_parts:
                clean_p = p.replace("\r", " ").replace("\n", " ").strip()
                if clean_p and not any(clean_p in prev for prev in dedup_parts):
                    dedup_parts.append(clean_p)
            note = " - ".join(dedup_parts)[:200]

            b_tags = list(e.tags)
            if e.category == "待核实快捷支付" and "待核实快捷支付" not in b_tags:
                b_tags.append("待核实快捷支付")

            w.writerow(
                [
                    b_type,
                    _beecount_category(e),
                    "",
                    f"{e.amount:.2f}",
                    "CNY",
                    b_acct,
                    b_from,
                    b_to,
                    note,
                    e.dt.strftime("%Y-%m-%d %H:%M:%S"),
                    ",".join(b_tags),
                    "",
                ]
            )
            count += 1
    return count


def write_ledger_csv(path: Path, entries: List[LedgerEntry]) -> None:
    headers = [
        "分录ID",
        "时间",
        "年份",
        "月份",
        "类型",
        "一级分类",
        "二级分类",
        "净金额",
        "原金额",
        "已退金额",
        "账户",
        "转出账户",
        "转入账户",
        "数据来源",
        "交易对方",
        "商品/摘要",
        "备注",
        "标签",
        "审计状态",
        "银行流水ID",
        "第三方订单号",
    ]
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(headers)
        for e in entries:
            w.writerow(
                [
                    e.entry_id,
                    e.dt.strftime("%Y-%m-%d %H:%M:%S"),
                    e.year,
                    e.month,
                    e.entry_type,
                    e.category,
                    e.sub_category,
                    f"{e.amount:.2f}",
                    f"{e.raw_amount:.2f}",
                    f"{e.refunded_amount:.2f}",
                    e.account,
                    e.from_account,
                    e.to_account,
                    e.source,
                    e.counterparty,
                    e.item,
                    e.remark,
                    ",".join(e.tags),
                    e.audit_status,
                    e.bank_tx_id,
                    e.order_id,
                ]
            )


def write_unmatched_bank_csv(path: Path, entries: List[LedgerEntry]) -> List[LedgerEntry]:
    unmatched = [
        e
        for e in entries
        if e.audit_status == "ACTIVE"
        and (
            e.is_unmatched_bank_payment
            or "待核实银行转账" in e.tags
            or "待核实理财划转" in e.tags
            or "待核实入账" in e.tags
        )
    ]
    unmatched.sort(key=lambda x: (-x.amount, x.dt))
    write_ledger_csv(path, unmatched)
    return unmatched


def write_reimbursement_csv(path: Path, entries: List[LedgerEntry]) -> List[LedgerEntry]:
    items = [e for e in entries if e.audit_status == "ACTIVE" and e.entry_type == "往来"]
    items.sort(key=lambda x: x.dt)
    write_ledger_csv(path, items)
    return items


def generate_audit_report(
    res: ReconcileResult,
    cfg: AuditConfig,
    wx_stats: Dict[str, int],
    ali_stats: Dict[str, int],
    wx_range: Tuple[str, str],
    ali_range: Tuple[str, str],
    unmatched_items: List[LedgerEntry],
    reimb_items: List[LedgerEntry],
    report_path: Path,
) -> None:
    clean = res.clean_entries
    years = sorted({e.year for e in clean})

    yr_inc: Dict[str, Decimal] = defaultdict(lambda: ZERO)
    yr_exp: Dict[str, Decimal] = defaultdict(lambda: ZERO)
    yr_unmatched_ref: Dict[str, Decimal] = defaultdict(lambda: ZERO)
    yr_cat_exp: Dict[str, Dict[str, Decimal]] = defaultdict(lambda: defaultdict(lambda: ZERO))
    yr_inc_cat: Dict[str, Dict[str, Decimal]] = defaultdict(lambda: defaultdict(lambda: ZERO))
    mon_inc: Dict[str, Decimal] = defaultdict(lambda: ZERO)
    mon_exp: Dict[str, Decimal] = defaultdict(lambda: ZERO)

    for e in clean:
        if e.entry_type == "收入":
            yr_inc[e.year] += e.amount
            yr_inc_cat[e.year][e.category] += e.amount
            mon_inc[e.month] += e.amount
        elif e.entry_type == "支出":
            yr_exp[e.year] += e.amount
            yr_cat_exp[e.year][e.category] += e.amount
            mon_exp[e.month] += e.amount
        elif e.entry_type == "退款冲抵":
            yr_unmatched_ref[e.year] += e.amount
            yr_exp[e.year] -= e.amount
            mon_exp[e.month] -= e.amount

    inv_flows: Dict[Tuple[str, str, str], Decimal] = defaultdict(lambda: ZERO)
    for e in clean:
        if e.entry_type == "转账" and e.category == "投资理财":
            inv_flows[(e.year, e.from_account, e.to_account)] += e.amount

    ref_s = res.stats["refund_stats"]
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    lines: List[str] = []
    lines.append("# 个人多平台账目审计报告")
    lines.append("")
    lines.append(f"> 生成时间：`{now_str}`  ")
    lines.append(f"> 数据目录：`{cfg.data_dir}`  ")
    lines.append("> 口径说明：① 储蓄卡还外部信用卡/白条记为「支出-信用卡/白条消费」；② 银证转账记为「转账-投资理财」；③ 备用金与报销单列「往来核销」不计个人日常收支；④ 退款自动冲抵原支出；⑤ 余额宝日收益按月折叠为 1 条。")
    lines.append("")

    lines.append("## 一、数据源覆盖与完整性检查")
    lines.append("")
    lines.append("| 数据源 | 文件数 | 覆盖区间 | 解析有效笔数 | 状态备注 |")
    lines.append("|---|---:|---|---:|---|")
    lines.append(f"| 微信支付 | {wx_stats['files']} | `{wx_range[0]} ~ {wx_range[1]}` | {res.stats['wechat_tx_total']} | 拆分多卡组合支付 {wx_stats['combo_split']} 笔，跨文件去重 {wx_stats['dedup_dropped']} 笔 |")
    lines.append(f"| 支付宝 | {ali_stats['files']} | `{ali_range[0]} ~ {ali_range[1]}` | {res.stats['alipay_tx_total']} | 过滤无效关闭/失败/0元抵扣 {ali_stats['skipped_closed_or_zero']} 笔 |")
    for a in res.bank_audits:
        st = "✅ 余额链 0 断档" if a.balance_breaks == 0 and not a.notes else f"⚠️ 断档 {a.balance_breaks} / {'; '.join(a.notes)}"
        lines.append(f"| {a.bank_account} (`{a.file_name}`) | 1 | `{a.period_str}` | {a.parsed_rows} | {st} |")
    lines.append("")

    lines.append("## 二、银行卡余额闭环核验（资金真相层）")
    lines.append("")
    if res.bank_windows:
        lines.append("| 银行账户 | 覆盖区间 | 期初余额 | 期间总流入 | 期间总流出 | 期末余额 | 总账现金流核验误差 | 已匹配微信/支付宝 | 银行直发业务 | 未匹配快捷支付 |")
        lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|")
        for acct, w in res.bank_windows.items():
            diff = w.ledger_raw_cashflow_sum - w.raw_net_change
            diff_str = "✅ ¥0.00" if abs(diff) <= Decimal("0.01") else f"❌ {fmt_money(diff)}"
            lines.append(
                f"| {acct} | `{w.min_date} ~ {w.max_date}` | {fmt_money(w.opening_balance)} | {fmt_money(w.raw_total_in)} | {fmt_money(w.raw_total_out)} | {fmt_money(w.closing_balance)} | {diff_str} | {w.matched_count} 笔 | {w.unmatched_direct_count} 笔 | {w.unmatched_payment_count} 笔 ({fmt_money(w.unmatched_payment_sum)}) |"
            )
    else:
        lines.append("本次未检测到银行卡 PDF 流水。")
    lines.append("")

    lines.append("## 三、数据清洗与去重统计")
    lines.append("")
    lines.append(f"- **银行卡快捷支付去重**：共 {res.stats['bank_tx_total']} 笔银行流水，其中 **{res.stats['bank_matched_to_tp']} 笔** 已与微信/支付宝精确配对并合并去重。")
    lines.append(f"- **退款自动冲正**：共发现 {ref_s['total_refund_rows']} 笔退款（合计 {fmt_money(ref_s['total_refund_amount'])}）：全额退款双向抵消 **{ref_s['full_offset_pairs']} 笔**，部分退款净额冲减 **{ref_s['partial_offset_refunds']} 笔**，未匹配到周期内原单的退款 **{ref_s['unmatched_refunds']} 笔**（合计 {fmt_money(ref_s['unmatched_refund_amount'])}，已从净支出扣减）。")
    lines.append(f"- **余额宝日收益折叠**：原始 **{res.stats['folded_interest_raw_rows']} 笔** 每日收益已折叠为 **{res.stats['folded_interest_monthly_rows']} 条** 月度汇总。")
    lines.append(f"- **最终净有效分录**：共 **{res.stats['clean_entry_count']} 条**（应用手工覆写 {res.stats['override_applied']} 条）。")
    lines.append("")

    lines.append("## 四、年度真实个人收支总览")
    lines.append("")
    if years:
        lines.append("| 年份 | 真实总收入 | 真实净支出 | 年度净结余 | 储蓄率 |")
        lines.append("|---|---:|---:|---:|---:|")
        tot_i, tot_e = ZERO, ZERO
        for y in years:
            inc, exp = yr_inc[y], yr_exp[y]
            bal = inc - exp
            rate = (bal / inc * Decimal("100")) if inc > ZERO else ZERO
            tot_i += inc
            tot_e += exp
            lines.append(f"| **{y}** | {fmt_money(inc)} | {fmt_money(exp)} | {fmt_money(bal)} | {rate:.1f}% |")
        tot_bal = tot_i - tot_e
        tot_rate = (tot_bal / tot_i * Decimal("100")) if tot_i > ZERO else ZERO
        lines.append(f"| **合计** | **{fmt_money(tot_i)}** | **{fmt_money(tot_e)}** | **{fmt_money(tot_bal)}** | **{tot_rate:.1f}%** |")
        lines.append("")

        lines.append("### 收入构成（按年）")
        lines.append("")
        inc_cats = sorted({c for y in years for c in yr_inc_cat[y].keys()})
        if inc_cats:
            lines.append("| 收入分类 | " + " | ".join(years) + " | 合计 |")
            lines.append("|---|" + "---:|" * (len(years) + 1))
            for c in inc_cats:
                row_vals = [yr_inc_cat[y][c] for y in years]
                lines.append(f"| {c} | " + " | ".join(fmt_money(v) for v in row_vals) + f" | {fmt_money(sum(row_vals, ZERO))} |")
            lines.append("")

        lines.append("### 支出构成（按年）")
        lines.append("")
        exp_cats = sorted({c for y in years for c in yr_cat_exp[y].keys()}, key=lambda c: -sum(yr_cat_exp[y][c] for y in years))
        gross_exp_all = sum((sum(yr_cat_exp[y].values(), ZERO) for y in years), ZERO)
        if exp_cats:
            lines.append("| 支出分类 | " + " | ".join(years) + " | 合计 | 占比 |")
            lines.append("|---|" + "---:|" * (len(years) + 2))
            for c in exp_cats:
                row_vals = [yr_cat_exp[y][c] for y in years]
                s_val = sum(row_vals, ZERO)
                pct = (s_val / gross_exp_all * Decimal("100")) if gross_exp_all > ZERO else ZERO
                lines.append(f"| {c} | " + " | ".join(fmt_money(v) for v in row_vals) + f" | {fmt_money(s_val)} | {pct:.1f}% |")
            if any(yr_unmatched_ref[y] > ZERO for y in years):
                ref_vals = [-yr_unmatched_ref[y] for y in years]
                lines.append(f"| *减：未匹配原单退款冲抵* | " + " | ".join(fmt_money(v) for v in ref_vals) + f" | {fmt_money(sum(ref_vals, ZERO))} | — |")
            lines.append("")

    lines.append("## 五、月度收支趋势")
    lines.append("")
    all_months = sorted(set(mon_inc.keys()) | set(mon_exp.keys()))
    if all_months:
        lines.append("| 月份 | 真实收入 | 真实净支出 | 月度结余 |")
        lines.append("|---|---:|---:|---:|")
        for m in all_months:
            mi, me = mon_inc[m], mon_exp[m]
            lines.append(f"| {m} | {fmt_money(mi)} | {fmt_money(me)} | {fmt_money(mi - me)} |")
        lines.append("")

    lines.append("## 六、往来核销表（备用金与报销）")
    lines.append("")
    if reimb_items:
        lines.append("| 日期 | 分类 | 资金流向 | 金额 | 账户/来源 | 说明 |")
        lines.append("|---|---|---|---:|---|---|")
        net_reimb = ZERO
        for e in reimb_items:
            direction = "转入本人" if e.from_account == ACCT_REIMBURSE else "本人转出"
            net_reimb += e.amount if e.from_account == ACCT_REIMBURSE else -e.amount
            acct_s = e.to_account if e.from_account == ACCT_REIMBURSE else e.from_account
            lines.append(f"| {e.dt.strftime('%Y-%m-%d')} | {e.category} | {direction} | {fmt_money(e.amount)} | {acct_s} | {e.item} {e.remark} |")
        lines.append("")
        lines.append(f"- **往来累计净额**：**{fmt_money(net_reimb)}**")
    else:
        lines.append("暂无记录。")
    lines.append("")

    lines.append("## 七、投资与证券资金流向汇总")
    lines.append("")
    if inv_flows:
        lines.append("| 年份 | 转出账户 | 转入账户 | 累计划转金额 |")
        lines.append("|---|---|---|---:|")
        for (y, fa, ta), amt in sorted(inv_flows.items(), key=lambda kv: (kv[0][0], -kv[1])):
            lines.append(f"| {y} | {fa} | {ta} | {fmt_money(amt)} |")
    else:
        lines.append("暂无记录。")
    lines.append("")

    lines.append("## 八、重点核查：未匹配微信/支付宝的银行直扣 & 待核实流水（Top 30）")
    lines.append("")
    ge_100 = [e for e in unmatched_items if e.amount >= Decimal("100")]
    lines.append(f"> 全部待核实条目共 **{len(unmatched_items)} 笔**（合计 {fmt_money(sum((e.amount for e in unmatched_items), ZERO))}），其中 **≥ ¥100 的有 {len(ge_100)} 笔**（合计 {fmt_money(sum((e.amount for e in ge_100), ZERO))}）。完整清单见 `unmatched_bank_payments.csv`。")
    lines.append("")
    if unmatched_items:
        lines.append("| 分录ID | 日期 | 账户 | 类型 | 分类 | 金额 | 摘要/对方 | 备注 |")
        lines.append("|---|---|---|---|---|---:|---|---|")
        for e in unmatched_items[:30]:
            acct_disp = e.account or f"{e.from_account}→{e.to_account}"
            lines.append(
                f"| `{e.entry_id}` | {e.dt.strftime('%Y-%m-%d %H:%M')} | {acct_disp} | {e.entry_type} | {e.category} | {fmt_money(e.amount)} | {e.item[:28]} | {e.remark[:32]} |"
            )
    lines.append("")

    report_path.write_text("\n".join(lines), encoding="utf-8")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="BeeCount（蜜蜂记账）多平台账单对账审计与清洗导入工具"
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("./data"),
        help="原始账单根目录（内部包含 微信/ 支付宝/ 中国工商银行/ 中国银行/ 宁波银行/ 子目录，默认 ./data）",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="审计报告与 BeeCount CSV 输出目录（默认 <data-dir>/output）",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="私有配置文件路径（默认自动查找 ./config.local.json 或 <data-dir>/config.local.json）",
    )
    parser.add_argument(
        "--overrides",
        type=Path,
        default=None,
        help="手工覆写 CSV 路径（默认 ./manual_overrides.csv）",
    )
    parser.add_argument(
        "--month",
        type=str,
        default=None,
        help="按月增量导出（格式 YYYY-MM，如 2027-01）；全量对账后额外输出该月防跨期退款错账的增量 CSV",
    )
    parser.add_argument(
        "--since",
        type=str,
        default=None,
        help="自定义增量导出起始日期（含，格式 YYYY-MM-DD，如 2027-01-01）",
    )
    parser.add_argument(
        "--until",
        type=str,
        default=None,
        help="自定义增量导出截止日期（含，格式 YYYY-MM-DD，默认取该区间最新流水日）",
    )
    return parser.parse_args()


def _resolve_incremental_window(
    month_arg: Optional[str],
    since_arg: Optional[str],
    until_arg: Optional[str],
    res: ReconcileResult,
) -> Optional[Tuple[datetime, datetime, str]]:
    """解析增量导出窗口，返回 (since_dt, until_dt, file_suffix)。"""
    if month_arg and (since_arg or until_arg):
        raise SystemExit("错误：--month 不能与 --since / --until 同时使用。")
    if month_arg:
        m = re.fullmatch(r"(\d{4})-(\d{2})", month_arg.strip())
        if not m:
            raise SystemExit(f"错误：--month 格式应为 YYYY-MM，收到: {month_arg!r}")
        y_i, m_i = int(m.group(1)), int(m.group(2))
        if not (1 <= m_i <= 12):
            raise SystemExit(f"错误：无效月份: {month_arg!r}")
        last_day = calendar.monthrange(y_i, m_i)[1]
        return (
            datetime(y_i, m_i, 1, 0, 0, 0),
            datetime(y_i, m_i, last_day, 23, 59, 59),
            month_arg.strip(),
        )
    if since_arg or until_arg:
        if not since_arg:
            raise SystemExit("错误：使用 --until 时必须同时指定 --since YYYY-MM-DD。")
        try:
            since_dt = datetime.strptime(since_arg.strip(), "%Y-%m-%d").replace(hour=0, minute=0, second=0)
        except ValueError as exc:
            raise SystemExit(f"错误：--since 格式应为 YYYY-MM-DD，收到: {since_arg!r}") from exc
        if until_arg:
            try:
                until_dt = datetime.strptime(until_arg.strip(), "%Y-%m-%d").replace(hour=23, minute=59, second=59)
            except ValueError as exc:
                raise SystemExit(f"错误：--until 格式应为 YYYY-MM-DD，收到: {until_arg!r}") from exc
            suffix = f"{since_arg.strip()}_to_{until_arg.strip()}"
        else:
            max_dt = max((e.dt for e in res.all_entries), default=since_dt)
            until_dt = max_dt.replace(hour=23, minute=59, second=59)
            suffix = f"since_{since_arg.strip()}"
        if until_dt < since_dt:
            raise SystemExit("错误：--until 不能早于 --since。")
        return since_dt, until_dt, suffix
    return None


def main() -> None:
    args = parse_args()
    data_dir = args.data_dir.expanduser().resolve()
    output_dir = args.output_dir.expanduser().resolve() if args.output_dir else None
    cfg = load_config(
        data_dir=data_dir,
        output_dir=output_dir,
        config_file=args.config.expanduser().resolve() if args.config else None,
        overrides_file=args.overrides.expanduser().resolve() if args.overrides else None,
    )
    cfg.output_dir.mkdir(parents=True, exist_ok=True)

    print("1/4 正在解析银行卡流水（工行 / 中行 / 宁波银行）...")
    icbc_txs, icbc_audits = parse_icbc_pdfs(cfg.dir_icbc, cfg)
    boc_txs, boc_audits = parse_boc_pdfs(cfg.dir_boc, cfg)
    nb_txs, nb_audits = parse_ningbo_pdfs(cfg.dir_ningbo, cfg)
    bank_txs = icbc_txs + boc_txs + nb_txs
    bank_audits = icbc_audits + boc_audits + nb_audits

    print("2/4 正在解析第三方支付流水（微信 / 支付宝）...")
    wx_txs, wx_stats = parse_wechat_xlsx(cfg.dir_wechat, cfg)
    ali_txs, ali_stats = parse_alipay_csv(cfg.dir_alipay, cfg)
    wx_range = (
        wx_txs[0].dt.strftime("%Y-%m-%d") if wx_txs else "无",
        wx_txs[-1].dt.strftime("%Y-%m-%d") if wx_txs else "无",
    )
    ali_range = (
        ali_txs[0].dt.strftime("%Y-%m-%d") if ali_txs else "无",
        ali_txs[-1].dt.strftime("%Y-%m-%d") if ali_txs else "无",
    )

    print("3/4 正在执行跨平台去重、退款冲正、余额宝月度折叠与银行余额闭环核验...")
    res = reconcile_all(bank_txs, bank_audits, wx_txs, ali_txs, cfg)

    print("4/4 正在输出审计报告、总账明细与 BeeCount 导入 CSV...")
    write_ledger_csv(cfg.output_dir / "ledger_clean.csv", res.clean_entries)
    write_ledger_csv(cfg.output_dir / "ledger_raw_audit.csv", res.all_entries)
    unmatched_items = write_unmatched_bank_csv(cfg.output_dir / "unmatched_bank_payments.csv", res.all_entries)
    reimb_items = write_reimbursement_csv(cfg.output_dir / "intercompany_reimbursement.csv", res.all_entries)

    bc_total = write_beecount_csv(cfg.output_dir / "beecount_import_all.csv", res.clean_entries)
    by_year: Dict[str, List[LedgerEntry]] = defaultdict(list)
    for e in res.clean_entries:
        by_year[e.year].append(e)
    for y, y_entries in sorted(by_year.items()):
        write_beecount_csv(cfg.output_dir / f"beecount_import_{y}.csv", y_entries)

    inc_window = _resolve_incremental_window(args.month, args.since, args.until, res)
    inc_path: Optional[Path] = None
    inc_count = 0
    inc_stats: Dict[str, object] = {}
    if inc_window is not None:
        since_dt, until_dt, suffix = inc_window
        inc_entries, inc_stats = build_incremental_entries(res, since_dt, until_dt)
        inc_path = cfg.output_dir / f"beecount_import_incremental_{suffix}.csv"
        inc_count = write_beecount_csv(inc_path, inc_entries)

    report_path = cfg.output_dir / "audit_report.md"
    generate_audit_report(
        res=res,
        cfg=cfg,
        wx_stats=wx_stats,
        ali_stats=ali_stats,
        wx_range=wx_range,
        ali_range=ali_range,
        unmatched_items=unmatched_items,
        reimb_items=reimb_items,
        report_path=report_path,
    )

    print("\n✅ 审计与清洗流水线运行完成！")
    if res.bank_windows:
        print("   - 银行卡余额闭环验算：")
        for acct, w in res.bank_windows.items():
            diff = w.ledger_raw_cashflow_sum - w.raw_net_change
            print(f"       {acct}: 覆盖 {w.min_date}~{w.max_date}, 期末余额 ¥{w.closing_balance:,.2f}, 闭环误差 ¥{diff:.2f}")
    print(f"   - BeeCount 导出总条数：{bc_total} 条 -> {cfg.output_dir / 'beecount_import_all.csv'}")
    if inc_path is not None:
        print(
            f"   - BeeCount 增量导出（{inc_stats['since']} ~ {inc_stats['until']}）：{inc_count} 条 -> {inc_path}"
        )
        if inc_stats["cross_period_refund_count"] or inc_stats["restored_orig_count"]:
            print(
                f"       └ 跨期退款余额保护：保留跨期退款入账 {inc_stats['cross_period_refund_count']} 笔"
                f"（¥{inc_stats['cross_period_refund_amount']:,.2f}），"
                f"还原跨期未退原单 {inc_stats['restored_orig_count']} 笔"
                f"（¥{inc_stats['restored_orig_amount']:,.2f}），跳过跨期 XREF {inc_stats['skipped_xref_count']} 笔"
            )
    print(f"   - 完整审计报告：{report_path}")


if __name__ == "__main__":
    main()
