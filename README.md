# BeeCount-importer

一个用于将 **微信支付、支付宝、中国工商银行、中国银行、宁波银行** 账单自动对账去重、退款冲正、分类清洗，并导出为 **[蜜蜂记账（BeeCount）](https://beecount.app/)** 原生 CSV 格式与 Markdown 审计报告的本地工具。

> 零第三方 Python 包依赖（纯 Python 标准库 + Poppler `pdftotext`），全程本地离线运行，不上传任何财务隐私数据。

---

## 核心特性

### 1. 多源账单解析 & 余额链完整性校验
- **微信支付（`.xlsx`）**：纯标准库解析，同时兼容老版文本日期与新版 Excel 序列号日期；自动拆分**多卡组合支付**（如同时扣两张储蓄卡）；自动提取零钱提现手续费。
- **支付宝（`.csv`）**：自动识别 `UTF-8` / `GB18030` 编码，兼容 11 列老版与 12 列新版账单；自动过滤未付款关闭单、0 元骑行卡抵扣与他人代付。
- **中国工商银行（`.pdf`）**：兼容标准 2 行与「中间业务后台」3 行折行排版，自动核对页脚笔数与逐笔余额链。
- **中国银行（`.pdf`）**：自动反转倒序流水、拼接多行折行附言与对方户名，校验余额连续性。
- **宁波银行（`.pdf`）**：支持无时分秒日期匹配，自动核对表头合并收支统计与余额连续性。

### 2. 银行卡为核心的跨平台去重与闭环审计
- **银行快捷支付消重**：将银行流水中的快捷/无卡支付按「同卡 + 金额 + 时间窗口」与微信/支付宝精准配对，保留第三方商户商品详情，同时锁定银行实扣金额（自动处理**红包/随机立减差额**、**微信提现 0.1% 手续费**以及银行**夜间隔夜批处理清算**）。
- **数学级闭环核验**：对每张银行卡自动校验 `期初余额 + 流入 - 流出 == 期末余额` 以及 `总账银行现金流 == 银行净变动（目标误差 ¥0.00）`。

### 3. 财务级清洗（告别报表失真）
- **退款自动冲正**：
  - 支付宝按退款订单号前缀精确关联原交易单号（包含“已付款后全额退款导致原单状态变为 `交易关闭`”的订单）；
  - 微信支持商户退款与“转账-退款（对方为 `/`）”智能配对；
  - 全额退款双向抵消，部分退款按净额冲减原支出分类，不再把退款虚增成“收入”。
- **余额宝日收益按月折叠**：将一年 365 条 `0.01` 元级每日收益自动汇总为 12 条月度利息收入。
- **清晰划分收支 / 转账 / 往来**：
  - 余额宝、蚂蚁财富、理财通、银证转账自动归类为 `转账 - 投资`；
  - 储蓄卡还外部信用卡/京东白条可记为 `支出 - 信用卡消费`（兼顾省心与储蓄卡余额闭环）；
  - 公司备用金、报销款可独立划归 `往来核销`（BeeCount 中以中转户转账入账，不污染日常收支统计）。

### 4. BeeCount（蜜蜂记账）原生兼容导出与按月增量模式
- 输出与蜜蜂记账完全兼容的 **12 列标准 CSV（`UTF-8-BOM` + `LF`）**，支持全量文件 `beecount_import_all.csv`、按年拆分文件 `beecount_import_YYYY.csv`，以及按月/按日期区间的**安全增量文件** `beecount_import_incremental_*.csv`。
- **增量导出余额守恒保护**：全量重算后提取指定窗口（`--month YYYY-MM` 或 `--since / --until`），对「原单在前期、退款在本期」的跨期退款自动保留为本期退款入账并跳过跨期 XREF 转账，确保逐月增量追加导入与一次性全量导入的每个账户余额误差恒为 `¥0.00`。
- 支持通过 `config.local.json` 与 `manual_overrides.csv` 维护私有商户规则与单笔人工修正，重跑脚本永久保留且默认被 `.gitignore` 忽略。

---

## 环境依赖

- Python `3.9+`（**无需 `pip install` 任何第三方库**）
- Poppler `pdftotext`（仅用于解析银行 PDF 流水）：
  - **macOS**：`brew install poppler`
  - **Ubuntu / Debian**：`sudo apt-get install poppler-utils`

---

## 目录结构约定

将导出的原始账单按平台放进你的数据目录（例如 `./data`）：

```text
data/
├── 微信/          # 微信支付导出的 .xlsx 文件（可放多个季度/年份，自动跨文件去重）
├── 支付宝/        # 支付宝导出的 .csv 文件
├── 中国工商银行/  # 工行历史明细 .pdf（导出时建议勾选「显示对方户名/附言」）
├── 中国银行/      # 中行交易流水明细 .pdf
└── 宁波银行/      # 宁波银行交易流水 .pdf
```

> 所有目录均可选：例如你只使用微信 + 支付宝 + 工行，只放对应目录即可运行。

---

## 快速开始

### 1. 克隆仓库并准备本地配置（可选）

```bash
git clone https://github.com/Holmses/BeeCount-importer.git
cd BeeCount-importer

# 可选：复制私有配置模板（已加入 .gitignore，不会上传到 Git）
cp config.example.json config.local.json
cp manual_overrides.example.csv manual_overrides.csv
```

在 `config.local.json` 中可按需配置：
- `owner_name`：本人姓名（用于自动识别他行同名跨行互转为内部转账）；
- `card_last4_to_account`：各银行卡尾号映射；
- `external_credit_card_last4` / `external_credit_card_accounts`：不单独导明细的信用卡尾号或账号（储蓄卡还款直接记入消费）；
- `custom_expense_rules`：自定义高频商户规则（如公司食堂、房东/公寓、常去球馆等，优先于内置通用规则生效）。

### 2. 一键运行对账与转换

```bash
# 全量对账并导出全部年份
python3 audit_pipeline.py --data-dir /path/to/your/statements --output-dir /path/to/output

# 按月增量导出（推荐日常月结使用：全量校验闭环后，仅导出该月增量 CSV 追加导入）
python3 audit_pipeline.py --data-dir /path/to/your/statements --output-dir /path/to/output --month 2027-01

# 或自定义起止日期增量导出
python3 audit_pipeline.py --data-dir /path/to/your/statements --output-dir /path/to/output --since 2027-01-01 --until 2027-01-31
```

运行完成后会在输出目录生成：

| 输出文件 | 说明 |
|---|---|
| `beecount_import_all.csv` | 可直接导入 **蜜蜂记账（BeeCount）** 的全量清洗 CSV |
| `beecount_import_YYYY.csv` | 按自然年拆分的 BeeCount 导入 CSV |
| `beecount_import_incremental_*.csv` | 传入 `--month` 或 `--since` 时生成的安全增量 CSV（含跨期退款余额保护，可直接追加导入现有账本） |
| `audit_report.md` | 完整 Markdown 审计报告（数据覆盖、银行余额闭环、年度/月度收支、分类占比、投资流向、往来核销、大额核查） |
| `ledger_clean.csv` | 清洗后的净有效明细总账（适合 Excel / 透视表二次分析） |
| `ledger_raw_audit.csv` | 全量原始审计留痕（含已冲抵退款与已折叠余额宝收益） |
| `unmatched_bank_payments.csv` | 未匹配微信/支付宝的银行快捷/无卡支付清单（按金额降序） |
| `intercompany_reimbursement.csv` | 备用金与公司报销往来核销明细 |

### 3. 导入蜜蜂记账（BeeCount）

1. 在蜜蜂记账中**新建一个空账本**（或确保当前账本无重复历史记录）。
2. 进入 **「我的 → 数据导入/导出 → 导入 CSV」**，选择生成的 `beecount_import_all.csv`（或单年文件）。
3. 导入完成后，在账户页面将各真实账户的**当前余额**校准为各银行/钱包 App 当天的实际余额，并可将 `往来核销` 等中转账户勾选为「不计入总资产」。

---

## 隐私与安全

- `.gitignore` 已默认屏蔽所有 `*.pdf`、`*.xlsx`、`*.csv`、`data/`、`output/`、`config.local.json`、`manual_overrides.csv` 以及默认银行/支付中文目录。
- 请务必将个人卡号、姓名、私有商户规则仅写在 `config.local.json` 或 `manual_overrides.csv` 中，避免提交到公开仓库。

## 相关项目

- 如果你使用纯文本复式记账引擎 Beancount，可以参考同系列仓库：[Holmses/Beancount-importer](https://github.com/Holmses/Beancount-importer)

## License

[MIT](./LICENSE)
