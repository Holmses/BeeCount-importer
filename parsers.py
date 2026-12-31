"""多源账单解析与银行余额链完整性校验模块（纯 Python 标准库 + pdftotext）。

支持：
1. 中国工商银行（PDF：兼容标准 2 行及「中间业务后台」3 行折行版，自动校验页脚笔数与余额链）
2. 中国银行（PDF：倒序明细 + 多行附言/对方户名，自动校验行数与余额链）
3. 宁波银行（PDF：无时分秒日期 + 多行摘要/户名/备注，自动校验合并统计与余额链）
4. 微信支付（XLSX：纯标准库解析，兼容文本日期和 Excel 序列号日期，自动拆分多卡组合支付）
5. 支付宝（CSV：兼容 GB18030/UTF-8、11 列老版与 12 列新版，保留全额退款原单以精确冲正）
"""

from __future__ import annotations

import csv
import re
import subprocess
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from config import (
    ACCT_ALI_BAL,
    ACCT_ANT_WEALTH,
    ACCT_HUABEI,
    ACCT_WX_LICAITONG,
    ACCT_WX_WALLET,
    ACCT_YUEBAO,
    AuditConfig,
)

ZERO = Decimal("0.00")


def to_decimal(val: str | int | float | Decimal) -> Decimal:
    if isinstance(val, Decimal):
        return val.quantize(Decimal("0.01"))
    s = str(val).strip().replace(",", "").replace("¥", "").replace("￥", "").replace("+", "")
    if not s or s == "/":
        return ZERO
    try:
        return Decimal(s).quantize(Decimal("0.01"))
    except InvalidOperation:
        return ZERO


def normalize_account_name(raw: str, cfg: AuditConfig) -> str:
    """将支付方式中的银行卡/钱包标准化为统一账户名（支持任意卡号自动识别）。"""
    s = raw.strip()
    if not s or s == "/":
        return ""
    m = re.search(r"\((\d{4})\)", s)
    last4 = m.group(1) if m else ""
    if last4 and last4 in cfg.card_last4_to_account:
        return cfg.card_last4_to_account[last4]

    # 统一标准化银行名称前缀（例如「中国工商银行储蓄卡(1234)」->「工商银行储蓄卡(1234)」）
    s_norm = s.replace("中国工商银行", "工商银行")
    bank_m = re.search(r"([\u4e00-\u9fa5]+银行(?:储蓄卡|借记卡|信用卡)?)", s_norm)
    if bank_m:
        base_bank = bank_m.group(1)
        if not base_bank.endswith("卡"):
            base_bank += "储蓄卡"
        return f"{base_bank}({last4})" if last4 else base_bank

    if "余额宝" in s:
        return ACCT_YUEBAO
    if "花呗" in s:
        return ACCT_HUABEI
    if "账户余额" in s or "支付宝余额" in s:
        return ACCT_ALI_BAL
    if "零钱通" in s:
        return "微信零钱通"
    if "零钱" in s:
        return ACCT_WX_WALLET
    if "理财通" in s:
        return ACCT_WX_LICAITONG
    if "蚂蚁财富" in s:
        return ACCT_ANT_WEALTH
    return s


@dataclass
class BankTx:
    """标准化银行流水单条记录（资金真相层）。"""

    tx_id: str
    bank_account: str
    dt: datetime
    has_time: bool
    amount: Decimal
    balance: Decimal
    summary: str
    channel: str
    counterparty: str = ""
    counterparty_acct: str = ""
    remark: str = ""
    source_file: str = ""
    seq: int = 0


@dataclass
class ThirdPartyTx:
    """标准化第三方支付流水单条记录（微信 / 支付宝）。"""

    tx_id: str
    platform: str  # "WECHAT" | "ALIPAY"
    dt: datetime
    direction: str  # "支出" | "收入" | "中性"
    amount: Decimal
    pay_method_raw: str
    account: str
    has_promo_discount: bool
    status: str
    tx_type: str
    counterparty: str
    item: str
    order_id: str
    merchant_order_id: str
    remark: str
    orig_order_id: str = ""
    is_refund: bool = False
    is_combo_leg: bool = False
    combo_group_id: str = ""
    fee_amount: Decimal = ZERO
    source_file: str = ""


@dataclass
class BankFileAudit:
    file_name: str
    bank_account: str
    period_str: str
    expected_rows: Optional[int]
    parsed_rows: int
    balance_breaks: int
    opening_balance: Optional[Decimal]
    closing_balance: Optional[Decimal]
    total_in: Decimal
    total_out: Decimal
    notes: List[str] = field(default_factory=list)


