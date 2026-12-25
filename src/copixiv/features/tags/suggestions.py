"""On-demand tag alias similarity suggester computed from Rust ``tag_counts()``."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Sequence

from copixiv.core.text import normalize_tag

_MAX_CANDIDATES = 50
_PREFIX_CANDIDATE_CAP = 200
_SCAN_FLOOR = 20
_SCAN_CAP = 200

# Curated zero-dependency Traditional Chinese & Japanese Shinjitai/Kyujitai ->
# Simplified Chinese single-character mapping used ONLY for similarity matching.
# Original tag names are always preserved verbatim in returned DTOs.
_TRAD_TO_SIMP_MAP: dict[str, str] = {
    "兩": "两",
    "嚴": "严",
    "喪": "丧",
    "個": "个",
    "豐": "丰",
    "臨": "临",
    "為": "为",
    "麗": "丽",
    "舉": "举",
    "義": "义",
    "樂": "乐",
    "楽": "乐",
    "喬": "乔",
    "習": "习",
    "鄉": "乡",
    "書": "书",
    "買": "买",
    "亂": "乱",
    "爭": "争",
    "雲": "云",
    "亞": "亚",
    "產": "产",
    "親": "亲",
    "僅": "仅",
    "從": "从",
    "従": "从",
    "倉": "仓",
    "儀": "仪",
    "們": "们",
    "價": "价",
    "眾": "众",
    "優": "优",
    "會": "会",
    "傘": "伞",
    "偉": "伟",
    "傳": "传",
    "伝": "传",
    "傷": "伤",
    "倫": "伦",
    "偽": "伪",
    "偵": "侦",
    "側": "侧",
    "僑": "侨",
    "傑": "杰",
    "備": "备",
    "傢": "家",
    "傭": "佣",
    "債": "债",
    "傾": "倾",
    "億": "亿",
    "儲": "储",
    "兒": "儿",
    "黨": "党",
    "蘭": "兰",
    "關": "关",
    "興": "兴",
    "茲": "兹",
    "養": "养",
    "獸": "兽",
    "獣": "兽",
    "內": "内",
    "岡": "冈",
    "冊": "册",
    "寫": "写",
    "軍": "军",
    "農": "农",
    "馮": "冯",
    "沖": "冲",
    "決": "决",
    "況": "况",
    "凍": "冻",
    "淨": "净",
    "涼": "凉",
    "減": "减",
    "幾": "几",
    "鳳": "凤",
    "憑": "凭",
    "凱": "凯",
    "擊": "击",
    "創": "创",
    "劃": "划",
    "劇": "剧",
    "劉": "刘",
    "則": "则",
    "剛": "刚",
    "刪": "删",
    "別": "别",
    "劑": "剂",
    "劍": "剑",
    "剣": "剑",
    "剝": "剥",
    "勸": "劝",
    "辦": "办",
    "務": "务",
    "動": "动",
    "勵": "励",
    "勁": "劲",
    "勞": "劳",
    "勢": "势",
    "勳": "勋",
    "匯": "汇",
    "區": "区",
    "醫": "医",
    "華": "华",
    "協": "协",
    "單": "单",
    "賣": "卖",
    "盧": "卢",
    "衛": "卫",
    "卻": "却",
    "廠": "厂",
    "廳": "厅",
    "歷": "历",
    "歴": "历",
    "厲": "厉",
    "壓": "压",
    "厭": "厌",
    "廁": "厕",
    "廂": "厢",
    "廈": "厦",
    "廚": "厨",
    "參": "参",
    "雙": "双",
    "發": "发",
    "髮": "发",
    "變": "变",
    "敘": "叙",
    "疊": "叠",
    "葉": "叶",
    "號": "号",
    "嘆": "叹",
    "後": "后",
    "嚇": "吓",
    "呂": "吕",
    "嗎": "吗",
    "噸": "吨",
    "聽": "听",
    "啟": "启",
    "吳": "吴",
    "吶": "呐",
    "員": "员",
    "嗆": "呛",
    "嗚": "呜",
    "詠": "咏",
    "啞": "哑",
    "問": "问",
    "喚": "唤",
    "噴": "喷",
    "囉": "啰",
    "團": "团",
    "園": "园",
    "圍": "围",
    "國": "国",
    "圖": "图",
    "図": "图",
    "圓": "圆",
    "聖": "圣",
    "場": "场",
    "壞": "坏",
    "壊": "坏",
    "塊": "块",
    "堅": "坚",
    "壇": "坛",
    "墮": "堕",
    "壘": "垒",
    "牆": "墙",
    "壯": "壮",
    "聲": "声",
    "壺": "壶",
    "處": "处",
    "複": "复",
    "復": "复",
    "夠": "够",
    "夢": "梦",
    "夥": "伙",
    "奪": "夺",
    "奮": "奋",
    "獎": "奖",
    "奧": "奥",
    "妝": "妆",
    "婦": "妇",
    "媽": "妈",
    "娛": "娱",
    "婁": "娄",
    "嬌": "娇",
    "學": "学",
    "孫": "孙",
    "寧": "宁",
    "實": "实",
    "実": "实",
    "審": "审",
    "寬": "宽",
    "寵": "宠",
    "寶": "宝",
    "宮": "宫",
    "將": "将",
    "專": "专",
    "尋": "寻",
    "對": "对",
    "対": "对",
    "導": "导",
    "層": "层",
    "屬": "属",
    "島": "岛",
    "峽": "峡",
    "嵐": "岚",
    "嶺": "岭",
    "嶽": "岳",
    "巔": "巅",
    "帥": "帅",
    "師": "师",
    "帳": "帐",
    "帶": "带",
    "幫": "帮",
    "幹": "干",
    "廣": "广",
    "莊": "庄",
    "慶": "庆",
    "庫": "库",
    "應": "应",
    "応": "应",
    "廟": "庙",
    "廢": "废",
    "開": "开",
    "異": "异",
    "張": "张",
    "強": "强",
    "彈": "弹",
    "歸": "归",
    "帰": "归",
    "當": "当",
    "錄": "录",
    "録": "录",
    "徹": "彻",
    "徵": "征",
    "懷": "怀",
    "態": "态",
    "憐": "怜",
    "總": "总",
    "総": "总",
    "戀": "恋",
    "恆": "恒",
    "惡": "恶",
    "悪": "恶",
    "惱": "恼",
    "愛": "爱",
    "憤": "愤",
    "慘": "惨",
    "憂": "忧",
    "憶": "忆",
    "憲": "宪",
    "懸": "悬",
    "懼": "惧",
    "戲": "戏",
    "戰": "战",
    "戦": "战",
    "戶": "户",
    "拋": "抛",
    "擇": "择",
    "擔": "担",
    "據": "据",
    "擁": "拥",
    "擬": "拟",
    "擴": "扩",
    "攝": "摄",
    "擺": "摆",
    "擾": "扰",
    "斷": "断",
    "無": "无",
    "時": "时",
    "術": "术",
    "機": "机",
    "殺": "杀",
    "雜": "杂",
    "權": "权",
    "條": "条",
    "來": "来",
    "楊": "杨",
    "極": "极",
    "構": "构",
    "槍": "枪",
    "楓": "枫",
    "業": "业",
    "標": "标",
    "樓": "楼",
    "樣": "样",
    "樹": "树",
    "橋": "桥",
    "橫": "横",
    "櫻": "樱",
    "桜": "樱",
    "欄": "栏",
    "歡": "欢",
    "歐": "欧",
    "歲": "岁",
    "殘": "残",
    "殞": "陨",
    "殲": "歼",
    "毀": "毁",
    "氣": "气",
    "沒": "没",
    "淚": "泪",
    "淺": "浅",
    "測": "测",
    "溫": "温",
    "漢": "汉",
    "滿": "满",
    "漸": "渐",
    "漁": "渔",
    "潛": "潜",
    "潔": "洁",
    "澤": "泽",
    "沢": "泽",
    "濃": "浓",
    "濟": "济",
    "濤": "涛",
    "濕": "湿",
    "灣": "湾",
    "澀": "涩",
    "燈": "灯",
    "災": "灾",
    "煙": "烟",
    "熱": "热",
    "燒": "烧",
    "營": "营",
    "燦": "灿",
    "爛": "烂",
    "爾": "尔",
    "獨": "独",
    "獄": "狱",
    "獅": "狮",
    "獵": "猎",
    "貓": "猫",
    "獻": "献",
    "現": "现",
    "瑪": "玛",
    "環": "环",
    "畫": "画",
    "盡": "尽",
    "監": "监",
    "盤": "盘",
    "睜": "睁",
    "瞞": "瞒",
    "矚": "瞩",
    "矯": "矫",
    "確": "确",
    "碼": "码",
    "禮": "礼",
    "禍": "祸",
    "禪": "禅",
    "離": "离",
    "種": "种",
    "稱": "称",
    "積": "积",
    "穩": "稳",
    "窮": "穷",
    "窺": "窥",
    "競": "竞",
    "筆": "笔",
    "築": "筑",
    "簡": "简",
    "節": "节",
    "範": "范",
    "籠": "笼",
    "簽": "签",
    "類": "类",
    "紅": "红",
    "約": "约",
    "級": "级",
    "紀": "纪",
    "純": "纯",
    "納": "纳",
    "紙": "纸",
    "紛": "纷",
    "終": "终",
    "組": "组",
    "結": "结",
    "絕": "绝",
    "絡": "络",
    "給": "给",
    "統": "统",
    "絲": "丝",
    "經": "经",
    "経": "经",
    "綜": "综",
    "綠": "绿",
    "維": "维",
    "綱": "纲",
    "網": "网",
    "緊": "紧",
    "緒": "绪",
    "線": "线",
    "練": "练",
    "細": "细",
    "織": "织",
    "繪": "绘",
    "絵": "绘",
    "繼": "继",
    "續": "续",
    "続": "续",
    "編": "编",
    "緣": "缘",
    "縁": "缘",
    "縮": "缩",
    "縱": "纵",
    "羅": "罗",
    "罷": "罢",
    "罰": "罚",
    "罵": "骂",
    "聞": "闻",
    "聯": "联",
    "聰": "聪",
    "職": "职",
    "肅": "肃",
    "勝": "胜",
    "脫": "脱",
    "脹": "胀",
    "腦": "脑",
    "腳": "脚",
    "臉": "脸",
    "臘": "腊",
    "臟": "脏",
    "與": "与",
    "舊": "旧",
    "艦": "舰",
    "艱": "艰",
    "藝": "艺",
    "萬": "万",
    "蒼": "苍",
    "蘇": "苏",
    "蘋": "苹",
    "薩": "萨",
    "藥": "药",
    "藍": "蓝",
    "蘿": "萝",
    "虛": "虚",
    "虧": "亏",
    "蟲": "虫",
    "蝕": "蚀",
    "補": "补",
    "裝": "装",
    "裡": "里",
    "裏": "里",
    "製": "制",
    "襲": "袭",
    "見": "见",
    "覺": "觉",
    "覚": "觉",
    "覽": "览",
    "觀": "观",
    "観": "观",
    "觸": "触",
    "計": "计",
    "訂": "订",
    "訊": "讯",
    "記": "记",
    "討": "讨",
    "訓": "训",
    "託": "托",
    "訪": "访",
    "設": "设",
    "許": "许",
    "訴": "诉",
    "診": "诊",
    "詞": "词",
    "譯": "译",
    "訳": "译",
    "試": "试",
    "詩": "诗",
    "話": "话",
    "該": "该",
    "詳": "详",
    "語": "语",
    "誤": "误",
    "說": "说",
    "説": "说",
    "請": "请",
    "諸": "诸",
    "諾": "诺",
    "讀": "读",
    "読": "读",
    "課": "课",
    "誰": "谁",
    "調": "调",
    "談": "谈",
    "謀": "谋",
    "謂": "谓",
    "講": "讲",
    "謝": "谢",
    "證": "证",
    "証": "证",
    "識": "识",
    "譜": "谱",
    "議": "议",
    "護": "护",
    "譽": "誉",
    "讓": "让",
    "讚": "赞",
    "謎": "谜",
    "謠": "谣",
    "謊": "谎",
    "謹": "谨",
    "評": "评",
    "論": "论",
    "認": "认",
    "艷": "艳",
    "貝": "贝",
    "負": "负",
    "財": "财",
    "貧": "贫",
    "貨": "货",
    "責": "责",
    "貴": "贵",
    "費": "费",
    "貼": "贴",
    "貿": "贸",
    "賀": "贺",
    "資": "资",
    "賊": "贼",
    "賓": "宾",
    "賞": "赏",
    "賢": "贤",
    "質": "质",
    "賭": "赌",
    "賴": "赖",
    "賺": "赚",
    "賽": "赛",
    "贈": "赠",
    "贏": "赢",
    "贖": "赎",
    "趕": "赶",
    "趨": "趋",
    "躍": "跃",
    "蹤": "踪",
    "軀": "躯",
    "車": "车",
    "軒": "轩",
    "軟": "软",
    "較": "较",
    "載": "载",
    "輔": "辅",
    "輕": "轻",
    "輛": "辆",
    "輝": "辉",
    "輩": "辈",
    "輪": "轮",
    "輯": "辑",
    "輸": "输",
    "轉": "转",
    "転": "转",
    "轟": "轰",
    "辭": "辞",
    "辯": "辩",
    "這": "这",
    "進": "进",
    "遠": "远",
    "違": "违",
    "連": "连",
    "週": "周",
    "遙": "遥",
    "遜": "逊",
    "遲": "迟",
    "適": "适",
    "遷": "迁",
    "選": "选",
    "遺": "遗",
    "邁": "迈",
    "還": "还",
    "邊": "边",
    "邏": "逻",
    "運": "运",
    "過": "过",
    "達": "达",
    "郵": "邮",
    "鄰": "邻",
    "醜": "丑",
    "醬": "酱",
    "釋": "释",
    "釈": "释",
    "針": "针",
    "釣": "钓",
    "鈍": "钝",
    "鈴": "铃",
    "銀": "银",
    "銃": "铳",
    "銅": "铜",
    "銘": "铭",
    "銷": "销",
    "鋒": "锋",
    "鋼": "钢",
    "錢": "钱",
    "錦": "锦",
    "錯": "错",
    "鍵": "键",
    "鍋": "锅",
    "鍛": "锻",
    "鎖": "锁",
    "鎮": "镇",
    "鏡": "镜",
    "鐘": "钟",
    "鐵": "铁",
    "鉄": "铁",
    "鑑": "鉴",
    "鑒": "鉴",
    "鑽": "钻",
    "長": "长",
    "門": "门",
    "閃": "闪",
    "閉": "闭",
    "閑": "闲",
    "閒": "闲",
    "間": "间",
    "悶": "闷",
    "閘": "闸",
    "鬧": "闹",
    "閨": "闺",
    "閣": "阁",
    "閥": "阀",
    "閱": "阅",
    "閹": "阉",
    "閻": "阎",
    "闊": "阔",
    "闌": "阑",
    "闖": "闯",
    "闡": "阐",
    "隊": "队",
    "階": "阶",
    "際": "际",
    "陸": "陆",
    "陳": "陈",
    "陰": "阴",
    "陽": "阳",
    "陣": "阵",
    "險": "险",
    "隨": "随",
    "隱": "隐",
    "難": "难",
    "雞": "鸡",
    "雛": "雏",
    "雖": "虽",
    "電": "电",
    "霧": "雾",
    "靈": "灵",
    "霊": "灵",
    "靜": "静",
    "響": "响",
    "頁": "页",
    "頂": "顶",
    "項": "项",
    "順": "顺",
    "須": "须",
    "預": "预",
    "頑": "顽",
    "頓": "顿",
    "領": "领",
    "頭": "头",
    "頻": "频",
    "顆": "颗",
    "題": "题",
    "額": "额",
    "顏": "颜",
    "願": "愿",
    "顛": "颠",
    "顧": "顾",
    "顯": "显",
    "風": "风",
    "飄": "飘",
    "飛": "飞",
    "飢": "饥",
    "飯": "饭",
    "飲": "饮",
    "飾": "饰",
    "飽": "饱",
    "飼": "饲",
    "餅": "饼",
    "餓": "饿",
    "餘": "余",
    "館": "馆",
    "饋": "馈",
    "饑": "饥",
    "饒": "饶",
    "馬": "马",
    "驅": "驱",
    "駐": "驻",
    "駕": "驾",
    "駛": "驶",
    "駝": "驼",
    "騎": "骑",
    "騙": "骗",
    "騷": "骚",
    "驗": "验",
    "驚": "惊",
    "驛": "驿",
    "驟": "骤",
    "驢": "驴",
    "體": "体",
    "躰": "体",
    "鬆": "松",
    "鬍": "胡",
    "鬥": "斗",
    "鬱": "郁",
    "魚": "鱼",
    "魯": "鲁",
    "鮮": "鲜",
    "鯉": "鲤",
    "鯨": "鲸",
    "鱗": "鳞",
    "鳥": "鸟",
    "鳴": "鸣",
    "鴉": "鸦",
    "鴨": "鸭",
    "鴻": "鸿",
    "鴿": "鸽",
    "鵝": "鹅",
    "鵲": "鹊",
    "鵬": "鹏",
    "鶴": "鹤",
    "鷹": "鹰",
    "麥": "麦",
    "麵": "面",
    "黃": "黄",
    "點": "点",
    "齊": "齐",
    "齋": "斋",
    "齒": "齿",
    "齡": "龄",
    "龍": "龙",
    "竜": "龙",
    "龜": "龟",
    "東": "东",
    "俠": "侠",
    "癒": "愈",
    "禦": "御",
    "姊": "姐",
    "慾": "欲",
    "敵": "敌",
    "視": "视",
    "遊": "游",
    "報": "报",
    "係": "系",
}
_TRAD_TO_SIMP_TRANS = str.maketrans(_TRAD_TO_SIMP_MAP)

# (tag_id, raw_name, reference_count, canonical_for_similarity, normalized_name)
_TagEntry = tuple[int, str, int, str, str]


def _canonicalize_for_similarity(text: str) -> str:
    """Apply NFKC, lowercase, and Traditional->Simplified mapping for similarity matching."""
    return normalize_tag(text).translate(_TRAD_TO_SIMP_TRANS)


def _char_bigrams(text: str) -> frozenset[str]:
    compact = "".join(ch for ch in text if not ch.isspace())
    if len(compact) < 2:
        return frozenset()
    return frozenset(compact[i : i + 2] for i in range(len(compact) - 1))


def _jaccard_permille(
    a_bgs: frozenset[str],
    b_bgs: frozenset[str],
    a_len: int,
    b_len: int,
) -> int:
    if not a_bgs or not b_bgs:
        return (min(a_len, b_len) * 1000) // max(a_len, b_len, 1)
    inter = len(a_bgs & b_bgs)
    union = len(a_bgs) + len(b_bgs) - inter
    return (inter * 1000) // union if union > 0 else 0


def _to_dto(entry: _TagEntry) -> dict[str, int | str]:
    return {"id": entry[0], "name": entry[1], "reference_count": entry[2]}


def _empty_result() -> dict:
    return {"items": [], "next_cursor": None, "next_after_tag": None}


def suggest_tag_aliases_from_counts(
    tag_counts: Sequence[tuple[int, str, int]],
    aliased_tags: Iterable[str],
    *,
    limit: int = 5,
    offset: int = 0,
    target_tag: str | None = None,
    after_tag: str | None = None,
    exclude_targets: Iterable[str] = (),
) -> dict:
    """Compute grouped alias suggestions on-demand from live ``(id, name, rc)`` tag counts."""
    aliased = {norm for t in aliased_tags if (norm := normalize_tag(t))}
    excluded = {norm for t in exclude_targets if (norm := normalize_tag(t))}

    # Keep live non-aliased tags sorted deterministically by
    # (reference_count DESC, normalized_name ASC, id DESC).
    all_by_id: dict[int, _TagEntry] = {}
    all_by_exact_name: dict[str, _TagEntry] = {}
    all_by_norm_name: dict[str, _TagEntry] = {}
    live_entries: list[_TagEntry] = []
    by_exact_name: dict[str, _TagEntry] = {}
    by_norm_name: dict[str, _TagEntry] = {}

    for tid, name, rc in tag_counts:
        if rc <= 0 or not name:
            continue
        norm_name = normalize_tag(name)
        if not norm_name:
            continue
        canon = norm_name.translate(_TRAD_TO_SIMP_TRANS)
        entry: _TagEntry = (int(tid), name, int(rc), canon, norm_name)
        all_by_id[entry[0]] = entry
        all_by_exact_name[name] = entry
        prev_all = all_by_norm_name.get(norm_name)
        if prev_all is None or (-entry[2], -entry[0]) < (-prev_all[2], -prev_all[0]):
            all_by_norm_name[norm_name] = entry
        if norm_name not in aliased:
            live_entries.append(entry)
            by_exact_name[name] = entry

    live_entries.sort(key=lambda e: (-e[2], e[4], -e[0]))
    for entry in live_entries:
        by_norm_name.setdefault(entry[4], entry)

    def _suggest_single_linear(target: _TagEntry) -> list[dict]:
        tgt_id, _, _, tgt_low, _ = target
        tgt_bgs = _char_bigrams(tgt_low)
        tgt_len = len(tgt_low)
        tgt_first = tgt_low[0] if tgt_low else ""

        matched: dict[int, tuple[int, int, _TagEntry]] = {}
        prefix_taken = 0

        for cand in live_entries:
            cand_id, _, _, cand_low, _ = cand
            if cand_id == tgt_id:
                continue
            tier = 0
            sim: int | None = None
            if tgt_low in cand_low:
                tier = 3
            else:
                if len(cand_low) >= 2 and cand_low in tgt_low:
                    tier = 2
                elif len(tgt_bgs) >= 2:
                    cand_bgs = _char_bigrams(cand_low)
                    sim = _jaccard_permille(tgt_bgs, cand_bgs, tgt_len, len(cand_low))
                    if sim >= 500:
                        tier = 2
                if (
                    tier == 0
                    and tgt_first
                    and cand_low
                    and cand_low[0] == tgt_first
                    and prefix_taken < _PREFIX_CANDIDATE_CAP
                ):
                    tier = 1
                    prefix_taken += 1
            if tier > 0:
                if sim is None:
                    sim = _jaccard_permille(tgt_bgs, _char_bigrams(cand_low), tgt_len, len(cand_low))
                matched[cand_id] = (tier, sim, cand)

        if not matched:
            return []
        ranked = sorted(
            matched.values(),
            key=lambda item: (-item[0], -item[1], -item[2][2], -item[2][0]),
        )[:_MAX_CANDIDATES]
        return [_to_dto(item[2]) for item in ranked]

    if target_tag:
        norm_target = normalize_tag(target_tag)
        if not norm_target or norm_target in aliased:
            return _empty_result()
        target = by_exact_name.get(target_tag) or by_norm_name.get(norm_target)
        if target is None:
            return _empty_result()
        candidates = _suggest_single_linear(target)
        if not candidates:
            return _empty_result()
        return {
            "items": [{"target": _to_dto(target), "candidates": candidates}],
            "next_cursor": None,
            "next_after_tag": None,
        }

    if limit <= 0 or not live_entries:
        return _empty_result()

    # Build temporary inverted indexes once for multi-target pagination.
    first_char_idx: dict[str, list[int]] = {}
    bigram_idx: dict[str, list[int]] = {}
    entry_bigrams: list[frozenset[str]] = []
    for pos, (_, _, _, low, _) in enumerate(live_entries):
        if low:
            first_char_idx.setdefault(low[0], []).append(pos)
        bgs = _char_bigrams(low)
        entry_bigrams.append(bgs)
        for bg in bgs:
            bigram_idx.setdefault(bg, []).append(pos)

    def _suggest_indexed(tgt_pos: int) -> list[dict]:
        tgt = live_entries[tgt_pos]
        tgt_low = tgt[3]
        tgt_bgs = entry_bigrams[tgt_pos]
        tgt_len = len(tgt_low)
        matched_tier: dict[int, int] = {}
        sim_cache: dict[int, int] = {}

        # 1. Superstring containment (`tgt in cand`).
        if tgt_bgs:
            postings = [bigram_idx.get(bg) for bg in tgt_bgs]
            if all(postings):
                sorted_lists = sorted((p for p in postings if p is not None), key=len)
                cand_positions = set(sorted_lists[0])
                for plist in sorted_lists[1:6]:
                    if len(cand_positions) <= 64:
                        break
                    cand_positions.intersection_update(plist)
                for pos in cand_positions:
                    if pos != tgt_pos and tgt_low in live_entries[pos][3]:
                        matched_tier[pos] = 3
        else:
            for pos, cand in enumerate(live_entries):
                if pos != tgt_pos and tgt_low in cand[3]:
                    matched_tier[pos] = 3

        # 2. Bigram Jaccard >= 0.5 & reverse containment (`cand in tgt`).
        if len(tgt_bgs) >= 2:
            ranked_lists = sorted(
                (bigram_idx[bg] for bg in tgt_bgs if bg in bigram_idx),
                key=len,
            )
            probe_count = min((len(tgt_bgs) // 2) + 1, len(ranked_lists))
            probed: set[int] = set()
            for plist in ranked_lists[:probe_count]:
                for pos in plist:
                    if pos != tgt_pos and pos not in matched_tier:
                        probed.add(pos)
            for pos in probed:
                cand_low = live_entries[pos][3]
                sim = _jaccard_permille(tgt_bgs, entry_bigrams[pos], tgt_len, len(cand_low))
                if sim >= 500 or (len(cand_low) >= 2 and cand_low in tgt_low):
                    sim_cache[pos] = sim
                    matched_tier[pos] = max(matched_tier.get(pos, 0), 2)
            for plist in ranked_lists[probe_count:]:
                for pos in plist:
                    if pos == tgt_pos or pos in matched_tier or pos in probed:
                        continue
                    cand_low = live_entries[pos][3]
                    if 2 <= len(cand_low) < tgt_len and cand_low in tgt_low:
                        matched_tier[pos] = 2

        # 3. Same first-char prefix candidates (live_entries is already rc DESC, name ASC, id DESC).
        if tgt_low:
            bucket = first_char_idx.get(tgt_low[0])
            if bucket:
                taken = 0
                for pos in bucket:
                    if pos == tgt_pos:
                        continue
                    matched_tier.setdefault(pos, 1)
                    taken += 1
                    if taken >= _PREFIX_CANDIDATE_CAP:
                        break

        if not matched_tier:
            return []

        scored: list[tuple[int, int, int, int, int]] = []
        for pos, tier in matched_tier.items():
            cand = live_entries[pos]
            sim_val = sim_cache.get(pos)
            if sim_val is None:
                sim_val = _jaccard_permille(tgt_bgs, entry_bigrams[pos], tgt_len, len(cand[3]))
            scored.append((tier, sim_val, cand[2], cand[0], pos))
        scored.sort(key=lambda x: (-x[0], -x[1], -x[2], -x[3]))
        return [_to_dto(live_entries[item[4]]) for item in scored[:_MAX_CANDIDATES]]

    sort_keys = [(-e[2], e[4], -e[0]) for e in live_entries]
    norm_after = normalize_tag(after_tag) if after_tag else ""
    if norm_after:
        cur_entry = all_by_exact_name.get(after_tag or "") or all_by_norm_name.get(norm_after)
        if cur_entry is None or cur_entry[2] <= 0:
            return _empty_result()
        start_idx = bisect_right(sort_keys, (-cur_entry[2], cur_entry[4], -cur_entry[0]))
    elif offset > 0:
        cur_entry = all_by_id.get(int(offset))
        if cur_entry is None or cur_entry[2] <= 0:
            return _empty_result()
        start_idx = bisect_right(sort_keys, (-cur_entry[2], cur_entry[4], -cur_entry[0]))
    else:
        start_idx = 0

    def _has_more_after(p: int) -> bool:
        return any(live_entries[idx][4] not in excluded for idx in range(p + 1, len(live_entries)))

    scan_limit = max(_SCAN_FLOOR, min(limit * 4, _SCAN_CAP))
    items: list[dict] = []
    scanned = 0
    last_scanned_id: int | None = None
    last_scanned_name: str | None = None
    last_pos: int | None = None

    for pos in range(start_idx, len(live_entries)):
        entry = live_entries[pos]
        if entry[4] in excluded:
            continue
        scanned += 1
        last_scanned_id = entry[0]
        last_scanned_name = entry[1]
        last_pos = pos
        candidates = _suggest_indexed(pos)
        if candidates:
            items.append({"target": _to_dto(entry), "candidates": candidates})
            if len(items) >= limit:
                has_more = _has_more_after(pos)
                return {
                    "items": items,
                    "next_cursor": last_scanned_id if has_more else None,
                    "next_after_tag": last_scanned_name if has_more else None,
                }
        if scanned >= scan_limit:
            break

    has_more = last_pos is not None and scanned >= scan_limit and _has_more_after(last_pos)
    return {
        "items": items,
        "next_cursor": last_scanned_id if has_more else None,
        "next_after_tag": last_scanned_name if has_more else None,
    }
