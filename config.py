"""BeeCount（蜜蜂记账）多平台账单对账审计与清洗工具 - 配置模块。

所有个人敏感信息（卡号尾号、姓名、信用卡账号、公司/房东等私有规则）均通过
本地 `config.local.json` 注入（已在 .gitignore 忽略），代码仓库本身不含任何个人数据。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

# 标准化通用钱包/理财账户名
ACCT_WX_WALLET = "微信零钱"
ACCT_WX_LICAITONG = "理财通"
ACCT_ALI_BAL = "支付宝余额"
ACCT_YUEBAO = "余额宝"
ACCT_ANT_WEALTH = "蚂蚁财富"
ACCT_HUABEI = "花呗"
ACCT_REIMBURSE = "往来核销"

# BeeCount（蜜蜂记账）12 列原生 CSV 导入表头
BEECOUNT_HEADERS = [
    "类型",
    "分类",
    "二级分类",
    "金额",
    "币种",
    "账户",
    "转出账户",
    "转入账户",
    "备注",
    "时间",
    "标签",
    "附件",
]

# 通用全国商户分类规则（按顺序优先匹配；私有规则可在 config.local.json 的 custom_expense_rules 置顶扩展）
DEFAULT_EXPENSE_CATEGORY_RULES: List[Tuple[str, str, List[str]]] = [
    ("信用卡/白条消费", "", ["京东白条", "京东金融", "抖音月付", "白条还款", "信用卡还款"]),
    (
        "交通出行",
        "养车停车",
        [
            "途虎养车", "停车", "临停", "月租车", "ETC", "加油", "中石化", "中石油",
            "中国石化", "中国石油", "壳牌", "车险", "违章", "洗车", "汽车", "高速",
            "泊车", "捷停车", "ETCP",
        ],
    ),
    (
        "交通出行",
        "公共交通",
        [
            "12306", "中铁网络", "火车票", "铁路", "滴滴", "T3出行", "高德打车", "曹操",
            "享道", "打车", "出行", "地铁", "公交", "巴士", "metrofastpass", "公共交通卡",
            "长途客运", "客运", "交通运输", "哈啰", "青桔", "美团单车", "共享单车",
            "自行车", "航空", "机票", "携程", "去哪儿", "飞猪", "同程", "航旅",
        ],
    ),
    (
        "居住",
        "房租水电",
        [
            "房租", "租房", "自如", "链家", "贝壳", "物业", "水费", "电费", "燃气",
            "煤气", "国家电网", "电力", "自来水", "宽带", "房东", "押金",
        ],
    ),
    (
        "生活缴费",
        "通讯充值",
        [
            "中国移动", "中国联通", "中国电信", "联合网络通信", "话费", "交费", "充值",
            "流量", "缴费",
        ],
    ),
    (
        "学习订阅",
        "数码软件",
        [
            "Apple", "apple.com", "iCloud", "云上贵州", "OpenAI", "ChatGPT", "Claude",
            "DeepSeek", "深度求索", "Cursor", "GitHub", "Google", "Steam", "腾讯云", "阿里云",
            "华为云", "VPS",
            "百度网盘", "WPS", "Notion", "Obsidian", "会员", "VIP", "极客时间", "得到",
            "知乎", "B站", "哔哩哔哩", "网易云音乐", "QQ音乐", "爱奇艺", "腾讯视频",
            "优酷", "迅雷", "夸克",
        ],
    ),
    (
        "学习订阅",
        "书籍教育",
        [
            "校园一卡通", "新华书店", "书店", "图书", "考试", "报名费", "培训", "课程",
            "学费", "大学", "学院", "教育",
        ],
    ),
    (
        "医疗健康",
        "",
        [
            "医院", "药房", "药店", "大药房", "诊所", "体检", "牙科", "口腔", "眼科",
            "医保", "挂号", "卫生", "益丰", "老百姓大药房", "叮当快药", "平安好医生",
            "微医", "疫苗",
        ],
    ),
    (
        "运动娱乐",
        "运动健身",
        [
            "羽毛球", "羽球", "健身", "游泳", "篮球", "足球", "网球", "球馆",
            "体育", "运动", "迪卡侬", "乐刻", "威尔仕",
        ],
    ),
    (
        "运动娱乐",
        "休闲游戏",
        [
            "部落冲突", "王者荣耀", "米哈游", "原神", "游戏", "电影", "影城", "影院",
            "猫眼", "淘票票", "KTV", "剧本", "桌游", "轰趴", "密室", "台球", "网吧",
            "网咖", "景点", "门票", "公园", "迪士尼", "乐园", "签证", "旅游", "酒店",
            "民宿", "宾馆", "体彩",
        ],
    ),
    (
        "餐饮",
        "",
        [
            "餐饮", "餐厅", "饭店", "食堂", "美食", "外卖", "美团", "三快在线", "汉海信息",
            "饿了么", "肯德基", "麦当劳", "星巴克", "瑞幸", "luckin", "库迪", "霸王茶姬",
            "蜜雪冰城", "喜茶", "奈雪", "茶百道", "一点点", "古茗", "沪上阿姨", "咖啡",
            "coffee", "奶茶", "火锅", "烧烤", "涮吧", "麻辣烫", "馄饨", "饺子", "拉面",
            "小面", "大排面", "汤面", "面馆", "米线", "包子", "小笼包", "生煎", "灌汤包",
            "烧饼", "灌饼", "煎饼", "凉皮", "肉夹馍", "七鲜小厨", "黄焖鸡", "沙县",
            "猪脚饭", "盖浇饭", "快餐", "牛肉", "牛肉汤", "羊肉汤", "烤肉", "日料", "寿司",
            "寿喜烧", "披萨", "汉堡", "炸鸡", "烤鱼", "酸菜鱼", "好利来", "面包", "烘焙",
            "蛋糕", "零食", "来伊份", "良品铺子", "绝味", "周黑鸭", "煌上煌", "水果",
            "鲜果", "果园", "茶业", "茶叶", "食品", "小吃", "早餐", "午餐", "晚餐", "夜宵",
            "罗森", "LAWSON", "全家", "7-ELEVEN", "711", "便利店", "盒马", "叮咚买菜",
            "山姆", "奥乐齐", "大润发", "永辉", "沃尔玛", "超市", "自贩机", "售货机",
            "零售柜", "智慧零售", "饮品", "矿泉水",
        ],
    ),
    (
        "购物",
        "",
        [
            "京东", "网银在线", "淘宝", "天猫", "拼多多", "抖音", "微信小店", "唯品会",
            "得物", "小米", "华为", "网易严选", "名创优品", "屈臣氏", "优衣库", "李宁",
            "耐克", "阿迪达斯", "安踏", "森马", "MUJI", "无印良品", "宜家", "商贸", "贸易",
            "服饰", "服装", "鞋", "项链", "数码", "电子", "顺丰", "菜鸟", "快递", "驿站",
            "邮政", "美发", "理发", "剪发", "洗衣", "干洗", "充电宝", "竹芒", "怪兽充电",
            "街电", "小电", "商城", "购物", "日用", "百货", "杂货",
        ],
    ),
    (
        "人情往来",
        "",
        [
            "红包", "群收款", "礼金", "份子", "转账",
        ],
    ),
]

# 支付宝原始交易分类 -> 本账本一级分类兜底映射
ALIPAY_CAT_FALLBACK = {
    "餐饮美食": ("餐饮", ""),
    "交通出行": ("交通出行", ""),
    "日用百货": ("购物", ""),
    "服饰装扮": ("购物", "服饰"),
    "数码电器": ("购物", "数码"),
    "美容美发": ("购物", "个护美发"),
    "家居家装": ("居住", "家居"),
    "住房物业": ("居住", "房租水电"),
    "充值缴费": ("生活缴费", ""),
    "教育培训": ("学习订阅", "教育"),
    "文化休闲": ("运动娱乐", ""),
    "运动户外": ("运动娱乐", "运动健身"),
    "医疗健康": ("医疗健康", ""),
    "酒店旅游": ("运动娱乐", "旅行"),
    "生活服务": ("购物", "生活服务"),
    "商业服务": ("购物", "商业服务"),
    "爱车养车": ("交通出行", "养车停车"),
    "亲友代付": ("人情往来", ""),
    "转账红包": ("人情往来", ""),
    "公益捐赠": ("其他", "公益"),
}


@dataclass
class AuditConfig:
    """运行时配置对象（支持从 config.local.json 覆盖，也可零配置开箱即用）。"""

    data_dir: Path
    output_dir: Path
    overrides_path: Path
    owner_name: str = ""
    card_last4_to_account: Dict[str, str] = field(default_factory=dict)
    external_credit_card_last4: Set[str] = field(default_factory=set)
    external_credit_card_accounts: Set[str] = field(default_factory=set)
    external_credit_keywords: List[str] = field(
        default_factory=lambda: [
            "京东白条",
            "网银在线-京东白条",
            "网银在线-京东金融",
            "京东金融",
            "抖音月付",
            "白条还款",
            "信用卡还款",
        ]
    )
    securities_account_name: str = "证券账户"
    securities_keywords: List[str] = field(
        default_factory=lambda: ["银证转账", "证券股份有限公司"]
    )
    reserve_fund_keywords: List[str] = field(
        default_factory=lambda: ["备用金", "归还备用金"]
    )
    reimbursement_keywords: List[str] = field(
        default_factory=lambda: ["报销款", "报销"]
    )
    reimbursable_expense_keywords: List[str] = field(default_factory=list)
    expense_category_rules: List[Tuple[str, str, List[str]]] = field(
        default_factory=lambda: list(DEFAULT_EXPENSE_CATEGORY_RULES)
    )

    @property
    def dir_wechat(self) -> Path:
        return self.data_dir / "微信"

    @property
    def dir_alipay(self) -> Path:
        return self.data_dir / "支付宝"

    @property
    def dir_icbc(self) -> Path:
        return self.data_dir / "中国工商银行"

    @property
    def dir_boc(self) -> Path:
        return self.data_dir / "中国银行"

    @property
    def dir_ningbo(self) -> Path:
        return self.data_dir / "宁波银行"


def load_config(
    data_dir: Path,
    output_dir: Optional[Path] = None,
    config_file: Optional[Path] = None,
    overrides_file: Optional[Path] = None,
) -> AuditConfig:
    """加载运行配置：默认规则 + 可选 JSON 配置文件覆盖。"""
    repo_dir = Path(__file__).resolve().parent
    out_dir = output_dir or (data_dir / "output")
    ov_path = overrides_file or (repo_dir / "manual_overrides.csv")

    cfg = AuditConfig(
        data_dir=data_dir,
        output_dir=out_dir,
        overrides_path=ov_path,
    )

    # 优先读取显式传入的 --config，其次查找 repo 根目录或 data_dir 下的 config.local.json
    candidates = [config_file] if config_file else [repo_dir / "config.local.json", data_dir / "config.local.json"]
    chosen = next((p for p in candidates if p and p.exists()), None)
    if chosen:
        raw = json.loads(chosen.read_text(encoding="utf-8"))
        cfg.owner_name = str(raw.get("owner_name", "")).strip()
        cfg.card_last4_to_account = {str(k): str(v) for k, v in raw.get("card_last4_to_account", {}).items()}
        cfg.external_credit_card_last4 = {str(x) for x in raw.get("external_credit_card_last4", [])}
        cfg.external_credit_card_accounts = {str(x) for x in raw.get("external_credit_card_accounts", [])}
        if "external_credit_keywords" in raw:
            cfg.external_credit_keywords = list(raw["external_credit_keywords"])
        if "securities_account_name" in raw:
            cfg.securities_account_name = str(raw["securities_account_name"]).strip() or "证券账户"
        if "securities_keywords" in raw:
            cfg.securities_keywords = list(raw["securities_keywords"])
        if "reserve_fund_keywords" in raw:
            cfg.reserve_fund_keywords = list(raw["reserve_fund_keywords"])
        if "reimbursement_keywords" in raw:
            cfg.reimbursement_keywords = list(raw["reimbursement_keywords"])
        if "reimbursable_expense_keywords" in raw:
            cfg.reimbursable_expense_keywords = list(raw["reimbursable_expense_keywords"])

        # 将用户自定义分类规则置顶，优先于通用默认规则生效
        custom_rules = []
        for item in raw.get("custom_expense_rules", []):
            if isinstance(item, list) and len(item) == 3:
                custom_rules.append((str(item[0]), str(item[1]), [str(k) for k in item[2]]))
        if custom_rules:
            cfg.expense_category_rules = custom_rules + list(DEFAULT_EXPENSE_CATEGORY_RULES)

    return cfg