def run_pdftotext(pdf_path: Path, bbox: bool = False) -> str:
    flag = "-bbox-layout" if bbox else "-layout"
    try:
        res = subprocess.run(
            ["pdftotext", flag, str(pdf_path), "-"],
            capture_output=True,
            text=True,
            check=True,
        )
        return res.stdout
    except FileNotFoundError as exc:
        raise RuntimeError(
            "未检测到 pdftotext 命令。请先安装 Poppler：\n"
            "  macOS:  brew install poppler\n"
            "  Ubuntu: sudo apt-get install poppler-utils"
        ) from exc


# ---------------------------------------------------------------------------
# 1. 中国工商银行 PDF 解析（基于 -bbox-layout 坐标解析，自动滤除斜向大字水印）
# ---------------------------------------------------------------------------
def parse_icbc_pdfs(folder: Path, cfg: AuditConfig) -> Tuple[List[BankTx], List[BankFileAudit]]:
    all_txs: List[BankTx] = []
    audits: List[BankFileAudit] = []
    if not folder.exists():
        return all_txs, audits

    seen_keys = set()
    seq_counter = 0
    ns = {"x": "http://www.w3.org/1999/xhtml"}
    icbc_col_names = {
        "交易日期", "账号", "储种", "序号", "币种", "钞汇", "摘要", "地区",
        "收入/支出金额", "余额", "对方户名", "对方账号", "渠道",
    }

    for pf in sorted(folder.glob("*.pdf")):
        xml_s = run_pdftotext(pf, bbox=True)
        root = ET.fromstring(xml_s)

        card_no = ""
        period_str = "未知"
        expected_rows = 0
        file_txs: List[BankTx] = []

        for page in root.findall(".//x:page", ns):
            # 过滤斜向水印：工行电子明细表格正文高度约 7pt、页眉标题 <=16pt，斜向水印字框高度 >=19pt
            words: List[Tuple[float, float, float, float, float, float, str]] = []
            for w in page.findall(".//x:word", ns):
                txt = (w.text or "").strip()
                if not txt:
                    continue
                x0 = float(w.attrib["xMin"])
                y0 = float(w.attrib["yMin"])
                x1 = float(w.attrib["xMax"])
                y1 = float(w.attrib["yMax"])
                if (y1 - y0) > 17.0:
                    continue
                words.append((x0, y0, x1, y1, (x0 + x1) / 2.0, (y0 + y1) / 2.0, txt))

            page_text_all = " ".join(w[6] for w in words)
            if not card_no:
                mc = re.search(r"卡号\s*(\d{16,19})", page_text_all)
                if mc:
                    card_no = mc.group(1)
            if period_str == "未知":
                mp = re.search(r"起止日期：(\d{4}-\d{2}-\d{2})\s*[—\-至]\s*(\d{4}-\d{2}-\d{2})", page_text_all)
                if mp:
                    period_str = f"{mp.group(1)} ~ {mp.group(2)}"
            for m_cnt in re.findall(r"本页交易笔数：(\d+)", page_text_all):
                expected_rows += int(m_cnt)

            hdr_words = [w for w in words if w[6] in icbc_col_names and w[1] < 120.0]
            if not hdr_words:
                continue
            hdr_y = sum(w[5] for w in hdr_words) / len(hdr_words)
            cols = sorted([(w[4], w[6]) for w in hdr_words if abs(w[5] - hdr_y) < 12.0], key=lambda c: c[0])
            date_col_x = next((c[0] for c in cols if c[1] == "交易日期"), cols[0][0] - 60.0)

            footer_ys = [w[1] for w in words if "本页支出" in w[6] or "本页交易笔数" in w[6] or "下单时间" in w[6]]
            table_bottom = min(footer_ys) - 2.0 if footer_ys else 600.0
            table_words = [w for w in words if hdr_y + 5.0 < w[5] < table_bottom]

            row_anchors = sorted(
                [w for w in table_words if re.fullmatch(r"\d{4}-\d{2}-\d{2}", w[6]) and abs(w[4] - date_col_x) < 40.0],
                key=lambda w: w[5],
            )
            if not row_anchors:
                continue

            row_centers = [a[5] + 3.5 for a in row_anchors]
            for idx_r, anchor in enumerate(row_anchors):
                rc = row_centers[idx_r]
                y_lo = (row_centers[idx_r - 1] + rc) / 2.0 if idx_r > 0 else (hdr_y + 4.0)
                y_hi = (rc + row_centers[idx_r + 1]) / 2.0 if idx_r + 1 < len(row_anchors) else table_bottom
                rwords = [w for w in table_words if y_lo <= w[5] < y_hi]

                col_map: Dict[str, List[Tuple[float, float, float, float, float, float, str]]] = {name: [] for _, name in cols}
                for w in rwords:
                    best_col = min(cols, key=lambda c: abs(w[4] - c[0]))[1]
                    col_map[best_col].append(w)

                date_s = anchor[6]
                time_words = [w[6] for w in sorted(rwords, key=lambda x: x[0]) if re.fullmatch(r"\d{2}:\d{2}:\d{2}", w[6])]
                time_s = time_words[0] if time_words else "00:00:00"

                amt_s: Optional[str] = None
                bal_s: Optional[str] = None
                for w in sorted(rwords, key=lambda x: x[0]):
                    if amt_s is None and re.fullmatch(r"[+-][\d,]+\.\d{2}", w[6]):
                        amt_s = w[6]
                    elif amt_s is not None and bal_s is None and re.fullmatch(r"[\d,]+\.\d{2}", w[6]):
                        bal_s = w[6]
                if not amt_s or not bal_s:
                    continue

                def join_col(cname: str) -> str:
                    ws = sorted(col_map.get(cname, []), key=lambda x: (round(x[1] / 4.0), x[0]))
                    return "".join(x[6] for x in ws).strip()

                summary = join_col("摘要") or "未知"
                channel = join_col("渠道")
                counterparty = join_col("对方户名")
                cp_acct = join_col("对方账号")
                amt = to_decimal(amt_s)
                bal = to_decimal(bal_s)

                dt = datetime.strptime(f"{date_s} {time_s}", "%Y-%m-%d %H:%M:%S")
                raw_acct_hint = f"工商银行储蓄卡({card_no[-4:]})" if card_no else "工商银行储蓄卡"
                acct = normalize_account_name(raw_acct_hint, cfg)

                seq_counter += 1
                file_txs.append(
                    BankTx(
                        tx_id=f"ICBC-{dt.strftime('%Y%m%d%H%M%S')}-{seq_counter:05d}",
                        bank_account=acct,
                        dt=dt,
                        has_time=(time_s != "00:00:00"),
                        amount=amt,
                        balance=bal,
                        summary=summary,
                        channel=channel,
                        counterparty=counterparty,
                        counterparty_acct=cp_acct,
                        remark="",
                        source_file=pf.name,
                        seq=seq_counter,
                    )
                )

        acct = file_txs[0].bank_account if file_txs else normalize_account_name(
            f"工商银行储蓄卡({card_no[-4:]})" if card_no else "工商银行储蓄卡", cfg
        )
        breaks = sum(
            1
            for a, b in zip(file_txs, file_txs[1:])
            if abs((a.balance + b.amount) - b.balance) > Decimal("0.01")
        )
        open_bal = (file_txs[0].balance - file_txs[0].amount) if file_txs else None
        close_bal = file_txs[-1].balance if file_txs else None
        tot_in = sum((t.amount for t in file_txs if t.amount > ZERO), ZERO)
        tot_out = sum((-t.amount for t in file_txs if t.amount < ZERO), ZERO)
        notes = []
        if expected_rows > 0 and expected_rows != len(file_txs):
            notes.append(f"笔数差异：页脚汇总 {expected_rows} vs 实际解析 {len(file_txs)}")

        audits.append(
            BankFileAudit(
                file_name=pf.name,
                bank_account=acct,
                period_str=period_str,
                expected_rows=expected_rows or None,
                parsed_rows=len(file_txs),
                balance_breaks=breaks,
                opening_balance=open_bal,
                closing_balance=close_bal,
                total_in=tot_in,
                total_out=tot_out,
                notes=notes,
            )
        )

        for tx in file_txs:
            dedup_key = (tx.bank_account, tx.dt.isoformat(), str(tx.amount), str(tx.balance), tx.summary)
            if dedup_key not in seen_keys:
                seen_keys.add(dedup_key)
                all_txs.append(tx)

    all_txs.sort(key=lambda x: (x.dt, x.seq))
    return all_txs, audits


# ---------------------------------------------------------------------------
# 2. 中国银行 PDF 解析（倒序流水，含多行附言与对方户名）
# ---------------------------------------------------------------------------
def parse_boc_pdfs(folder: Path, cfg: AuditConfig) -> Tuple[List[BankTx], List[BankFileAudit]]:
    all_txs: List[BankTx] = []
    audits: List[BankFileAudit] = []
    if not folder.exists():
        return all_txs, audits

    seen_keys = set()
    seq_counter = 0

    for pf in sorted(folder.glob("*.pdf")):
        txt = run_pdftotext(pf)
        m_period = re.search(r"交易区间：\s*(\d{4}-\d{2}-\d{2})\s*至\s*(\d{4}-\d{2}-\d{2})", txt)
        period_str = f"{m_period.group(1)} ~ {m_period.group(2)}" if m_period else "未知"
        m_card = re.search(r"借记卡号：\s*(\d+)", txt)
        raw_acct_hint = f"中国银行储蓄卡({m_card.group(1)[-4:]})" if m_card else "中国银行储蓄卡"
        acct = normalize_account_name(raw_acct_hint, cfg)

        expected_rows = sum(int(x) for x in re.findall(r"行数:\s*(\d+)", txt)) or None

        lines = txt.splitlines()
        raw_records: List[BankTx] = []
        i = 0
        while i < len(lines):
            ln = lines[i]
            m = re.match(
                r"^\s*(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})\s+(\S+)\s+([+-]?[\d,]+\.\d{2})\s+([\d,]+\.\d{2})\s+(.*)$",
                ln,
            )
            if not m:
                i += 1
                continue

            date_s, time_s, _ccy, amt_s, bal_s, tail = m.groups()
            amt = to_decimal(amt_s)
            bal = to_decimal(bal_s)

            cont_lines: List[str] = []
            j = i + 1
            while j < len(lines):
                nxt = lines[j]
                if (
                    not nxt.strip()
                    or re.match(r"^\s*\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}", nxt)
                    or "----END----" in nxt
                    or "温馨提示" in nxt
                    or "中国银行交易流水" in nxt
                    or re.search(r"第\s*\d+\s*页/共", nxt)
                ):
                    break
                cont_lines.append(nxt)
                j += 1

            cleaned_tail = re.sub(r"-{4,}", " |EMPTY| ", tail)
            parts = [p.strip() for p in re.split(r"\s{2,}", cleaned_tail) if p.strip()]
            summary = parts[0] if len(parts) > 0 and parts[0] != "|EMPTY|" else ""
            channel = parts[1] if len(parts) > 1 and parts[1] != "|EMPTY|" else ""

            extra_tokens = [p for p in parts[2:] if p != "|EMPTY|"]
            cont_text = " ".join(
                re.sub(r"\s{2,}", " ", re.sub(r"-{4,}", " ", cl)).strip()
                for cl in cont_lines
                if cl.strip()
            )
            full_desc = " ".join(extra_tokens + ([cont_text] if cont_text else [])).strip()

            m_cp_acct = re.search(r"\b(\d{10,22}|Z\d{10,}N)\b", full_desc)
            cp_acct = m_cp_acct.group(1) if m_cp_acct else ""

            remark_tokens = [t for t in extra_tokens if t != cp_acct and not re.fullmatch(r"[A-Z0-9]{6,22}", t)]
            remark = " ".join(remark_tokens)
            if cont_text:
                remark = f"{remark} {cont_text}".strip()
            remark = re.sub(r"\s+", " ", remark).strip()
            counterparty = remark_tokens[0] if remark_tokens else ""

            dt = datetime.strptime(f"{date_s} {time_s}", "%Y-%m-%d %H:%M:%S")
            seq_counter += 1
            raw_records.append(
                BankTx(
                    tx_id=f"BOC-{dt.strftime('%Y%m%d%H%M%S')}-{seq_counter:05d}",
                    bank_account=acct,
                    dt=dt,
                    has_time=True,
                    amount=amt,
                    balance=bal,
                    summary=summary,
                    channel=channel,
                    counterparty=counterparty,
                    counterparty_acct=cp_acct,
                    remark=remark,
                    source_file=pf.name,
                    seq=seq_counter,
                )
            )
            i = j

        file_txs = list(reversed(raw_records))
        for idx_s, tx in enumerate(file_txs, 1):
            tx.seq = idx_s

        breaks = sum(
            1
            for a, b in zip(file_txs, file_txs[1:])
            if abs((a.balance + b.amount) - b.balance) > Decimal("0.01")
        )
        open_bal = (file_txs[0].balance - file_txs[0].amount) if file_txs else None
        close_bal = file_txs[-1].balance if file_txs else None
        tot_in = sum((t.amount for t in file_txs if t.amount > ZERO), ZERO)
        tot_out = sum((-t.amount for t in file_txs if t.amount < ZERO), ZERO)
        notes = []
        if expected_rows is not None and expected_rows != len(file_txs):
            notes.append(f"笔数差异：页眉汇总 {expected_rows} vs 实际解析 {len(file_txs)}")

        audits.append(
            BankFileAudit(
                file_name=pf.name,
                bank_account=acct,
                period_str=period_str,
                expected_rows=expected_rows,
                parsed_rows=len(file_txs),
                balance_breaks=breaks,
                opening_balance=open_bal,
                closing_balance=close_bal,
                total_in=tot_in,
                total_out=tot_out,
                notes=notes,
            )
        )

        for tx in file_txs:
            dedup_key = (tx.bank_account, tx.dt.isoformat(), str(tx.amount), str(tx.balance), tx.summary)
            if dedup_key not in seen_keys:
                seen_keys.add(dedup_key)
                all_txs.append(tx)

    all_txs.sort(key=lambda x: (x.dt, x.seq))
    return all_txs, audits


# ---------------------------------------------------------------------------
# 3. 宁波银行 PDF 解析（正序流水，仅日期无时分秒）
# ---------------------------------------------------------------------------
def parse_ningbo_pdfs(folder: Path, cfg: AuditConfig) -> Tuple[List[BankTx], List[BankFileAudit]]:
    all_txs: List[BankTx] = []
    audits: List[BankFileAudit] = []
    if not folder.exists():
        return all_txs, audits

    seen_keys = set()
    seq_counter = 0

    for pf in sorted(folder.glob("*.pdf")):
        txt = run_pdftotext(pf)
        m_period = re.search(r"(\d{4}-\d{2}-\d{2})\s*[—\-至]\s*(\d{4}-\d{2}-\d{2})", txt)
        period_str = f"{m_period.group(1)} ~ {m_period.group(2)}" if m_period else "未知"
        m_card = re.search(r"卡\s*号:\s*[\d\*\s]+(\d{4})", txt)
        raw_acct_hint = f"宁波银行储蓄卡({m_card.group(1)})" if m_card else "宁波银行储蓄卡"
        acct = normalize_account_name(raw_acct_hint, cfg)

        m_sum = re.search(r"人民币\s+([\d,]+\.\d{2})\s+([\d,]+\.\d{2})", txt)
        hdr_in = to_decimal(m_sum.group(1)) if m_sum else None
        hdr_out = to_decimal(m_sum.group(2)) if m_sum else None

        lines = txt.splitlines()
        file_txs: List[BankTx] = []
        i = 0
        while i < len(lines):
            ln = lines[i]
            m = re.match(
                r"^\s*(\d{4}-\d{2}-\d{2})\s+(.*?)\s*人民币\s+([+-]?[\d,]+\.\d{2})\s+([\d,]+\.\d{2})\s+(.*)$",
                ln,
            )
            if not m:
                i += 1
                continue

            date_s, summary, amt_s, bal_s, tail = m.groups()
            amt = to_decimal(amt_s)
            bal = to_decimal(bal_s)
            summary = summary.strip()

            cont_lines: List[str] = []
            j = i + 1
            while j < len(lines):
                nxt = lines[j]
                if (
                    not nxt.strip()
                    or re.match(r"^\s*\d{4}-\d{2}-\d{2}\b", nxt)
                    or "— —" in nxt
                    or "本交易流水因不可预测" in nxt
                    or ("日期" in nxt and "摘要" in nxt)
                    or ("Date" in nxt and "Description" in nxt)
                ):
                    break
                cont_lines.append(nxt)
                j += 1

            tail_parts = [p.strip() for p in re.split(r"\s{2,}", tail.strip()) if p.strip()]
            cp_name = tail_parts[0] if len(tail_parts) > 0 and tail_parts[0] != "--" else ""
            cp_acct = tail_parts[1] if len(tail_parts) > 1 and tail_parts[1] != "--" else ""
            extra_summary = []
            extra_info = []
            for cl in cont_lines:
                left = cl[:24].strip()
                right = cl[24:].strip()
                if left:
                    extra_summary.append(left)
                if right:
                    extra_info.append(re.sub(r"\s{2,}", " ", right))

            if extra_summary:
                summary = (summary + "".join(extra_summary)).strip()
            remark_full = " ".join(tail_parts[2:] + extra_info).strip()
            remark_full = re.sub(r"\b\d{4}[A-Z]{2}\b|\b\d{6}\b", "", remark_full).strip()
            remark_full = re.sub(r"--", "", remark_full).strip()
            remark_full = re.sub(r"\s+", " ", remark_full)

            if cp_name and extra_info:
                first_chunk = extra_info[0].split()[0]
                if len(first_chunk) <= 8 and any(w in first_chunk for w in ("公司", "有限", "店", "行", "厂", "社", "部", "中心")):
                    cp_name = cp_name + first_chunk

            dt = datetime.strptime(f"{date_s} 12:00:00", "%Y-%m-%d %H:%M:%S")
            seq_counter += 1
            file_txs.append(
                BankTx(
                    tx_id=f"NB-{date_s.replace('-', '')}-{seq_counter:05d}",
                    bank_account=acct,
                    dt=dt,
                    has_time=False,
                    amount=amt,
                    balance=bal,
                    summary=summary or "开户/其他",
                    channel="宁波银行",
                    counterparty=cp_name,
                    counterparty_acct=cp_acct,
                    remark=remark_full,
                    source_file=pf.name,
                    seq=seq_counter,
                )
            )
            i = j

        breaks = sum(
            1
            for a, b in zip(file_txs, file_txs[1:])
            if abs((a.balance + b.amount) - b.balance) > Decimal("0.01")
        )
        open_bal = (file_txs[0].balance - file_txs[0].amount) if file_txs else None
        close_bal = file_txs[-1].balance if file_txs else None
        tot_in = sum((t.amount for t in file_txs if t.amount > ZERO), ZERO)
        tot_out = sum((-t.amount for t in file_txs if t.amount < ZERO), ZERO)
        notes = []
        if hdr_in is not None and abs(hdr_in - tot_in) > Decimal("0.01"):
            notes.append(f"收入合计数偏差：表头 {hdr_in} vs 解析 {tot_in}")
        if hdr_out is not None and abs(hdr_out - tot_out) > Decimal("0.01"):
            notes.append(f"支出合计数偏差：表头 {hdr_out} vs 解析 {tot_out}")

        audits.append(
            BankFileAudit(
                file_name=pf.name,
                bank_account=acct,
                period_str=period_str,
                expected_rows=None,
                parsed_rows=len(file_txs),
                balance_breaks=breaks,
                opening_balance=open_bal,
                closing_balance=close_bal,
                total_in=tot_in,
                total_out=tot_out,
                notes=notes,
            )
        )

        for tx in file_txs:
            dedup_key = (tx.bank_account, tx.dt.strftime("%Y-%m-%d"), str(tx.amount), str(tx.balance), tx.summary)
            if dedup_key not in seen_keys:
                seen_keys.add(dedup_key)
                all_txs.append(tx)

    all_txs.sort(key=lambda x: (x.dt, x.seq))
    return all_txs, audits


# ---------------------------------------------------------------------------
# 4. 微信支付 XLSX 解析（纯标准库，支持新旧日期格式与多卡组合支付拆分）
# ---------------------------------------------------------------------------
def _col_to_idx(col_str: str) -> int:
    idx = 0
    for ch in col_str:
        if ch.isalpha():
            idx = idx * 26 + (ord(ch.upper()) - ord("A") + 1)
    return idx - 1


def _parse_excel_dt(raw: str) -> Optional[datetime]:
    s = raw.strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    try:
        n = float(s)
        if 40000 < n < 60000:
            return datetime(1899, 12, 30) + timedelta(days=n)
    except ValueError:
        pass
    return None


def _read_xlsx_rows(path: Path) -> List[List[str]]:
    ns = {"main": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(path) as z:
        shared: List[str] = []
        if "xl/sharedStrings.xml" in z.namelist():
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in root.findall("main:si", ns):
                shared.append("".join(t.text or "" for t in si.findall(".//main:t", ns)))
        sheets = sorted(n for n in z.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
        root = ET.fromstring(z.read(sheets[0]))
        rows: List[List[str]] = []
        for row_el in root.findall(".//main:sheetData/main:row", ns):
            row_dict: Dict[int, str] = {}
            max_c = -1
            for c in row_el.findall("main:c", ns):
                ref = c.attrib.get("r", "")
                m = re.match(r"([A-Z]+)", ref)
                ci = _col_to_idx(m.group(1)) if m else (max_c + 1)
                max_c = max(max_c, ci)
                t = c.attrib.get("t", "")
                v = c.find("main:v", ns)
                is_el = c.find("main:is", ns)
                val = ""
                if t == "s" and v is not None and v.text is not None:
                    val = shared[int(v.text)]
                elif t == "inlineStr" and is_el is not None:
                    val = "".join(x.text or "" for x in is_el.findall(".//main:t", ns))
                elif v is not None and v.text is not None:
                    val = v.text
                row_dict[ci] = val
            if max_c >= 0:
                rows.append([row_dict.get(k, "") for k in range(max_c + 1)])
        return rows


def parse_wechat_xlsx(folder: Path, cfg: AuditConfig) -> Tuple[List[ThirdPartyTx], Dict[str, int]]:
    txs: List[ThirdPartyTx] = []
    stats = {"files": 0, "raw_rows": 0, "dedup_dropped": 0, "combo_split": 0}
    if not folder.exists():
        return txs, stats

    seen_order_ids = set()
    seq = 0

    for wf in sorted(folder.glob("*.xlsx")):
        stats["files"] += 1
        rows = _read_xlsx_rows(wf)
        headers: Optional[List[str]] = None
        for r in rows:
            if r and r[0].strip() == "交易时间":
                headers = [x.strip() for x in r]
                continue
            if not headers or len(r) < 6:
                continue
            dt = _parse_excel_dt(r[0])
            if not dt:
                continue

            stats["raw_rows"] += 1
            d = dict(zip(headers, r + [""] * (len(headers) - len(r))))
            order_id = d.get("交易单号", "").strip()
            direction_raw = d.get("收/支", "").strip()
            direction = "中性" if direction_raw in ("/", "") else direction_raw
            amt = to_decimal(d.get("金额(元)", "0"))
            if amt == ZERO:
                continue

            dedup_key = (order_id, direction, str(amt)) if order_id else (dt.isoformat(), direction, str(amt), d.get("交易对方", ""))
            if dedup_key in seen_order_ids:
                stats["dedup_dropped"] += 1
                continue
            seen_order_ids.add(dedup_key)

            pm_raw = d.get("支付方式", "").strip()
            status = d.get("当前状态", "").strip()
            tx_type = d.get("交易类型", "").strip()
            cp = d.get("交易对方", "").strip()
            item = d.get("商品", "").strip()
            if item == "/":
                item = ""
            m_order = d.get("商户单号", "").strip()
            remark = d.get("备注", "").strip()
            if remark == "/":
                remark = ""

            fee_amt = ZERO
            m_fee = re.search(r"服务费[¥￥]?([\d,]+\.\d{2})", remark)
            if m_fee:
                fee_amt = to_decimal(m_fee.group(1))

            is_refund = ("退款" in tx_type) or (
                direction == "收入" and ("已退款" in status or "已全额退款" in status or "退还" in status)
            )

            combo_legs = re.findall(r"([^\n\r]+?)付款[¥￥]([\d,]+\.\d{2})", pm_raw)
            if len(combo_legs) >= 2:
                stats["combo_split"] += 1
                group_id = order_id or f"WX-COMBO-{dt.strftime('%Y%m%d%H%M%S')}"
                for leg_idx, (leg_pm, leg_amt_s) in enumerate(combo_legs, 1):
                    seq += 1
                    txs.append(
                        ThirdPartyTx(
                            tx_id=f"WX-{dt.strftime('%Y%m%d%H%M%S')}-{seq:05d}-L{leg_idx}",
                            platform="WECHAT",
                            dt=dt,
                            direction=direction,
                            amount=to_decimal(leg_amt_s),
                            pay_method_raw=leg_pm.strip(),
                            account=normalize_account_name(leg_pm, cfg),
                            has_promo_discount=False,
                            status=status,
                            tx_type=tx_type,
                            counterparty=cp,
                            item=item,
                            order_id=f"{order_id}#L{leg_idx}" if order_id else "",
                            merchant_order_id=m_order,
                            remark=f"{remark} [组合支付拆分 {leg_idx}/{len(combo_legs)}]".strip(),
                            is_refund=is_refund,
                            is_combo_leg=True,
                            combo_group_id=group_id,
                            source_file=wf.name,
                        )
                    )
                continue

            acct = normalize_account_name(pm_raw, cfg) or ACCT_WX_WALLET
            seq += 1
            txs.append(
                ThirdPartyTx(
                    tx_id=f"WX-{dt.strftime('%Y%m%d%H%M%S')}-{seq:05d}",
                    platform="WECHAT",
                    dt=dt,
                    direction=direction,
                    amount=amt,
                    pay_method_raw=pm_raw,
                    account=acct,
                    has_promo_discount=("立减" in pm_raw or "红包" in pm_raw or "优惠" in pm_raw or "抵扣" in pm_raw),
                    status=status,
                    tx_type=tx_type,
                    counterparty=cp,
                    item=item,
                    order_id=order_id,
                    merchant_order_id=m_order,
                    remark=remark,
                    is_refund=is_refund,
                    fee_amount=fee_amt,
                    source_file=wf.name,
                )
            )

    txs.sort(key=lambda x: x.dt)
    return txs, stats


# ---------------------------------------------------------------------------
# 5. 支付宝 CSV 解析（兼容新旧列数、编码、提取退款原单号）
# ---------------------------------------------------------------------------
def parse_alipay_csv(folder: Path, cfg: AuditConfig) -> Tuple[List[ThirdPartyTx], Dict[str, int]]:
    txs: List[ThirdPartyTx] = []
    stats = {"files": 0, "raw_rows": 0, "skipped_closed_or_zero": 0, "dedup_dropped": 0}
    if not folder.exists():
        return txs, stats

    seen_order_ids = set()
    seq = 0

    for af in sorted(folder.glob("*.csv")):
        stats["files"] += 1
        lines: List[str] = []
        for enc in ("utf-8-sig", "gb18030"):
            try:
                with open(af, encoding=enc) as f:
                    lines = f.readlines()
                if any("交易时间" in ln for ln in lines[:40]):
                    break
            except UnicodeDecodeError:
                continue

        hidx = next((idx for idx, ln in enumerate(lines) if ln.strip().startswith("交易时间,")), None)
        if hidx is None:
            continue

        for raw_row in csv.DictReader(lines[hidx:]):
            row = {k.strip(): (v.strip() if isinstance(v, str) else "") for k, v in raw_row.items() if k and k.strip()}
            dt_s = row.get("交易时间", "")
            if not re.match(r"^\d{4}-\d{2}-\d{2}", dt_s):
                continue

            stats["raw_rows"] += 1
            status = row.get("交易状态", "")
            amt = to_decimal(row.get("金额", "0"))
            pm_raw = row.get("收/付款方式", "")

            # 保留已付款且被全额退款关闭的原订单（有收付款方式），仅跳过未付款关闭单、失败单、0元抵扣与他人代付
            if status in ("还款失败", "等待付款") or amt == ZERO or "他人代付" in pm_raw:
                stats["skipped_closed_or_zero"] += 1
                continue
            if status == "交易关闭" and not pm_raw:
                stats["skipped_closed_or_zero"] += 1
                continue

            order_id = row.get("交易订单号", "").strip()
            direction_raw = row.get("收/支", "").strip()
            direction = "中性" if direction_raw in ("不计收支", "", "/") else direction_raw

            dedup_key = (order_id, direction, str(amt), status) if order_id else (dt_s, direction, str(amt), row.get("商品说明", ""))
            if dedup_key in seen_order_ids:
                stats["dedup_dropped"] += 1
                continue
            seen_order_ids.add(dedup_key)

            dt = datetime.strptime(dt_s[:19], "%Y-%m-%d %H:%M:%S")
            tx_type = row.get("交易分类", "")
            cp = row.get("交易对方", "") or row.get("对方账号", "")
            if cp == "/":
                cp = ""
            item = row.get("商品说明", "")
            m_order = row.get("商家订单号", "")
            remark = row.get("备注", "")

            has_promo = "&" in pm_raw or any(k in pm_raw for k in ("立减", "红包", "抵价券", "优惠", "抵扣"))
            primary_pm = pm_raw.split("&")[0].strip() if "&" in pm_raw else pm_raw
            acct = normalize_account_name(primary_pm, cfg)
            if not acct:
                if "收益发放" in item or "余额宝" in item or tx_type == "投资理财":
                    acct = ACCT_YUEBAO
                else:
                    acct = ACCT_ALI_BAL

            is_refund = (status == "退款成功") or item.startswith("退款-")
            orig_order_id = ""
            if is_refund and order_id:
                orig_order_id = re.split(r"[_*]", order_id)[0].strip()

            seq += 1
            txs.append(
                ThirdPartyTx(
                    tx_id=f"ALI-{dt.strftime('%Y%m%d%H%M%S')}-{seq:05d}",
                    platform="ALIPAY",
                    dt=dt,
                    direction=direction,
                    amount=amt,
                    pay_method_raw=pm_raw,
                    account=acct,
                    has_promo_discount=has_promo,
                    status=status,
                    tx_type=tx_type,
                    counterparty=cp,
                    item=item,
                    order_id=order_id,
                    merchant_order_id=m_order,
                    remark=remark,
                    orig_order_id=orig_order_id,
                    is_refund=is_refund,
                    source_file=af.name,
                )
            )

    txs.sort(key=lambda x: x.dt)
    return txs, stats
