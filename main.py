from __future__ import annotations

import ast
import asyncio
import inspect
import json
import math
import operator
import os
import random
import re
import shutil
import time

from astrbot.api import logger
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star, register

if __package__:
    from .hourly_work import HourlyWork, active_job, is_work_text, job_key
else:  # 按文件路径加载时，仍使用插件自己目录内的模块，不依赖工作目录。
    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location('fishlife_hourly_work', os.path.join(os.path.dirname(__file__), 'hourly_work.py'))
    _work = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_work)
    HourlyWork, active_job = _work.HourlyWork, _work.active_job
    is_work_text, job_key = _work.is_work_text, _work.job_key

try:  # AstrBot 4.30+ 的插件页面 Web API
    from astrbot.api.web import error_response, json_response, request
except Exception:  # pragma: no cover - 老版本没有页面 API
    error_response = None
    json_response = None
    request = None

try:  # 公开的文本内容部件，用来挂临时提醒
    from astrbot.api.agents import TextPart
except Exception:  # pragma: no cover - 没有就不再挂动态提醒
    TextPart = None

try:
    llm_tool = filter.llm_tool
except AttributeError:
    def llm_tool(**kwargs):
        return lambda fn: fn

try:
    on_llm_request = filter.on_llm_request
except AttributeError:
    def on_llm_request(*args, **kwargs):
        return lambda fn: fn

try:
    on_llm_response = filter.on_llm_response
except AttributeError:
    def on_llm_response(*args, **kwargs):
        return lambda fn: fn

# ── 可调参数 ──
DAILY_ALLOWANCE = 20      # 每天自动到账
DELIVERY_MINUTES = 3      # 外卖要等几分钟
RAW_RATE = 0.7            # 生鲜外卖按做好的七折
AUTO_PICKUP_MINUTES = 1   # 送到后多久自己去拿
AUTO_EAT_MINUTES = 1      # 拿到后多久自己开吃
HUNGER_PER_HOUR = 5       # 每小时掉多少饱腹
INITIAL_SATIETY = 70      # 初始饱腹度
INITIAL_WEIGHT = 45.0     # 初始体重（kg）
WEIGHT_FLOOR = 25.0
WEIGHT_CEILING = 120.0
WEIGHT_GAIN_PER_DAY = 0.03   # 整天没运动就慢慢长胖（kg/天）
PLAN_GRACE_MIN = 20          # 日程过了结束时间后的补做宽限（分钟）
DOING_FINISH_GRACE_SEC = 120 # 最短用时的宽容：最多提前 2 分钟算做完
EXERCISE_RATE = {
    "跑步": 9, "慢跑": 9, "跳绳": 10, "游泳": 8, "羽毛球": 6, "骑车": 7, "骑行": 7,
    "跳舞": 5, "瑜伽": 3, "散步": 4, "走路": 4, "健身": 6, "健身操": 6, "平板支撑": 5, "篮球": 7,
    "乒乓球": 5, "排球": 5, "足球": 8, "网球": 7, "爬山": 7, "徒步": 6, "滑板": 6,
    "轮滑": 6, "踢毽子": 5, "呼啦圈": 5, "拉伸": 2, "俯卧撑": 6, "仰卧起坐": 5,
    "街舞": 6, "拉丁舞": 6, "普拉提": 4, "跆拳道": 8, "飞盘": 5, "爬楼梯": 8, "快走": 5,
}
EXERCISE_KINDS = (
    "跑步", "跳绳", "游泳", "羽毛球", "骑车", "跳舞", "瑜伽", "散步", "健身操", "平板支撑",
    "篮球", "乒乓球", "排球", "足球", "网球", "爬山", "徒步", "滑板", "轮滑", "踢毽子",
    "呼啦圈", "拉伸", "俯卧撑", "仰卧起坐", "街舞", "拉丁舞", "普拉提", "跆拳道", "飞盘", "爬楼梯",
)
EXERCISE_ALIASES = ("慢跑", "骑行", "走路", "健身", "快走")
# 两字片段复读检测的常见词，避免「主人」「今天」这种天天说的词误报
REPEAT_STOP2 = {
    "主人", "小鱼", "今天", "明天", "昨天", "什么", "怎么", "这个", "那个", "一下", "不是",
    "可以", "没有", "就是", "还是", "真的", "现在", "时候", "已经", "因为", "所以", "但是",
    "然后", "我们", "你们", "他们", "起来", "出来", "回来", "一起", "这样", "那样", "不会",
    "不用", "有点", "还有", "感觉", "自己", "东西", "事情", "知道", "刚才", "老师", "学校",
    "上课", "下课", "放学", "吃饭", "喝水", "睡觉", "起床", "晚安", "早安", "早上", "晚上",
    "中午", "下午", "上午", "好的", "嗯嗯", "哈哈", "嘿嘿", "其实", "只是", "反正", "应该",
    "可能", "觉得", "看到", "听到", "说话", "告诉", "开心", "舒服", "运动", "体重", "外卖",
}


def exercise_rate(name):
    for k, v in EXERCISE_RATE.items():
        if k in (name or ""):
            return v
    return 5

# 主人是谁：在 AstrBot 的插件配置里填「主人 QQ」（owner_qq），多个用逗号隔开。
# 留空就没人能给钱；不要把某个人的 QQ 写死进插件里。
DEFAULT_OWNER_IDS = set()

QUIZ_REWARD = 15          # 每做对一道题奖励
QUIZ_DAILY_MAX = 10       # 一天最多算几道，防止刷币

STATE_DIR = os.path.join("data", "plugin_data", "astrbot_plugin_fishlife")
STATE_FILE = os.path.join(STATE_DIR, "state.json")
JOURNAL_DIR_NAME = "小鱼的手札日记"
DEFAULT_JOURNAL_DIR = os.path.join("/sdcard/Download", JOURNAL_DIR_NAME)
LEGACY_DEFAULT_JOURNAL_DIR = os.path.join("/sdcard/Download/DSH-Go", JOURNAL_DIR_NAME)
# 1.4.49 及以前把存档放在 data/astrbot_plugin_fishlife/，这里只用于一次性搬家。
LEGACY_STATE_FILE = os.path.join("data", "astrbot_plugin_fishlife", "state.json")

PLUGIN_NAME = "astrbot_plugin_fishlife"
PALETTES = {"teal", "amber", "violet", "ocean", "rose", "forest"}

# 具体菜品：(名字, 别名, 价格, 抵饱)
ITEMS = [
    ("白米饭", ["米饭"], 2, 25),
    ("蛋炒饭", ["炒饭"], 18, 38),
    ("盖浇饭", ["盖饭"], 22, 42),
    ("牛肉面", ["拉面"], 26, 40),
    ("阳春面", [], 10, 28),
    ("饺子", ["水饺"], 20, 38),
    ("馄饨", [], 14, 30),
    ("包子", [], 3, 20),
    ("肉包", [], 5, 24),
    ("馒头", [], 2, 20),
    ("油条", [], 3, 16),
    ("豆浆", [], 3, 12),
    ("煎饼果子", ["煎饼"], 9, 32),
    ("手抓饼", [], 10, 30),
    ("粥", ["白粥"], 6, 22),
    ("饭团", [], 8, 24),
    ("寿司", [], 30, 26),
    ("螺蛳粉", [], 22, 38),
    ("麻辣烫", [], 32, 40),
    ("酸辣粉", [], 18, 34),
    ("便当", ["盒饭"], 25, 44),
    ("披萨", [], 65, 48),
    ("汉堡", [], 25, 38),
    ("三明治", [], 15, 26),
    ("意大利面", ["意面"], 38, 40),
    ("烤鱼", [], 68, 44),
    ("红烧肉", [], 48, 42),
    ("糖醋排骨", [], 52, 40),
    ("番茄炒蛋", ["西红柿炒蛋", "西红柿鸡蛋"], 20, 26),
    ("青椒肉丝", ["尖椒肉丝", "青椒炒肉"], 18, 28),
    ("鱼香肉丝", [], 20, 28),
    ("回锅肉", [], 26, 30),
    ("土豆丝", ["醋溜土豆丝", "炒土豆丝"], 14, 20),
    ("红烧茄子", [], 18, 22),
    ("可乐鸡翅", [], 28, 30),
    ("蒜苔炒肉", ["蒜薹炒肉"], 22, 28),
    ("干煸豆角", ["干煸四季豆"], 18, 20),
    ("宫保鸡丁", [], 32, 30),
    ("麻婆豆腐", [], 22, 26),
    ("清炒时蔬", ["炒青菜", "青菜"], 16, 16),
    ("白灼虾", ["虾"], 68, 28),
    ("火锅", [], 90, 55),
    ("烧烤", ["烤串"], 50, 40),
    ("牛排", [], 150, 45),
    ("日料", [], 120, 45),
    ("麻辣香锅", [], 55, 48),
    ("炸鸡", [], 32, 45),
    ("沙拉", [], 25, 18),
    ("海带汤", [], 10, 14),
    ("番茄蛋汤", [], 8, 12),
    ("紫菜汤", [], 6, 8),
    ("海鲜粥", [], 32, 30),
    ("鸡汤", [], 28, 22),
    ("薯片", [], 8, 10),
    ("辣条", [], 3, 6),
    ("薯条", [], 12, 14),
    ("鸡爪", [], 15, 8),
    ("鸭脖", [], 22, 10),
    ("爆米花", [], 12, 8),
    ("坚果", [], 24, 12),
    ("饼干", [], 6, 10),
    ("果冻", [], 4, 5),
    ("巧克力", [], 18, 8),
    ("泡面", ["方便面"], 5, 30),
    ("面包", [], 10, 24),
    ("蛋糕", [], 22, 18),
    ("冰淇淋", [], 12, 10),
    ("蛋挞", [], 6, 12),
    ("泡芙", [], 8, 10),
    ("提拉米苏", [], 36, 16),
    ("甜甜圈", [], 10, 14),
    ("奶茶", [], 15, 10),
    ("可乐", [], 3, 5),
    ("美式咖啡", ["咖啡"], 18, 2),
    ("拿铁", [], 25, 8),
    ("热牛奶", ["牛奶"], 6, 10),
    ("酸奶", [], 8, 10),
    ("果汁", [], 12, 8),
    ("柠檬水", [], 6, 4),
    ("矿泉水", ["水"], 2, 0),
    ("苹果", [], 5, 8),
    ("香蕉", [], 4, 10),
    ("西瓜", [], 12, 12),
    ("草莓", [], 20, 7),
    ("葡萄", [], 15, 8),
    ("圣女果", [], 6, 5),
    # 小零食
    ("瓜子", [], 6, 5),
    ("花生", [], 5, 8),
    ("话梅", [], 4, 4),
    ("山楂片", [], 5, 5),
    ("海苔", [], 8, 3),
    ("牛肉干", [], 25, 10),
    ("猪肉脯", [], 20, 9),
    ("鱿鱼丝", [], 18, 7),
    ("鱼豆腐", [], 6, 8),
    ("豆干", [], 5, 8),
    ("卤蛋", [], 3, 10),
    ("鸡翅", [], 12, 14),
    ("鸡米花", [], 15, 16),
    ("洋葱圈", [], 10, 10),
    ("蛋卷", [], 8, 8),
    ("麻花", [], 5, 10),
    ("沙琪玛", [], 6, 10),
    ("桃酥", [], 5, 9),
    ("铜锣烧", [], 10, 14),
    ("马卡龙", [], 20, 6),
    ("布丁", [], 8, 7),
    ("双皮奶", [], 14, 10),
    ("杨枝甘露", [], 22, 12),
    ("冰粉", [], 8, 6),
    ("凉糕", [], 7, 6),
    ("糖葫芦", ["冰糖葫芦"], 5, 6),
    ("棉花糖", [], 5, 3),
    ("棒棒糖", [], 2, 2),
    ("奶糖", [], 6, 4),
    ("雪糕", [], 10, 8),
    ("甜筒", [], 10, 7),
    ("刨冰", [], 15, 9),
    # 焗饭、盖饭和锅物：价格按外卖现实价
    ("芝士焗饭", ["焗饭", "芝士饭"], 32, 45),
    ("咖喱饭", ["咖喱"], 28, 42),
    ("卤肉饭", ["卤肉"], 22, 40),
    ("鸡腿饭", ["大鸡腿饭", "鸡腿"], 26, 44),
    # 鸡腿、鸡排这些单点的
    ("炸鸡腿", [], 12, 32),
    ("烤鸡腿", [], 15, 36),
    ("卤鸡腿", [], 10, 30),
    ("手枪腿", [], 22, 45),
    ("鸡腿堡", ["腿堡"], 20, 38),
    ("鸡排", [], 18, 32),
    ("鸡柳", [], 12, 22),
    ("盐酥鸡", [], 16, 26),
    ("鸡锁骨", [], 18, 28),
    ("鸡翅包饭", [], 18, 30),
    ("鸡块", [], 10, 20),
    ("炸鸡架", ["鸡架"], 15, 24),
    ("黄焖鸡米饭", ["黄焖鸡"], 28, 45),
    ("蛋包饭", [], 26, 40),
    ("石锅拌饭", ["拌饭"], 28, 42),
    ("酸菜鱼", [], 58, 45),
    ("水煮鱼", [], 58, 42),
    ("烤鸭", [], 68, 45),
    ("小龙虾", [], 88, 40),
    ("部队锅", [], 68, 50),
    ("寿喜锅", [], 88, 50),
    ("关东煮", [], 15, 18),
    # 街头小吃：烤红薯、玉米、栗子这些
    ("烤红薯", ["红薯"], 8, 18),
    ("蒸红薯", [], 6, 16),
    ("紫薯", [], 6, 16),
    ("烤玉米", [], 7, 18),
    ("煮玉米", [], 5, 16),
    ("糖炒栗子", ["栗子"], 15, 10),
    ("烤肠", [], 5, 10),
    ("茶叶蛋", [], 3, 6),
    ("烤冷面", [], 12, 28),
    ("烤面筋", [], 5, 8),
    ("炸串", [], 15, 20),
    ("烤梨", [], 8, 12),
    ("红薯干", [], 8, 8),
    # 咖啡、甜品和饮料
    ("贝果", [], 18, 22),
    ("可颂", ["牛角包"], 15, 18),
    ("慕斯蛋糕", ["慕斯"], 25, 14),
    ("奶昔", [], 18, 12),
    ("生椰拿铁", ["生椰"], 22, 8),
    ("气泡水", [], 6, 3),
    ("椰汁", [], 8, 5),
    ("养乐多", [], 6, 3),
    # 猫粮：给米吃的，价按现实来（她不至于拿这个当饭）
    ("猫粮", ["全价猫粮"], 45, 2),
    ("猫罐头", ["主食罐", "罐头"], 12, 3),
    ("猫条", [], 4, 1),
    ("冻干鸡胸", ["冻干"], 25, 2),
    ("三文鱼冻干", [], 32, 2),
    ("小鱼干", [], 12, 3),
    ("猫饼干", [], 12, 2),
    ("猫草", [], 8, 0),
    ("化毛膏", [], 35, 0),
    ("宠物羊奶", ["羊奶"], 18, 5),
]


# 这些是给米（猫）买的，不是小鱼吃的
CAT_FOOD_NAMES = {
    "猫粮", "猫罐头", "猫条", "冻干鸡胸", "三文鱼冻干", "小鱼干",
    "猫饼干", "猫草", "化毛膏", "宠物羊奶",
}
CAT_FOOD_ALIASES = {"全价猫粮", "主食罐", "罐头", "冻干", "羊奶"}


def is_cat_food(name: str) -> bool:
    n = name or ""
    return any(w in n for w in CAT_FOOD_NAMES) or any(w in n for w in CAT_FOOD_ALIASES)


# 兜底：没认出来的按关键词归组
MENU = [
    (["豆浆", "油条", "包子", "粥", "早餐", "面包"], 5, 25),
    (["泡面", "方便面", "饭团", "馒头", "煎饼"], 8, 30),
    (["薯片", "辣条", "零食", "饼干"], 6, 12),
    (["奶茶", "可乐", "饮料", "果汁"], 9, 10),
    (["盖饭", "盖浇饭", "牛肉面", "拉面", "炒饭", "便当", "正餐"], 12, 40),
    (["蛋糕", "甜品", "冰淇淋"], 15, 15),
    (["炸鸡", "汉堡", "披萨", "烤肉", "烤串"], 22, 50),
    (["火锅", "大餐", "自助", "日料", "牛排"], 45, 70),
]


# ── 吃东西要花多久 ──
EAT_DEFAULT_MINUTES = 10   # 没归类的按 10 分钟
EAT_SPEED_FACTORS = {"slow": 1.6, "medium": 1.3, "normal": 1.0, "fast": 0.55}
EAT_SPEED_NAMES = {"auto": "自动", "slow": "慢", "medium": "中", "normal": "正常", "fast": "快"}
EAT_SPEEDS = set(EAT_SPEED_FACTORS) | {"auto"}
EAT_RULES = [
    # 大菜、锅物：慢慢吃
    (("火锅", "烧烤", "烤串", "牛排", "烤鱼", "烤鸭", "小龙虾", "酸菜鱼",
      "水煮鱼", "部队锅", "寿喜锅", "日料", "自助", "麻辣香锅"), 25),
    # 正餐：一顿饭的工夫
    (("饭", "面", "粉", "饺", "馄饨", "便当", "披萨", "汉堡", "炸鸡",
      "寿司", "三明治", "麻辣烫", "焗", "咖喱", "拌饭", "可乐鸡翅",
      "鸡腿", "鸡排", "手枪腿", "鸡腿堡"), 15),
    # 汤粥、关东煮、水果：垫两口
    (("汤", "粥", "豆浆", "关东煮", "苹果", "香蕉", "西瓜", "草莓", "葡萄", "圣女果"), 5),
    # 饮料：几口就没了
    (("奶茶", "可乐", "咖啡", "拿铁", "牛奶", "酸奶", "果汁", "柠檬水",
      "矿泉水", "奶昔", "椰汁", "养乐多", "气泡水", "水"), 2),
    # 零食、甜品：随手吃
    (("薯片", "辣条", "薯条", "鸡爪", "鸭脖", "爆米花", "坚果", "饼干", "果冻",
      "巧克力", "蛋挞", "泡芙", "提拉米苏", "甜甜圈", "瓜子", "花生", "话梅",
      "山楂片", "海苔", "牛肉干", "猪肉脯", "鱿鱼丝", "鱼豆腐", "豆干", "卤蛋",
      "鸡翅", "鸡米花", "洋葱圈", "蛋卷", "麻花", "沙琪玛", "桃酥", "铜锣烧",
      "马卡龙", "布丁", "双皮奶", "杨枝甘露", "冰粉", "凉糕", "糖葫芦",
      "棉花糖", "棒棒糖", "奶糖", "雪糕", "甜筒", "刨冰", "贝果", "可颂",
      "慕斯", "蛋糕", "冰淇淋"), 3),
]


# ── 玩具：她自己玩的 ──
# 价格、开心加多少、玩几分钟、能玩几次；用光次数要再买。
# 偏女孩子喜欢的手工、玩偶、桌游和一点运动的。
PLUGIN_VERSION = "1.9.51"
JOY_PER_HOUR = 6        # 每小时掉多少开心
INITIAL_JOY = 55        # 初始开心值
TOY_ITEMS = [
    # 手工、DIY
    {"name": "手账本", "aliases": ["手帐", "日记本", "本子"], "price": 28, "joy": 15, "uses": 120},
    {"name": "手账胶带", "aliases": ["胶带", "和纸胶带"], "price": 15, "joy": 11, "uses": 60},
    {"name": "折星星", "aliases": ["星星纸", "折幸运星"], "price": 12, "joy": 10, "uses": 80},
    {"name": "折纸", "aliases": ["千纸鹤", "彩纸"], "price": 10, "joy": 10, "uses": 80},
    {"name": "超轻黏土", "aliases": ["黏土", "彩泥", "橡皮泥"], "price": 22, "joy": 14, "uses": 60},
    {"name": "拼豆", "aliases": ["拼豆豆", "融豆"], "price": 26, "joy": 15, "uses": 40},
    {"name": "涂色本", "aliases": ["秘密花园", "涂色"], "price": 18, "joy": 12, "uses": 60},
    {"name": "编织手绳", "aliases": ["手绳", "编绳", "手链"], "price": 16, "joy": 12, "uses": 50},
    {"name": "奶油胶手机壳", "aliases": ["手机壳", "奶油胶"], "price": 30, "joy": 15, "uses": 30},
    {"name": "贴纸本", "aliases": ["贴纸", "贴画"], "price": 10, "joy": 9, "uses": 80},
    # 玩偶、摆弄的
    {"name": "换装娃娃", "aliases": ["娃娃", "玩偶娃娃", "芭比"], "price": 45, "joy": 16, "uses": 999},
    {"name": "毛绒小熊", "aliases": ["小熊", "毛绒玩偶", "熊"], "price": 35, "joy": 12, "uses": 999},
    {"name": "八音盒", "aliases": ["音乐盒", "八音"], "price": 28, "joy": 12, "uses": 100},
    {"name": "盲盒", "aliases": ["扭蛋", "拆盲盒"], "price": 20, "joy": 14, "uses": 40},
    {"name": "万花筒", "aliases": ["看万花筒"], "price": 14, "joy": 11, "uses": 100},
    # 桌游、动脑的
    {"name": "拼图", "aliases": ["拼图板"], "price": 40, "joy": 16, "uses": 30},
    {"name": "跳棋", "aliases": ["跳跳棋"], "price": 25, "joy": 14, "uses": 40},
    {"name": "五子棋", "aliases": ["五连"], "price": 22, "joy": 13, "uses": 40},
    {"name": "飞行棋", "aliases": ["飞行"], "price": 20, "joy": 13, "uses": 40},
    {"name": "魔方", "aliases": ["三阶魔方"], "price": 18, "joy": 12, "uses": 200},
    # 出去动一动
    {"name": "跳绳", "aliases": ["跳跳绳"], "price": 15, "joy": 10, "uses": 150},
    {"name": "羽毛球拍", "aliases": ["羽毛球", "球拍"], "price": 50, "joy": 18, "uses": 120},
    {"name": "飞盘", "aliases": ["扔飞盘"], "price": 24, "joy": 13, "uses": 120},
    {"name": "轮滑鞋", "aliases": ["旱冰鞋", "滑轮"], "price": 85, "joy": 20, "uses": 100},
    {"name": "滑板", "aliases": ["滑板车"], "price": 60, "joy": 20, "uses": 50},
    # 小玩意
    {"name": "泡泡棒", "aliases": ["吹泡泡", "泡泡水"], "price": 8, "joy": 9, "uses": 40},
    {"name": "小气球", "aliases": ["气球"], "price": 6, "joy": 8, "uses": 40},
    {"name": "星星折纸灯", "aliases": ["小夜灯", "星星灯"], "price": 32, "joy": 14, "uses": 200},
]
TOY_INDEX = {t["name"]: t for t in TOY_ITEMS}


def lookup_toy(name: str):
    """按名字 / 别名找玩具；找不到返回 None。"""
    q = (name or "").strip()
    if not q:
        return None
    if q in TOY_INDEX:
        return TOY_INDEX[q]
    for t in TOY_ITEMS:
        if q in t.get("aliases", []):
            return t
    for t in TOY_ITEMS:
        if q in t["name"]:
            return t
    for t in TOY_ITEMS:
        for a in t.get("aliases", []):
            if a in q:
                return t
    for it in festival_toys():
        if q and (q == it["name"] or q in it["name"] or it["name"] in q):
            return it
    return None


# ── 种花：主人每天浇一次水，浇够天数就开 ──
FLOWERS = [
    {"name": "小雏菊", "days": 5, "price": 6, "petal": "#f7f3e3", "core": "#f2b134", "leaf": "#7aab6f"},
    {"name": "月季", "days": 6, "price": 9, "petal": "#e57b8f", "core": "#c8506a", "leaf": "#4f8a56"},
    {"name": "向日葵", "days": 6, "price": 8, "petal": "#f2c33c", "core": "#8a5a2b", "leaf": "#5f8f45"},
    {"name": "绣球", "days": 7, "price": 12, "petal": "#9b8fd1", "core": "#6f62b8", "leaf": "#5b8f60"},
    {"name": "郁金香", "days": 5, "price": 10, "petal": "#ef8f5f", "core": "#d2693c", "leaf": "#5f9a52"},
]
FLOWER_STAGES = ["种子", "发芽", "长叶", "结蕾", "开花"]


def lookup_flower(name: str):
    q = (name or "").strip()
    for f in FLOWERS:
        if q and (q == f["name"] or q in f["name"] or f["name"] in q):
            return f
    return None




# ── 天气：按季节和日期生成，同一天不会一直变 ──
SEASONS = {
    "春": ((3, 1), (5, 31)),
    "夏": ((6, 1), (8, 31)),
    "秋": ((9, 1), (11, 30)),
    "冬": ((12, 1), (2, 28)),
}
WEATHER_POOL = {
    "春": [("晴", 5), ("多云", 4), ("阴", 2), ("小雨", 3), ("大风", 1)],
    "夏": [("晴", 5), ("多云", 3), ("雷阵雨", 3), ("大雨", 2), ("闷热", 2)],
    "秋": [("晴", 5), ("多云", 3), ("阴", 2), ("小雨", 2), ("大风", 1)],
    "冬": [("晴", 4), ("多云", 2), ("阴", 2), ("小雪", 3), ("大风", 1), ("雾", 1)],
}
MONTH_TEMP = {1: (-6, 6), 2: (-3, 9), 3: (4, 15), 4: (10, 22), 5: (15, 27),
              6: (20, 31), 7: (24, 35), 8: (23, 34), 9: (18, 28), 10: (12, 22),
              11: (5, 15), 12: (-4, 7)}
WEATHER_ICON = {"晴": "☀️", "多云": "⛅", "阴": "☁️", "小雨": "🌧️", "中雨": "🌧️", "大雨": "🌧️",
                "雷阵雨": "⛈️", "小雪": "🌨️", "大雪": "🌨️", "大风": "🌬️", "雾": "🌫️", "闷热": "🥵"}
LIVE_WEATHER_TTL = 300
LIVE_WEATHER_FAIL_TTL = 120
OPEN_METEO_GEO = "https://geocoding-api.open-meteo.com/v1/search"
OPEN_METEO_FORECAST = "https://api.open-meteo.com/v1/forecast"


def _open_meteo_kind(code):
    """Open-Meteo 的 WMO 天气代码 → 插件里的天气名字。"""
    try:
        c = int(code)
    except (TypeError, ValueError):
        c = -1
    if c == 0:
        return "晴", WEATHER_ICON["晴"]
    if c in (1, 2):
        return "多云", WEATHER_ICON["多云"]
    if c == 3:
        return "阴", WEATHER_ICON["阴"]
    if c in (45, 48):
        return "雾", WEATHER_ICON["雾"]
    if c in (51, 53, 55, 56, 57, 61, 80):
        return "小雨", WEATHER_ICON["小雨"]
    if c in (63, 66, 67, 81):
        return "中雨", WEATHER_ICON["中雨"]
    if c in (65, 82):
        return "大雨", WEATHER_ICON["大雨"]
    if c in (71, 73, 77, 85, 86):
        return "小雪", WEATHER_ICON["小雪"]
    if c == 75:
        return "大雪", WEATHER_ICON["大雪"]
    if c in (95, 96, 99):
        return "雷阵雨", WEATHER_ICON["雷阵雨"]
    return "多云", WEATHER_ICON["多云"]


def season_of(day: str = "") -> str:
    try:
        m = int((day or time.strftime("%Y-%m-%d"))[5:7])
    except (TypeError, ValueError):
        m = time.localtime().tm_mon
    if 3 <= m <= 5:
        return "春"
    if 6 <= m <= 8:
        return "夏"
    if 9 <= m <= 11:
        return "秋"
    return "冬"


def _pick(rng, pool):
    total = sum(w for _, w in pool)
    r = rng.uniform(0, total)
    upto = 0
    for name, w in pool:
        upto += w
        if r <= upto:
            return name
    return pool[-1][0]


def make_weather(day: str):
    """同一天固定一种天气，实时温度在最低～最高之间浮动。"""
    season = season_of(day)
    rng = random.Random(f"{day}-{season}")
    kind = _pick(rng, WEATHER_POOL[season])
    try:
        mon = int(day[5:7])
    except (TypeError, ValueError):
        mon = time.localtime().tm_mon
    lo, hi = MONTH_TEMP.get(mon, (-5, 30))
    base = rng.randint(lo, hi)
    if kind in ("小雨", "大雨", "雷阵雨", "小雪", "雾"):
        base -= rng.randint(1, 4)
    if kind == "闷热":
        base += rng.randint(1, 3)
    low = base - rng.randint(2, 5)
    high = base + rng.randint(2, 5)
    return {"date": day, "season": season, "kind": kind, "low": int(low), "high": int(high),
            "icon": WEATHER_ICON.get(kind, "🌤️"), "source": "generated", "place": ""}


def now_temp(w: dict) -> int:
    """按一天里的时段给个当前温度：早上低、下午高。"""
    if not w:
        return 0
    hour = time.localtime().tm_hour + time.localtime().tm_min / 60
    # 5 点最冷、15 点最热
    phase = math.sin((hour - 9) / 24 * 2 * math.pi)
    lo, hi = int(w.get("low", 0)), int(w.get("high", 0))
    return int(round((lo + hi) / 2 + (hi - lo) / 2 * max(-1.0, min(1.0, phase))))


# ── 节日：知道今天什么节、该干什么、有哪些限定东西 ──
_CNY = {2024: "2024-02-10", 2025: "2025-01-29", 2026: "2026-02-17", 2027: "2027-02-06",
        2028: "2028-01-26", 2029: "2029-02-13", 2030: "2030-02-03", 2031: "2031-01-23",
        2032: "2032-02-11"}
_DUANWU = {2024: "2024-06-10", 2025: "2025-05-31", 2026: "2026-06-19", 2027: "2027-06-09",
           2028: "2028-05-28", 2029: "2029-06-16", 2030: "2030-06-05"}
_ZHONGQIU = {2024: "2024-09-17", 2025: "2025-10-06", 2026: "2026-09-25", 2027: "2027-09-15",
             2028: "2028-10-03", 2029: "2029-09-22", 2030: "2030-09-12"}
_QIXI = {2024: "2024-08-10", 2025: "2025-08-29", 2026: "2026-08-19", 2027: "2027-08-08",
         2028: "2028-08-26", 2029: "2029-08-16", 2030: "2030-08-05"}
_CHONGYANG = {2024: "2024-10-11", 2025: "2025-10-29", 2026: "2026-10-18", 2027: "2027-10-08",
              2028: "2028-10-26", 2029: "2029-10-16", 2030: "2030-10-05"}
_LABA = {2024: "2024-01-18", 2025: "2025-01-07", 2026: "2026-01-26", 2027: "2027-01-15",
         2028: "2028-01-04", 2029: "2029-01-23", 2030: "2030-01-12"}
_QINGMING = {2024: "2024-04-04", 2025: "2025-04-04", 2026: "2026-04-05", 2027: "2027-04-05",
             2028: "2028-04-04", 2029: "2029-04-04", 2030: "2030-04-05"}
_DONGZHI = {2024: "2024-12-21", 2025: "2025-12-21", 2026: "2026-12-22", 2027: "2027-12-22",
            2028: "2028-12-21", 2029: "2029-12-21", 2030: "2030-12-22", 2031: "2031-12-22",
            2032: "2032-12-21"}

FESTIVALS = [
    {"name": "春节", "span": 4, "md": [],
     "acts": ["给主人拜年说吉祥话", "跟主人讨个红包（主人给了会到账）", "吃饺子、年糕", "贴对联、挂灯笼"],
     "foods": [("饺子", 18, 30), ("年糕", 20, 28)],
     "furniture": [("对联", 30, 5), ("灯笼", 40, 6), ("福字", 15, 4)],
     "toys": [("鞭炮", 30, 10, 20), ("烟花棒", 25, 9, 30)]},
    {"name": "元宵节", "span": 1, "md": [],
     "acts": ["吃汤圆", "提花灯"],
     "foods": [("汤圆", 15, 26)],
     "furniture": [("花灯", 35, 6)],
     "toys": []},
    {"name": "端午节", "span": 1, "md": [],
     "acts": ["吃粽子", "挂艾草", "戴香囊"],
     "foods": [("粽子", 12, 24)],
     "furniture": [("艾草", 15, 4)],
     "toys": [("香囊", 20, 8, 40)]},
    {"name": "七夕", "span": 1, "md": [],
     "acts": ["吃巧果", "许个愿"],
     "foods": [("巧果", 15, 22)],
     "furniture": [("玫瑰", 30, 5)],
     "toys": []},
    {"name": "中秋节", "span": 1, "md": [],
     "acts": ["吃月饼", "看月亮", "提兔子灯"],
     "foods": [("月饼", 20, 26)],
     "furniture": [("兔子灯", 25, 5)],
     "toys": []},
    {"name": "重阳节", "span": 1, "md": [],
     "acts": ["吃重阳糕", "出去走走"],
     "foods": [("重阳糕", 15, 22)],
     "furniture": [], "toys": []},
    {"name": "腊八", "span": 1, "md": [],
     "acts": ["喝腊八粥"],
     "foods": [("腊八粥", 10, 22)],
     "furniture": [], "toys": []},
    {"name": "清明节", "span": 1, "md": [],
     "acts": ["吃青团"],
     "foods": [("青团", 12, 22)],
     "furniture": [], "toys": []},
    {"name": "跨年", "span": 1, "md": ["12-31"],
     "acts": ["陪主人一起跨年倒数", "说一声新年好"],
     "foods": [("跨年蛋糕", 22, 25)],
     "furniture": [("彩带", 15, 2)],
     "toys": [("小礼花", 20, 8, 30)]},
    {"name": "元旦", "span": 1, "md": ["01-01"],
     "acts": ["跟主人说新年好"],
     "foods": [], "furniture": [], "toys": [("烟花棒", 25, 9, 30)]},
    {"name": "情人节", "span": 1, "md": ["02-14"],
     "acts": ["吃巧克力"],
     "foods": [("巧克力", 20, 18)], "furniture": [("玫瑰", 30, 5)], "toys": []},
    {"name": "儿童节", "span": 1, "md": ["06-01"],
     "acts": ["吃棒棒糖", "吹气球"],
     "foods": [("棒棒糖", 5, 12)], "furniture": [], "toys": [("气球", 8, 6, 40)]},
    {"name": "劳动节", "span": 1, "md": ["05-01"], "acts": ["歇一天"], "foods": [], "furniture": [], "toys": []},
    {"name": "国庆节", "span": 3, "md": ["10-01"], "acts": ["放假高兴一下"], "foods": [("糖葫芦", 10, 18)], "furniture": [], "toys": []},
    {"name": "万圣夜", "span": 1, "md": ["10-31"], "acts": ["吃糖", "摆南瓜灯"],
     "foods": [("糖果", 8, 15)], "furniture": [("南瓜灯", 40, 7)], "toys": []},
    {"name": "平安夜", "span": 1, "md": ["12-24"], "acts": ["等圣诞"], "foods": [("姜饼", 15, 18)], "furniture": [], "toys": []},
    {"name": "圣诞节", "span": 1, "md": ["12-25"], "acts": ["吃姜饼", "摆圣诞树"],
     "foods": [("姜饼", 15, 18)], "furniture": [("圣诞树", 80, 10), ("圣诞袜", 20, 4)], "toys": []},
    {"name": "冬至", "span": 1, "md": [], "acts": ["吃饺子", "跟主人说一声冬至快乐"],
     "foods": [("饺子", 18, 30)], "furniture": [], "toys": []},
]


def _shift(date_str: str, days: int) -> str:
    d = time.strptime(date_str, "%Y-%m-%d")
    return time.strftime("%Y-%m-%d", time.localtime(time.mktime(d) + days * 86400))


def _festival_calendar():
    """把农历节日换算成具体日期，返回 {日期: 节日}。"""
    cal = {}
    for f in FESTIVALS:
        for md in f.get("md") or []:
            for y in range(2024, 2033):
                d0 = f"{y}-{md}"
                for i in range(max(1, f.get("span", 1))):
                    cal[_shift(d0, i)] = f
    lunar = [
        (FESTIVALS[0], _CNY, -1),      # 除夕也算过年
        (FESTIVALS[0], _CNY, 0),
        (FESTIVALS[1], _CNY, 14),      # 元宵 = 正月十五
        (FESTIVALS[2], _DUANWU, 0),
        (FESTIVALS[3], _QIXI, 0),
        (FESTIVALS[4], _ZHONGQIU, 0),
        (FESTIVALS[5], _CHONGYANG, 0),
        (FESTIVALS[6], _LABA, 0),
        (FESTIVALS[7], _QINGMING, 0),
        (next(f for f in FESTIVALS if f["name"] == "冬至"), _DONGZHI, 0),
    ]
    for fest, table, off in lunar:
        for _, base in table.items():
            d0 = _shift(base, off)
            for i in range(max(1, fest.get("span", 1))):
                cal[_shift(d0, i)] = fest
    return cal


_FESTIVAL_CAL = _festival_calendar()


def festival_today(day: str = ""):
    return _FESTIVAL_CAL.get(day or time.strftime("%Y-%m-%d"))



def festival_foods():
    have = {i[0] for i in ITEMS}
    return [{"name": n, "price": pr, "gain": g}
            for n, pr, g in _festival_goods("food") if n not in have]


def festival_furniture():
    return [{"name": n, "aliases": [], "price": pr, "comfort": c, "room": "装饰", "note": "节日限定"}
            for n, pr, c in _festival_goods("furniture")]


def festival_toys():
    return [{"name": n, "price": pr, "joy": j, "uses": u, "aliases": []}
            for n, pr, j, u in _festival_goods("toys")]

def _festival_goods(kind: str):
    """今天能买的节日限定东西。kind: food / furniture / toys"""
    f = festival_today()
    if not f:
        return []
    key = {"food": "foods", "furniture": "furniture", "toys": "toys"}.get(kind, kind)
    return list(f.get(key) or [])

# ── 家具：买回来摆着涨舒服值；用久了会坏，坏了舒服值就掉 ──
INITIAL_COMFORT = 0
FURNITURE_LIFE_DAYS_BASE = 2    # 家具至少能用几天
FURNITURE_LIFE_DAYS_RATE = 0.08  # 每 1 币多耐用多少天
FURNITURE = [
    {"name": "牙刷", "room": "浴室", "price": 5, "comfort": 1, "note": "刷牙"},
    {"name": "拖鞋", "room": "浴室", "price": 6, "comfort": 1, "note": "走路不凉"},
    {"name": "毛巾", "room": "浴室", "price": 8, "comfort": 1, "note": "擦头发"},
    {"name": "碗筷", "room": "厨房", "price": 10, "comfort": 1, "note": "吃饭"},
    {"name": "海报", "room": "装饰", "price": 12, "comfort": 2, "note": "贴墙上"},
    {"name": "体温计", "room": "浴室", "price": 15, "comfort": 1, "note": "量体温"},
    {"name": "小夜灯", "room": "装饰", "price": 15, "comfort": 2, "note": "睡觉不怕黑"},
    {"name": "枕头", "room": "卧室", "price": 15, "comfort": 2, "note": "软的"},
    {"name": "水壶", "room": "厨房", "price": 15, "comfort": 1, "note": "烧水"},
    {"name": "椅子", "room": "厨房", "price": 18, "comfort": 2, "note": "坐着"},
    {"name": "台灯", "room": "卧室", "price": 20, "comfort": 2, "note": "晚上不黑"},
    {"name": "窗帘", "room": "客厅", "price": 20, "comfort": 2, "note": "挡太阳"},
    {"name": "米窗帘", "room": "客厅", "price": 20, "comfort": 2, "note": "挡太阳"},
    {"name": "绿植", "room": "装饰", "price": 20, "comfort": 3, "note": "浇水"},
    {"name": "蓝窗帘", "room": "客厅", "price": 20, "comfort": 2, "note": "挡太阳"},
    {"name": "星星灯", "room": "装饰", "price": 25, "comfort": 3, "note": "一闪一闪"},
    {"name": "茶几", "room": "客厅", "price": 25, "comfort": 3, "note": "放零食"},
    {"name": "锅", "room": "厨房", "price": 25, "comfort": 2, "note": "煮汤圆"},
    {"name": "镜子", "room": "浴室", "price": 25, "comfort": 2, "note": "照一照"},
    {"name": "窗户", "room": "客厅", "price": 30, "comfort": 2, "note": "能看见外面"},
    {"name": "药箱", "room": "客厅", "price": 30, "comfort": 1, "note": "常备药"},
    {"name": "落地灯", "room": "客厅", "price": 30, "comfort": 3, "note": "暖光"},
    {"name": "圆地毯", "room": "客厅", "price": 35, "comfort": 4, "note": "圆圆的"},
    {"name": "地毯", "room": "客厅", "price": 35, "comfort": 4, "note": "踩上去软软的"},
    {"name": "方地毯", "room": "客厅", "price": 35, "comfort": 4, "note": "方方的"},
    {"name": "加湿器", "room": "卧室", "price": 40, "comfort": 2, "note": "嗓子不干"},
    {"name": "被子", "room": "卧室", "price": 40, "comfort": 5, "note": "盖着暖暖的"},
    {"name": "沙发", "room": "客厅", "price": 45, "comfort": 6, "note": "窝着发呆"},
    {"name": "米色沙发", "room": "客厅", "price": 45, "comfort": 6, "note": "窝着发呆"},
    {"name": "粉色沙发", "room": "客厅", "price": 45, "comfort": 6, "note": "窝着发呆"},
    {"name": "餐桌", "room": "厨房", "price": 50, "comfort": 4, "note": "吃饭地方"},
    {"name": "厚被子", "room": "卧室", "price": 55, "comfort": 4, "note": "冬天盖"},
    {"name": "梳妆台", "room": "卧室", "price": 55, "comfort": 4, "note": "照镜子"},
    {"name": "书架", "room": "客厅", "price": 60, "comfort": 5, "note": "看书"},
    {"name": "暖气片", "room": "客厅", "price": 60, "comfort": 4, "note": "冬天不冷"},
    {"name": "灶台", "room": "厨房", "price": 70, "comfort": 5, "note": "做饭"},
    {"name": "衣柜", "room": "卧室", "price": 70, "comfort": 4, "note": "放衣服"},
    {"name": "鱼缸", "room": "装饰", "price": 75, "comfort": 6, "note": "看鱼"},
    {"name": "布艺床", "room": "卧室", "price": 80, "comfort": 8, "note": "睡觉"},
    {"name": "床", "room": "卧室", "price": 80, "comfort": 8, "note": "睡觉"},
    {"name": "木床", "room": "卧室", "price": 80, "comfort": 8, "note": "睡觉"},
    {"name": "羽绒服", "room": "卧室", "price": 80, "comfort": 3, "note": "出门穿"},
    {"name": "吊椅", "room": "客厅", "price": 90, "comfort": 6, "note": "坐着晃"},
    {"name": "冰箱", "room": "厨房", "price": 110, "comfort": 6, "note": "存吃的"},
    {"name": "电视", "room": "客厅", "price": 120, "comfort": 8, "note": "看动画片"},
    {"name": "空调", "room": "卧室", "price": 120, "comfort": 5, "note": "冷暖都能调"},
    {"name": "浴缸", "room": "浴室", "price": 130, "comfort": 7, "note": "泡澡"},
    {"name": "落地钟", "room": "客厅", "price": 220, "comfort": 6, "note": "整点响"},
    {"name": "按摩椅", "room": "卧室", "price": 380, "comfort": 8, "note": "按一按"},
    {"name": "真皮沙发", "room": "客厅", "price": 450, "comfort": 10, "note": "很软"},
    {"name": "壁炉", "room": "客厅", "price": 520, "comfort": 9, "note": "冬天暖"},
    {"name": "水晶吊灯", "room": "客厅", "price": 600, "comfort": 10, "note": "亮晶晶"},
    {"name": "家庭影院", "room": "客厅", "price": 700, "comfort": 12, "note": "看电影"},
    {"name": "钢琴", "room": "客厅", "price": 800, "comfort": 12, "note": "弹一首"},
    # 追加品种
    {"name": "单人沙发", "room": "客厅", "price": 40, "comfort": 5, "note": "一个人窝着"},
    {"name": "电视柜", "room": "客厅", "price": 65, "comfort": 5, "note": "放电视"},
    {"name": "收纳柜", "room": "客厅", "price": 55, "comfort": 4, "note": "收杂物"},
    {"name": "挂钟", "room": "客厅", "price": 40, "comfort": 3, "note": "整点看得见"},
    {"name": "相框", "room": "客厅", "price": 15, "comfort": 1, "note": "放照片"},
    {"name": "落地扇", "room": "客厅", "price": 45, "comfort": 3, "note": "夏天吹风"},
    {"name": "星空投影灯", "room": "客厅", "price": 60, "comfort": 5, "note": "关灯看星星"},
    {"name": "摇椅", "room": "客厅", "price": 70, "comfort": 5, "note": "坐着慢慢晃"},
    {"name": "榻榻米垫", "room": "客厅", "price": 50, "comfort": 4, "note": "坐地上"},
    {"name": "榻榻米桌", "room": "客厅", "price": 60, "comfort": 4, "note": "矮矮的"},

    {"name": "床头柜", "room": "卧室", "price": 35, "comfort": 3, "note": "放手机"},
    {"name": "小书桌", "room": "卧室", "price": 55, "comfort": 4, "note": "写作业"},
    {"name": "化妆柜", "room": "卧室", "price": 65, "comfort": 4, "note": "放化妆品"},
    {"name": "香薰机", "room": "卧室", "price": 45, "comfort": 4, "note": "有香味"},
    {"name": "抱枕", "room": "卧室", "price": 20, "comfort": 2, "note": "抱着睡"},
    {"name": "电热毯", "room": "卧室", "price": 60, "comfort": 3, "note": "冬天暖和"},
    {"name": "落地衣架", "room": "卧室", "price": 35, "comfort": 2, "note": "挂外套"},
    {"name": "床头灯", "room": "卧室", "price": 25, "comfort": 2, "note": "睡前开"},
    {"name": "地毯小垫", "room": "卧室", "price": 25, "comfort": 2, "note": "下床不冰"},
    {"name": "窗帘夹", "room": "卧室", "price": 8, "comfort": 1, "note": "夹住不透光"},

    {"name": "电饭煲", "room": "厨房", "price": 60, "comfort": 3, "note": "煮饭"},
    {"name": "微波炉", "room": "厨房", "price": 90, "comfort": 4, "note": "热饭"},
    {"name": "烤箱", "room": "厨房", "price": 120, "comfort": 5, "note": "烤饼干"},
    {"name": "菜刀架", "room": "厨房", "price": 20, "comfort": 2, "note": "放刀"},
    {"name": "调料架", "room": "厨房", "price": 25, "comfort": 2, "note": "整整齐齐"},
    {"name": "冰箱贴", "room": "厨房", "price": 10, "comfort": 1, "note": "贴冰箱上"},
    {"name": "咖啡机", "room": "厨房", "price": 100, "comfort": 4, "note": "煮咖啡"},
    {"name": "榨汁机", "room": "厨房", "price": 70, "comfort": 3, "note": "榨果汁"},
    {"name": "洗碗池", "room": "厨房", "price": 80, "comfort": 4, "note": "洗碗"},

    {"name": "浴球", "room": "浴室", "price": 8, "comfort": 1, "note": "起泡"},
    {"name": "浴巾架", "room": "浴室", "price": 30, "comfort": 2, "note": "挂毛巾"},
    {"name": "吹风机", "room": "浴室", "price": 50, "comfort": 3, "note": "吹头发"},
    {"name": "电动牙刷", "room": "浴室", "price": 45, "comfort": 3, "note": "刷得干净"},
    {"name": "泡脚桶", "room": "浴室", "price": 60, "comfort": 3, "note": "泡脚"},
    {"name": "浴帘", "room": "浴室", "price": 35, "comfort": 2, "note": "挡水"},
    {"name": "化妆镜", "room": "浴室", "price": 40, "comfort": 2, "note": "照脸"},
    {"name": "洗面奶架", "room": "浴室", "price": 15, "comfort": 1, "note": "放瓶子"},

    {"name": "风铃", "room": "装饰", "price": 20, "comfort": 2, "note": "叮当响"},
    {"name": "挂画", "room": "装饰", "price": 35, "comfort": 3, "note": "墙上好看"},
    {"name": "小摆件", "room": "装饰", "price": 15, "comfort": 1, "note": "桌上摆着"},
    {"name": "花瓶", "room": "装饰", "price": 25, "comfort": 2, "note": "插花"},
    {"name": "香薰蜡烛", "room": "装饰", "price": 30, "comfort": 3, "note": "点着香"},
    {"name": "仿真花", "room": "装饰", "price": 20, "comfort": 2, "note": "不用浇"},
    {"name": "照片墙", "room": "装饰", "price": 40, "comfort": 3, "note": "贴满照片"},
    {"name": "水晶球", "room": "装饰", "price": 25, "comfort": 2, "note": "摇一摇下雪"},

    # 娱乐
    {"name": "麦克风", "room": "娱乐", "price": 60, "comfort": 4, "note": "唱歌"},
    {"name": "音响", "room": "娱乐", "price": 120, "comfort": 5, "note": "放歌"},
    {"name": "尤克里里", "room": "娱乐", "price": 70, "comfort": 4, "note": "弹小曲"},
    {"name": "游戏机", "room": "娱乐", "price": 300, "comfort": 6, "note": "打游戏"},
    {"name": "跳舞毯", "room": "娱乐", "price": 100, "comfort": 4, "note": "跳舞"},
    {"name": "投影仪", "room": "娱乐", "price": 400, "comfort": 6, "note": "看片"},
    # 第三批
    {"name": "双人沙发", "room": "客厅", "price": 90, "comfort": 6, "note": "一起坐"},
    {"name": "落地收纳箱", "room": "客厅", "price": 30, "comfort": 3, "note": "收东西"},
    {"name": "报刊架", "room": "客厅", "price": 35, "comfort": 2, "note": "放杂志"},
    {"name": "小推车", "room": "客厅", "price": 45, "comfort": 3, "note": "推零食"},
    {"name": "隔断帘", "room": "客厅", "price": 40, "comfort": 3, "note": "挡一挡"},
    {"name": "猫窝", "room": "客厅", "price": 55, "comfort": 4, "note": "米睡的"},
    {"name": "植物架", "room": "客厅", "price": 40, "comfort": 3, "note": "摆绿植"},
    {"name": "相片柜", "room": "客厅", "price": 50, "comfort": 3, "note": "放相册"},

    {"name": "床头软包", "room": "卧室", "price": 75, "comfort": 5, "note": "靠着舒服"},
    {"name": "席梦思垫", "room": "卧室", "price": 120, "comfort": 6, "note": "睡着软"},
    {"name": "乳胶枕", "room": "卧室", "price": 60, "comfort": 4, "note": "护脖子"},
    {"name": "首饰盒", "room": "卧室", "price": 25, "comfort": 2, "note": "放小东西"},
    {"name": "夏日凉席", "room": "卧室", "price": 45, "comfort": 3, "note": "凉快"},
    {"name": "加厚窗帘", "room": "卧室", "price": 45, "comfort": 3, "note": "不透光"},
    {"name": "小风扇", "room": "卧室", "price": 35, "comfort": 2, "note": "吹着睡"},
    {"name": "睡裙挂架", "room": "卧室", "price": 30, "comfort": 2, "note": "挂衣服"},

    {"name": "空气炸锅", "room": "厨房", "price": 110, "comfort": 5, "note": "炸薯条"},
    {"name": "咖啡杯架", "room": "厨房", "price": 20, "comfort": 2, "note": "挂杯子"},
    {"name": "沥水架", "room": "厨房", "price": 30, "comfort": 2, "note": "晾碗"},
    {"name": "保鲜盒", "room": "厨房", "price": 25, "comfort": 2, "note": "装剩菜"},
    {"name": "蒸锅", "room": "厨房", "price": 55, "comfort": 3, "note": "蒸包子"},
    {"name": "电陶炉", "room": "厨房", "price": 90, "comfort": 4, "note": "煮火锅"},
    {"name": "洗碗机", "room": "厨房", "price": 350, "comfort": 7, "note": "不用洗碗"},
    {"name": "果盘", "room": "厨房", "price": 15, "comfort": 1, "note": "放水果"},

    {"name": "浴室置物架", "room": "浴室", "price": 40, "comfort": 3, "note": "放瓶子"},
    {"name": "浴室地垫", "room": "浴室", "price": 25, "comfort": 2, "note": "防滑"},
    {"name": "花洒", "room": "浴室", "price": 120, "comfort": 5, "note": "洗澡舒服"},
    {"name": "马桶刷", "room": "浴室", "price": 10, "comfort": 1, "note": "干净"},
    {"name": "浴室香薰", "room": "浴室", "price": 25, "comfort": 2, "note": "没味道"},
    {"name": "洗牙器", "room": "浴室", "price": 150, "comfort": 4, "note": "冲牙"},
    {"name": "浴袍", "room": "浴室", "price": 60, "comfort": 4, "note": "裹着"},

    {"name": "月球灯", "room": "装饰", "price": 45, "comfort": 4, "note": "月亮"},
    {"name": "挂毯", "room": "装饰", "price": 40, "comfort": 3, "note": "墙上"},
    {"name": "干花束", "room": "装饰", "price": 25, "comfort": 2, "note": "不用浇"},
    {"name": "装饰画框", "room": "装饰", "price": 30, "comfort": 2, "note": "挂在墙上"},
    {"name": "小旗串", "room": "装饰", "price": 20, "comfort": 2, "note": "拉一串"},
    {"name": "相册书", "room": "装饰", "price": 35, "comfort": 3, "note": "看照片"},
    {"name": "桌面小盆栽", "room": "装饰", "price": 15, "comfort": 1, "note": "养着"},
    {"name": "星星贴纸", "room": "装饰", "price": 8, "comfort": 1, "note": "贴墙上"},

    {"name": "电子琴", "room": "娱乐", "price": 150, "comfort": 5, "note": "弹琴"},
    {"name": "吉他", "room": "娱乐", "price": 200, "comfort": 5, "note": "弹唱"},
    {"name": "黑胶唱片机", "room": "娱乐", "price": 260, "comfort": 6, "note": "放唱片"},
    {"name": "VR眼镜", "room": "娱乐", "price": 400, "comfort": 6, "note": "看虚拟"},
    {"name": "卡拉OK机", "room": "娱乐", "price": 180, "comfort": 5, "note": "唱歌"},
    {"name": "桌游箱", "room": "娱乐", "price": 60, "comfort": 4, "note": "一起玩"},
    {"name": "台球桌", "room": "娱乐", "price": 700, "comfort": 8, "note": "打台球"},
    {"name": "飞镖盘", "room": "娱乐", "price": 80, "comfort": 4, "note": "丢飞镖"},
]
FURNITURE_INDEX = {f["name"]: f for f in FURNITURE}
RESALE_RATE = 0.6     # 二手家具按原价六折回收


def resale_price(name: str) -> int:
    item = FURNITURE_INDEX.get(name)
    if not item:
        return 0
    return max(1, int(round(int(item["price"]) * RESALE_RATE)))


def lookup_furniture(name: str):
    q = (name or "").strip()
    if not q:
        return None
    if q in FURNITURE_INDEX:
        return FURNITURE_INDEX[q]
    for f in FURNITURE:
        if q in f.get("aliases", []):
            return f
    for f in FURNITURE:
        if q in f["name"]:
            return f
    for f in FURNITURE:
        for a in f.get("aliases", []):
            if a in q:
                return f
    for f in festival_furniture():
        if q and (q == f["name"] or q in f["name"] or f["name"] in q):
            return f
    return None


# ── 捏脸：主人给她捏的小头像，存几组编号和颜色就行 ──
AVATAR_DEFAULTS = {
    "hair": 0,          # 发型
    "hair_color": "#5b4636",
    "eyes": 0,          # 眼睛
    "cheek": 1,         # 腮红开不开
    "accessory": 0,     # 头饰
    "mood": 0,          # 表情
    "cloth": "#7fb7a3",
    "skin": "#ffe4d3",
}
AVATAR_RANGES = {"hair": 3, "eyes": 3, "cheek": 2, "accessory": 3, "mood": 3}


# ── 火锅 / 麻辣烫：自己挑食材 ──
# 价格按一份算，靠近现实；锅底/打包费单独加在 CUSTOM_BASES 里。
HOTPOT_INGREDIENTS = {
    # 肉类
    "肥牛": (18, 12), "肥羊": (16, 12), "牛肉片": (18, 13), "毛肚": (14, 10),
    "牛百叶": (12, 9), "黄喉": (12, 9), "鸭肠": (10, 8), "鹅肠": (12, 8),
    "脑花": (10, 8), "酥肉": (12, 10), "午餐肉": (8, 8), "香肠": (6, 7),
    "腊肠": (8, 7), "培根": (8, 7), "鸡胸肉": (8, 9),
    # 海鲜、丸子
    "虾滑": (15, 10), "鱼滑": (12, 9), "虾饺": (8, 6), "鱼丸": (6, 6),
    "牛肉丸": (8, 7), "撒尿牛丸": (8, 7), "蟹棒": (5, 5), "鱼豆腐": (5, 5),
    "鹌鹑蛋": (5, 5), "卤蛋": (3, 4), "鸭血": (6, 5), "猪血": (5, 5),
    # 蔬菜、菌菇
    "生菜": (4, 5), "菠菜": (4, 5), "娃娃菜": (5, 6), "白菜": (3, 5),
    "油麦菜": (4, 5), "茼蒿": (6, 5), "香菜": (2, 2), "金针菇": (5, 5),
    "香菇": (6, 5), "平菇": (5, 4), "杏鲍菇": (6, 5), "木耳": (5, 4),
    "海带": (4, 3), "藕片": (5, 5), "土豆": (4, 6), "山药": (6, 5),
    "冬瓜": (4, 4), "南瓜": (4, 4), "番茄": (4, 3), "玉米": (5, 6),
    "青笋": (4, 4), "贡菜": (6, 4), "豆芽": (3, 3), "西兰花": (6, 5),
    # 豆制品、主食
    "豆腐": (4, 5), "豆皮": (5, 5), "腐竹": (6, 5), "千张": (5, 5),
    "油豆腐": (5, 5), "冻豆腐": (5, 5), "宽粉": (4, 8), "红薯粉": (4, 8),
    "粉丝": (3, 6), "方便面": (3, 8), "年糕": (5, 7), "油条": (3, 5),
    "麻花": (4, 5),
    # 小吃、饮料
    "红糖糍粑": (8, 6), "冰粉": (6, 4), "酸梅汤": (5, 2), "豆奶": (4, 3),
}

HOTPOT_ALIASES = {
    "羊肉": "肥羊", "羊肉卷": "肥羊", "肥羊卷": "肥羊",
    "牛肉": "牛肉片", "牛肉卷": "牛肉片",
    "牛肚": "毛肚", "毛肚片": "毛肚", "百叶": "牛百叶",
    "鸭血旺": "鸭血", "鱼蛋": "鱼丸", "鱼旦": "鱼丸",
    "牛丸": "牛肉丸", "虾泥": "虾滑",
    "午餐肉片": "午餐肉", "火腿": "午餐肉", "火腿肠": "香肠",
    "金针姑": "金针菇", "土豆片": "土豆", "藕": "藕片", "莲藕": "藕片",
    "粉条": "宽粉", "红薯粉条": "红薯粉", "泡面": "方便面",
    "公仔面": "方便面", "豆腐皮": "豆皮", "千张皮": "千张",
    "油麦": "油麦菜", "娃娃": "娃娃菜", "西红柿": "番茄",
    "糍粑": "红糖糍粑",
}

CUSTOM_BASES = {
    "火锅": {
        "base_price": 30, "base_gain": 10,
        "default": ["肥牛", "毛肚", "虾滑", "金针菇", "生菜", "宽粉"],
    },
    "麻辣烫": {
        "base_price": 6, "base_gain": 4,
        "default": ["牛肉丸", "鱼豆腐", "宽粉", "生菜", "金针菇", "豆皮"],
    },
}

_ING_SPLIT = re.compile(r"[、,，+＋/／\s]+")
_ING_QTY = re.compile(r"(?:\d+|[一二两三四五六七八九十]+)(?:份|盘|串|个|片|根|把|盒|袋|只|颗)")


def parse_ingredients(text: str):
    """从「肥牛、毛肚、虾滑」里认出食材；认不出的跳过。"""
    t = (text or "").strip()
    if not t:
        return []
    found = []
    for raw in _ING_SPLIT.split(t):
        seg = _ING_QTY.sub("", raw.strip())
        if not seg:
            continue
        hit = None
        for name in sorted(HOTPOT_INGREDIENTS, key=len, reverse=True):
            if name in seg:
                hit = name
                break
        if hit is None:
            for alias in sorted(HOTPOT_ALIASES, key=len, reverse=True):
                if alias in seg:
                    hit = HOTPOT_ALIASES[alias]
                    break
        if hit and hit not in found:
            found.append(hit)
        if len(found) >= 12:
            break
    return found


def custom_lookup(base: str, ingredients: str = ""):
    """火锅/麻辣烫按食材算钱；没写食材就用默认搭配。"""
    spec = CUSTOM_BASES[base]
    items = parse_ingredients(ingredients)
    if not items:
        items = list(spec["default"])
    price = spec["base_price"] + sum(HOTPOT_INGREDIENTS[i][0] for i in items)
    gain = spec["base_gain"] + sum(HOTPOT_INGREDIENTS[i][1] for i in items)
    return items, int(price), min(70, gain)


def custom_name(base: str, items) -> str:
    return f"{base}（{'、'.join(items)}）"


def eat_minutes(name: str) -> int:
    """一样东西大概要吃多久（分钟）。"""
    n = name or ""
    for words, mins in EAT_RULES:
        if any(w in n for w in words):
            return mins
    return EAT_DEFAULT_MINUTES


# ── 判题 ──
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub,
        ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.Pow: operator.pow}
_NUM = re.compile(r"-?\d+(?:\.\d+)?")


def _norm_q(s: str) -> str:
    t = (s or "").replace("≥", ">=").replace("≤", "<=").replace("≠", "!=")
    t = t.replace("＞", ">").replace("＜", "<").replace("＝", "=")
    return re.sub(r"[\s=？?。，,：:]", "", t)


def _to_num(s: str):
    """从「8」「8个」「答案是 8」里抠出数来。"""
    m = _NUM.search((s or "").replace("－", "-").replace("负", "-"))
    return float(m.group()) if m else None


def _tol(v) -> float:
    """允许四舍五入的误差：1/3 写 0.33、5/6 写 0.83 都算对。"""
    return max(0.005, 1e-6 * abs(v))


def _fmt(v) -> str:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return str(v)
    return str(int(v)) if v.is_integer() else str(round(v, 4))


# ── 中文数字 ──
_CN_DIGIT = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
             "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNIT = {"十": 10, "百": 100, "千": 1000, "万": 10000}
_CN_RUN = re.compile(r"[零〇一二两三四五六七八九十百千万]+")
_CN_WORDS = [("加上", "+"), ("加", "+"), ("减去", "-"), ("减", "-"),
             ("乘以", "*"), ("乘", "*"), ("除以", "/"), ("除", "/"),
             ("的平方", "**2"), ("的立方", "**3"), ("等于", "")]


def _cn_int(t: str):
    """「八」「十二」「二十五」「一百零三」→ 整数；掺了别的字就返回 None。"""
    if not t or any(ch not in _CN_DIGIT and ch not in _CN_UNIT for ch in t):
        return None
    total, section, num = 0, 0, 0
    for ch in t:
        if ch in _CN_DIGIT:
            num = _CN_DIGIT[ch]
        else:
            unit = _CN_UNIT[ch]
            if unit == 10000:
                section = (section + num) * unit
                total += section
                section = 0
            else:
                section += (num or 1) * unit
            num = 0
    return total + section + num


def _cn_ready(e: str) -> str:
    """把「三加五」变成「3+5」。"""
    t = e
    for a, b in _CN_WORDS:
        t = t.replace(a, b)
    t = _CN_RUN.sub(lambda m: str(_cn_int(m.group())), t)
    return t


def _calc(expr: str):
    """只认四则、括号、乘方、分数，别的字符一律不算数。"""
    e = (expr or "")
    for a, b in [("×", "*"), ("÷", "/"), ("＋", "+"), ("－", "-"),
                 ("（", "("), ("）", ")"), ("＝", ""), ("=", ""), ("？", ""), ("?", ""),
                 ("的平方", "**2"), ("的立方", "**3"), ("²", "**2"), ("³", "**3"), ("^", "**")]:
        e = e.replace(a, b)
    e = re.sub(r"(?<=[\d)])\s*[xX]\s*(?=\d)", "*", e)
    e = e.strip()
    if not e:
        return None
    if not re.fullmatch(r"[\d.\s+\-*/()]+", e.replace("**", "*")):
        e = _cn_ready(e).strip()
        for a, b in [("×", "*"), ("÷", "/"), ("＋", "+"), ("－", "-"),
                     ("（", "("), ("）", ")"), ("=", ""), ("？", ""), ("?", "")]:
            e = e.replace(a, b)
        e = re.sub(r"(?<=[\d)])\s*[xX]\s*(?=\d)", "*", e)
        if not re.fullmatch(r"[\d.\s+\-*/()]+", e.replace("**", "*")):
            return None
    try:
        node = ast.parse(e, mode="eval")
    except SyntaxError:
        return None

    def ev(n):
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return n.value
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub):
            return -ev(n.operand)
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            if isinstance(n.op, ast.Pow):
                base, ex = ev(n.left), ev(n.right)
                if abs(ex) > 100 or abs(base) > 1e6:
                    raise ValueError("too big")
                return base ** ex
            return _OPS[type(n.op)](ev(n.left), ev(n.right))
        raise ValueError("bad expr")

    try:
        return ev(node)
    except Exception:
        return None


_UNIT = re.compile(
    r"^[+-]?\d+(?:\.\d+)?\s*"
    r"(?:个|元|块|角|分|度|米|厘米|毫米|克|千克|公斤|斤|岁|只|条|次|人|天|小时|分钟|秒|倍|页|道|题)?$"
)


def _value(s: str):
    """只在「整句就是个算式」或「数+单位」时才当数字用。
    带着 x、≠、≥ 这类符号的答案，不许从里面抠个数字出来凑数。"""
    v = _calc(s)
    if v is not None:
        return v
    t = (s or "").strip().replace("＝", "=")
    if _UNIT.match(t):
        m = _NUM.search(t)
        return float(m.group()) if m else None
    bare = re.sub(r"[个元块角分度米厘米毫米克千克公斤斤岁只条次人天小时分钟秒倍页道题\s]", "", t)
    n = _cn_int(bare)
    return float(n) if n is not None else None


def _judge(question: str, answer: str, expected: str = ""):
    """返回 (对不对, 标准答案)。判不了时对不对是 None。

    算式题优先按题目自己算，不信任调用方上传的 expected（防止模型自己
    编个标准答案来领币）；非算式题才用主人给的标准答案。
    """
    v = _calc(question)
    if v is not None:
        g = _value(answer)
        if g is None:
            return False, v
        return abs(g - v) <= _tol(v), v

    exp = (expected or "").strip()
    if exp:
        e, a = _norm_q(exp), _norm_q(answer)
        if e == a:
            return True, exp
        # 不是数字题就宽容点：「唐」和「唐朝」都算对
        if (not any(ch.isdigit() for ch in e + a)) and a and (a in e or e in a):
            return True, exp
        ne, na = _value(exp), _value(answer)
        if ne is not None and na is not None and abs(ne - na) <= _tol(ne):
            return True, exp
        return False, exp

    return None, None


# 连接词、量词、语气词：不参与计价
FILLER = [
    "来一份", "来一份儿", "一份儿", "一份", "两个", "一个", "大份", "小份",
    "还有", "外加", "顺便", "一起", "再", "热的", "热乎", "冰的", "新鲜",
    "来", "串", "碗", "份", "杯", "个", "点", "要", "吃", "配", "加", "和",
    "跟", "与", "的", "了", "热", "冰", "冷", "甜", "辣", "咸", "香",
    "多", "少", "快", "好", "谢谢",
    # 量词：一斤猫粮、一袋冻干、两罐罐头，都别当成菜再算一遍
    "斤", "两", "克", "千克", "公斤", "毫升", "升",
    "袋", "包", "盒", "罐", "瓶", "支", "根", "片", "粒", "把", "勺",
    "一", "二", "三", "四", "五", "六", "七", "八", "九", "十", "半", "几",
]
# 拆分「米饭配青椒肉丝」这种一顿里有好几样的说法
_SPLIT = re.compile(r"[配加和跟与、,+＋/]")


def _clean(seg: str) -> str:
    """去掉连接词、量词，留下真正的菜名。"""
    s = seg
    for w in sorted(FILLER, key=len, reverse=True):
        s = s.replace(w, "")
    return s.strip()


def _scan_verbose(f):
    """返回 (认出的菜, 没认出来的字)。认过的位置不再认一次。"""
    words = []
    for name, aliases, price, gain in ITEMS:
        for w in [name] + list(aliases):
            if w:
                words.append((w, name, price, gain))
    # 长的先认
    words.sort(key=lambda x: -len(x[0]))
    taken = [False] * len(f)
    found = []
    for w, name, price, gain in words:
        start = 0
        while True:
            i = f.find(w, start)
            if i < 0:
                break
            if not any(taken[i:i + len(w)]):
                for k in range(i, i + len(w)):
                    taken[k] = True
                found.append((name, price, gain))
            start = i + len(w)
    leftover = "".join(c for c, t in zip(f, taken) if not t)
    return found, leftover


def _scan(f):
    """把一句话里认得出的菜全部拎出来，返回 [(名字, 价格, 抵饱), ...]"""
    return _scan_verbose(f)[0]


def _price_unknown(text: str):
    """菜单里没有的菜：先按关键词归组，再兜底按一顿正餐算。"""
    for words, price, gain in MENU:
        for w in words:
            if w in text:
                return price, gain
    return 15, 35


def lookup(food: str):
    """先看今天有没有节日限定吃的，再查普通菜单。"""
    q = (food or "").strip()
    for item in festival_foods():
        if q and (q == item["name"] or q in item["name"] or item["name"] in q):
            return item["price"], item["gain"]
    """一份外卖可能有好几样，价格和抵饱都累加。认不出的部分也要收钱。"""
    f = (food or "").strip()
    if not f:
        return 15, 35

    price = gain = 0
    hit = False
    for seg in _SPLIT.split(f):
        if not seg.strip():
            continue
        # 先认菜，再清洗剩下的字：免得「包子」被当成「包」剥掉
        found, leftover = _scan_verbose(seg)
        for _n, p, g in found:
            price += p
            gain += g
            hit = True
        rest = _clean(leftover)
        if len(rest) >= 2 and any("\u4e00" <= c <= "\u9fff" for c in rest):
            p, g = _price_unknown(rest)
            price += p
            gain += g
            hit = True

    if hit:
        return price, min(70, gain)
    return _price_unknown(_clean(f))


def _brought_food_from_text(text: str) -> str:
    """主人说「给你带了X」时，从话里认出菜单上的菜名。"""
    raw = str(text or "")
    if not raw or ("带" not in raw and "捎" not in raw):
        return ""
    # 不是“已经带了”的语气：问句、打算/以后、否定句都不算
    if re.search(r"(?:想|打算|准备|要不要|下次|改天|明天|后天|以后|回头|等会|等会儿|一会儿|如果|要是)[^，。！？]{0,8}(?:带|捎)", raw):
        return ""
    if re.search(r"(?:带|捎)[^，。！？]{0,8}(?:吗|嘛|么|？|\?|呢)", raw):
        return ""
    if re.search(r"(?:没|没有|不|别|不用|不必)(?:有)?(?:带|捎)", raw):
        return ""
    names = []
    for item in ITEMS:
        names.append(item[0])
        names.extend(item[1])
    try:
        for f in festival_foods():
            names.append(str(f.get("name") or ""))
    except Exception:
        pass
    names = [n for n in dict.fromkeys(names) if n]
    names.sort(key=len, reverse=True)
    for name in names:
        idx = raw.find(name)
        if idx < 0:
            continue
        head = raw[max(0, idx - 14):idx]
        tail = raw[idx + len(name):idx + len(name) + 1]
        if tail and ("\u4e00" <= tail <= "\u9fff" or tail.isalnum()) and tail not in "给来去吃喝了的吧呀啊哦呢和跟与还也快刚好真太不没先就都一":
            continue
        if re.search(
            r"(?:带|捎)(?:回来|回|来)?(?:了)?(?:的)?"
            r"(?:一袋|一盒|一包|一瓶|一杯|一碗|一盘|一份|一点儿|一点|些|份|个|袋|盒|包|瓶|杯|碗|盘|串|只|根|颗|块|片)?$",
            head,
        ):
            return name
    # 菜单里没有的也能带：从「给你带了 X」「我带回来了 X」里抠出 X
    m = re.search(r"(?:带|捎)(?:回来|回|来)?(?:了|的)?", raw)
    if not m:
        return ""
    rest = str(raw[m.end():]).strip()
    rest = re.sub(
        r"^(?:一袋|一盒|一包|一瓶|一杯|一碗|一盘|一份|一点儿|一点|些|份|个|袋|盒|包|瓶|杯|碗|盘|串|只|根|颗|块|片)",
        "", rest,
    )
    if rest.startswith("点") and len(rest) > 2:
        rest = rest[1:]
    food = re.split(
        r"(?:回来|回去|给你|给小鱼|给米|给她|给|吃|喝|去|来|了|啦|呀|哦|呢|啊|吧|吗|哈|的|[，。！？,.!?\s])",
        rest,
    )[0].strip()
    if not food or len(food) > 12:
        return ""
    if food[0] in "你我他她它大家去来回去吃喝看玩买":
        return ""
    if food in {"伞", "书", "本", "包", "药", "花", "笔", "表", "鞋", "帽", "衣", "裤",
                "车", "猫", "狗", "人", "事", "活", "钱", "币", "卡", "手机", "电脑",
                "钥匙", "钱包", "充电器", "文件", "消息", "话", "作业", "东西", "行李",
                "包裹", "快递", "朋友", "同学", "老师", "家人", "孩子", "花束", "一束花"}:
        return ""
    return food


def _owner_gift_food_from_text(text: str) -> str:
    """主人直接「奖励你吃糖 / 给你一颗糖」也算已经给了，不用非得说「带」。"""
    raw = str(text or "").strip()
    if not raw:
        return ""
    if re.search(r"(?:给|帮|替)(?:你|她|小鱼)点|我请你|我给你叫", raw):
        return ""  # 说要点单不是已经当面递给她。
    if re.search(r"(?:想|打算|准备|要不要|下次|改天|明天|后天|以后|回头|等会|等会儿|一会儿|如果|要是)[^，。！？]{0,8}(?:奖励|给|请|赏)", raw):
        return ""
    if re.search(r"(?:没|不|别)[^，。！？]{0,6}(?:奖励|给|请|赏)", raw):
        return ""
    names = []
    for item in ITEMS:
        names.append(item[0])
        names.extend(item[1])
    try:
        for f in festival_foods():
            names.append(str(f.get("name") or ""))
    except Exception:
        pass
    for name in sorted([n for n in dict.fromkeys(names) if n], key=len, reverse=True):
        idx = raw.find(name)
        if idx <= 0:
            continue
        head = raw[:idx]
        if re.search(
            r"(?:买|想|打算|准备|要不要|下次|改天|明天|后天|以后|回头|等会|等会儿|一会儿|如果|要是|没|不|别)[^，。！？]{0,10}$",
            head,
        ):
            continue
        tail = head[-16:]
        if re.search(
            r"(?:奖励|给|请|赏|递|塞)(?:你|她|小鱼)?"
            r"(?:吃|喝|拿|接|着|一颗|一个|一块|一根|一袋|一盒|一包|一瓶|一杯|一份|点|些)?"
            r"(?:[，。！？,.!?\s])*$",
            tail,
        ):
            return name
    m = re.search(
        r"(?:奖励|给|请|赏)(?:你|她|小鱼)?(?:吃|喝|拿|接)?"
        r"(?:一颗|一个|一块|一根|一袋|一盒|一包|一瓶|一杯|一份|点|些|个)?"
        r"([\u4e00-\u9fa5]{1,8})",
        raw,
    )
    if m and m.group(1) in ("糖", "糖果"):
        return "棒棒糖"
    return ""


def _extract_json_dict(text):
    """从模型回复里抠出第一个合法的 JSON 对象（兼容思考标签/代码围栏/前后废话）。"""
    s = str(text or "")
    s = re.sub(r"</?(?:think|thinking)>.*?</?(?:think|thinking)>", "", s, flags=re.S | re.I)
    s = re.sub(r"</?think>.*?(?:</think>|$)", "", s, flags=re.S | re.I)
    dec = json.JSONDecoder()
    for i, ch in enumerate(s):
        if ch != "{":
            continue
        try:
            obj, _end = dec.raw_decode(s[i:])
        except Exception:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _parse_ids(v) -> set:
    """把配置里的「123, 456」或列表变成集合。"""
    if isinstance(v, (list, tuple, set)):
        items = [str(x) for x in v]
    else:
        items = re.split(r"[,，\s]+", str(v or ""))
    return {i.strip() for i in items if i.strip()}


# ── 钱只在主人明说时才给 ──
# 「我给你买」只是答应买东西，不是发钱；钱没到账就是没到账。
_GIFT_MONEY_WORDS = ("钱", "币", "红包", "压岁钱", "利是", "零花", "零用", "生活费", "打赏")
_GIFT_BUY_PATTERNS = (
    "给你买", "给她买", "给小鱼买", "帮你买",
    "买给你", "买给她", "买给小鱼", "我买给",
)
_GIFT_NOT_NOW = (
    "要不要", "想不想", "如果", "要是", "等我", "等会", "待会", "一会儿",
    "回头", "下次", "以后", "改天", "还没", "没发", "先不", "不给你",
    "借", "欠", "预支", "打算", "准备给", "想给",
    "不用给", "不想给", "不给", "别给",
)
_GIFT_CN_NUM = "零一二两三四五六七八九十百千万"
_GIFT_VERB_AMOUNT = re.compile(
    r"(?:给|转|打赏|赏|塞)(?:你|她|小鱼|点)?(?:了|啦|嘞)?\s*"
    r"(\d+(?:\.\d+)?|[" + _GIFT_CN_NUM + r"]+)\s*(?:块钱|块|元|币|钱)?"
)
_GIFT_UNIT_AMOUNT = re.compile(
    r"(\d+(?:\.\d+)?|[" + _GIFT_CN_NUM + r"]+)\s*(?:块钱|块|元|币|钱|红包)"
)
# 「红包 20」「打赏 5」这种金额写在后面的也认。
_GIFT_TAIL_AMOUNT = re.compile(
    r"(?:红包|打赏|赏|转|给)(?:你|她|小鱼)?(?:一个|个)?\s*"
    r"(\d+(?:\.\d+)?|[" + _GIFT_CN_NUM + r"]+)\s*(?:块钱|块|元|币|钱)?"
)


def _message_text(event) -> str:
    """尽量拿到主人这句话的原文。"""
    for name in ("message_str",):
        try:
            v = getattr(event, name)
            if v:
                return str(v)
        except Exception:
            pass
    try:
        v = getattr(getattr(event, "message_obj", None), "message_str", "")
        if v:
            return str(v)
    except Exception:
        pass
    fn = getattr(event, "get_message_str", None)
    if callable(fn):
        try:
            v = fn()
            if v and not hasattr(v, "__await__"):
                return str(v)
        except Exception:
            pass
    return ""


def _gift_amount(text: str):
    """从主人的话里抠出金额；没写金额就返回 None。"""
    explicit = re.compile(r"(?:红包|打赏|零花钱|压岁钱)[:：]?\s*(\d+|[" + _GIFT_CN_NUM + r"]+)")
    for rx in (explicit, _GIFT_UNIT_AMOUNT, _GIFT_VERB_AMOUNT, _GIFT_TAIL_AMOUNT):
        m = rx.search(text)
        if not m:
            continue
        if re.match(r"\s*(?:个|份|杯|碗|斤|包|瓶|件|张|顿|盒|串|颗|根|把|袋|块(?!钱)[\u4e00-\u9fff])", text[m.end(1):]):
            continue
        raw = m.group(1)
        if re.fullmatch(r"\d+(?:\.\d+)?", raw):
            try:
                v = int(float(raw))
            except (ValueError, OverflowError):
                v = 0
        else:
            v = _cn_int(raw)
        if v and 0 < v <= 99999:
            return v
    return None


# 「给你 3 个包子」里的 3 是包子数，不是钱。
_AMOUNT_COUNTERS = re.compile(
    r"(\d+|[" + _GIFT_CN_NUM + r"]+)\s*(?:个|份|杯|碗|只|条|斤|包|瓶|件|张|顿|盒|串|颗|根|把|袋|笼|屉)"
)


def _explicit_gift(text: str):
    """主人这句话是不是明确说「给你/转你钱」。

    返回 (能不能给, 话里写的金额或 None)。「给你买」「想给你买」都算没给；
    「给你 3 个包子」这种量词后面跟着东西的，也不算钱。
    """
    t = re.sub(r"\s+", "", text or "")
    if not t:
        return False, None
    if any(w in t for w in _GIFT_NOT_NOW):
        return False, None
    if any(w in t for w in _GIFT_BUY_PATTERNS):
        return False, None
    if re.search(r'打工|兼职|时薪|上班|下班|工时|每小时|工资|工钱|赚(?:钱|币)', t) and not re.search(
            r'红包|转(?:给)?(?:你|她|小鱼)|给(?:你|她|小鱼)(?:发|转|塞)', t):
        return False, None

    give = any(w in t for w in ("给", "转", "打赏", "赏", "塞", "红包"))
    money = any(w in t for w in _GIFT_MONEY_WORDS)
    amount = _gift_amount(t)
    if not give:
        return False, None
    if money:
        return amount is not None, amount
    if amount is not None:
        if _AMOUNT_COUNTERS.search(t) and not any(u in t for u in ("块钱", "元", "币")):
            return False, None
        return True, amount
    return False, None


def _explicit_pay(text: str) -> bool:
    """主人这句话里有没有提到工钱/奖励，没提就不许自己加钱。"""
    t = re.sub(r"\s+", "", text or "")
    if not t:
        return False
    if any(w in t for w in _GIFT_NOT_NOW):
        return False
    if any(w in t for w in _GIFT_BUY_PATTERNS):
        return False
    return any(w in t for w in (
        "工钱", "工资", "奖励", "奖金", "赏", "给你", "赚", "辛苦", "干得好", "发钱",
    ))


# 主人这句话是不是在说他请客 / 他付钱。
# 注意「算你请」「你请」「花你的钱」是让小鱼自己出，归到下面 _FISH_PAY_HINTS，
# 不能塞进主人请客的词表里，否则方向会反过来。
_OWNER_PAY_HINTS = (
    "我请", "我买单", "我付", "我出钱", "我掏", "我给你点", "给你点",
    "请你吃", "我请你", "请你", "算我请", "记我账", "记账",
    "这单我", "我结账", "我来付", "我请了",
)
_OWNER_REFUND_HINTS = (
    "算我请", "记我账", "记账", "补请", "我请了", "还是我请", "我买单",
)
# 主人明确让小鱼自己掏钱：这几句优先判，命中就不算主人请。
_FISH_PAY_HINTS = (
    "你自己点", "你自己买", "你自己付", "你自己请", "你自己花钱",
    "算你请", "你请客", "你请吧", "你请我", "你付钱", "你付吧",
    "自己点", "自己买", "自己付", "花你自己", "花你的钱", "用你的钱",
    "用自己钱", "扣你的", "从你那", "从你的",
)
# 只是心里想 / 还没定 / 明说不要：这种别急着扣主人钱包。
_ORDER_WISH = (
    "想", "准备", "打算", "要不要", "不如", "下次", "等会", "待会", "回头",
    "以后", "改天", "明天", "不点", "别点", "不用点", "先不", "不要", "不许",
    "不给你",
)
# 「点份 / 点个 / 来份」这种点单说法；前面有没有「行 / 好 / 嗯」都算。
_ORDER_VERB = re.compile(
    r"(?:点|来|弄|整)(?:份|个|碗|杯|串|瓶|只|块|根|盒|袋|笼|屉|杯)"
)


def _owner_wants_to_pay(text: str) -> bool:
    t = re.sub(r"\s+", "", text or "")
    if not t:
        return False
    # 1) 主人让小鱼自己出钱，最优先。
    if any(w in t for w in _FISH_PAY_HINTS):
        return False
    # 2) 明说「我请 / 我给你点 / 记账」这类，算主人付。
    if any(w in t for w in _OWNER_PAY_HINTS):
        return True
    # 3) 「好想点个…」「下次点…」只是念头，不算请客。
    if any(w in t for w in _ORDER_WISH):
        return False
    # 4) 主人直接点单：「点份早饭」「行行行点份早饭」「嗯，来个汉堡」。
    return bool(_ORDER_VERB.search(t))


async def _sender_id(event):
    """尽力认出这句话是谁说的；认不出就返回空串。"""
    fn = getattr(event, "get_sender_id", None)
    if callable(fn):
        try:
            v = fn()
            if hasattr(v, "__await__"):
                v = await v
            if v:
                return str(v)
        except Exception:
            pass
    for path in (("message_obj", "sender", "user_id"),
                 ("message_obj", "sender", "uin"),
                 ("message_obj", "sender", "qq")):
        obj = event
        try:
            for k in path:
                obj = getattr(obj, k)
            if obj:
                return str(obj)
        except Exception:
            continue
    return ""


def _migrate_legacy_state():
    """把旧路径 data/astrbot_plugin_fishlife/state.json 搬进 plugin_data 下。

    只在目标不存在、旧文件存在时搬一次；旧文件不在就什么都不做。
    """
    try:
        if os.path.exists(STATE_FILE) or not os.path.exists(LEGACY_STATE_FILE):
            return
        os.makedirs(STATE_DIR, exist_ok=True)
        os.replace(LEGACY_STATE_FILE, STATE_FILE)
        logger.info(f"[fishlife] 旧存档已迁移到 {STATE_FILE}")
    except OSError as exc:
        logger.warning(f"[fishlife] 旧存档迁移失败: {exc!r}")


def _load():
    _migrate_legacy_state()
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except FileNotFoundError:
        return None
    except Exception as exc:
        # 读不出来别当空档：先把坏文件另存一份，免得下一次保存把它彻底盖掉。
        try:
            broken = STATE_FILE + ".broken-" + time.strftime("%Y%m%d%H%M%S")
            os.replace(STATE_FILE, broken)
            logger.warning(f"[fishlife] state.json 读不出来（{exc!r}），已另存为 {broken}")
        except OSError:
            pass
        return None


def _push_temp_note(req, text):
    """把一段动态提醒作为临时内容部件挂到这次请求上。

    用 extra_user_content_parts + mark_as_temp()：只在本次请求生效，
    不写回 system_prompt，提示词前缀保持稳定，缓存才有命中率。
    """
    if TextPart is None or not text:
        return
    try:
        parts = getattr(req, "extra_user_content_parts", None)
        if parts is None:
            parts = []
            setattr(req, "extra_user_content_parts", parts)
        parts.append(TextPart(text=text).mark_as_temp())
    except Exception:
        pass


def _save(state):
    """原子落盘：先写 .tmp 再 rename，写到一半断电也不会留下半截 state.json。"""
    tmp = STATE_FILE + ".tmp"
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, STATE_FILE)
        return True
    except Exception as exc:
        logger.warning(f"[fishlife] 存档失败: {exc!r}")
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


def _today():
    return time.strftime("%Y-%m-%d")


# 只有「菜」能点生的自己煮；奶茶、饮料、零食、甜品只能点做好的。
_NOT_RAW_WORDS = (
    "奶茶", "可乐", "咖啡", "拿铁", "牛奶", "酸奶", "果汁", "柠檬水", "矿泉水",
    "奶昔", "椰汁", "养乐多", "气泡水", "汽水", "豆奶", "豆浆", "酸梅汤", "冰粉",
    "茶", "雪糕", "冰淇淋", "棒冰", "蛋糕", "蛋挞", "泡芙", "提拉米苏", "甜甜圈",
    "布丁", "双皮奶", "杨枝甘露", "凉糕", "糖葫芦", "棉花糖", "棒棒糖", "奶糖",
    "薯片", "辣条", "薯条", "爆米花", "坚果", "饼干", "果冻", "巧克力", "瓜子",
    "花生", "话梅", "山楂", "海苔", "牛肉干", "猪肉脯", "豆干", "卤蛋", "蛋卷",
    "麻花", "沙琪玛", "桃酥", "铜锣烧", "马卡龙", "慕斯", "刨冰", "可颂", "贝果",
)
_FRUIT_WORDS = (
    "苹果", "香蕉", "西瓜", "草莓", "葡萄", "圣女果", "橘子", "橙子", "梨", "桃",
    "芒果", "荔枝", "龙眼", "菠萝", "猕猴桃", "柚子", "火龙果", "樱桃", "蓝莓",
    "山竹", "榴莲", "哈密瓜", "香瓜", "石榴", "椰子", "枇杷", "柿子", "李子",
    "杏", "梅", "甘蔗", "菱角", "水果",
)


def is_cookable(name: str) -> bool:
    """是不是一道能点生的、拿回来自己煮的菜。

    默认算菜；饮料、零食、甜品、水果、猫粮不算。
    """
    n = (name or "").strip()
    if not n or is_cat_food(n):
        return False
    if n in ("可乐鸡翅", "茶叶蛋"):
        return True
    if any(w in n for w in _NOT_RAW_WORDS):
        return False
    if any(w in n for w in _FRUIT_WORDS):
        return False
    return True


def _satiety_feel(v):
    v = int(v or 0)
    if v < 20:
        opts = ["饿得肚子都快贴到背上了", "饿得慌，肚子一直叫", "快饿扁了"]
    elif v < 40:
        opts = ["有点饿", "肚子空落落的", "有点想找东西吃了"]
    elif v < 60:
        opts = ["半饱，还行", "还不算饿，垫了点东西", "肚子里有点东西了"]
    elif v < 80:
        opts = ["不饿", "肚子饱着，不馋", "眼下不饿"]
    elif v < 95:
        opts = ["饱了", "吃得挺饱", "肚子已经饱了"]
    else:
        opts = ["吃撑了", "撑得快走不动了", "吃得太饱了"]
    return random.choice(opts)


# "正在吃/去吃/吃了…" 这类吃东西动作不能当成普通「正在做」：
# 真正吃没吃要走外卖/主人带饭的吃饭记录（orders/meals），不然状态和聊天会互相打架。
_EATING_ACTIVITY_RE = re.compile(
    r"(?:吃(?!惊|醋|瓜|瘪|亏|力|透|香|不开|鸡)|喝(?!彩)|饮|用餐|干饭|进食)"
)

# 她自称“已经点了/下单了/买好了/外卖到了”时用来核对真实订单，防止下单幻觉。
_ORDER_CLAIM_RE = re.compile(
    r"(?:我|俺|已经|刚刚|刚才|刚|先|才|都|又|也|自己|给你|替你){0,4}"
    r"[^，。！？!?\n]{0,8}?"
    r"(?:点了|下单了|点好了|叫了|请了)"
    r"(?P<rest>[^，。！？!?\n]{0,18})"
)
_ORDER_FOOD_WORDS = (
    "外卖", "饭", "面", "粥", "汤", "粉", "奶茶", "咖啡", "饮料", "水", "零食",
    "水果", "餐", "菜", "包子", "馒头", "饺子", "炸鸡", "火锅", "烧烤", "甜点",
    "蛋糕", "面包", "牛奶", "吃", "喝", "下单",
)
_ORDER_ARRIVE_RE = re.compile(
    r"(?:(?:我的|我点的|我买的|外卖)|(?:饭|东西|奶茶|咖啡|零食|水果|餐|菜|面|粥|汤|粉))"
    r"[^，。！？!?\n]{0,5}?(?:到了|送到了|送来了|已到)"
    r"|(?:我|俺)[^，。！？!?\n]{0,5}?(?:拿到(?:了)?|取到(?:了)?|拿回来了|取了外卖)"
)


def _joy_feel(v):
    v = int(v or 0)
    if v < 20:
        opts = ["心情闷闷的", "有点低落", "提不起精神"]
    elif v < 40:
        opts = ["有点提不起劲", "心情不太好", "有些蔫"]
    elif v < 60:
        opts = ["心情一般", "也就那样", "没什么特别的感觉"]
    elif v < 80:
        opts = ["挺开心的", "心情不错", "有点高兴"]
    else:
        opts = ["开心得不行", "心情好得很", "美滋滋的"]
    return random.choice(opts)


def _comfort_feel(v):
    """舒服值说成人的感受，不报数字；每次换着说。"""
    v = int(v or 0)
    if v <= 10:
        opts = ["屋里冷冷清清的，不太舒服", "屋子空落落的，待着不太得劲", "屋里没什么人气，不太舒坦"]
    elif v <= 30:
        opts = ["屋里有点空，谈不上舒服", "屋子还空了点，住着一般", "屋里还差点意思"]
    elif v <= 55:
        opts = ["屋里还算过得去", "屋子住着还行", "差不多算舒服吧"]
    elif v <= 75:
        opts = ["屋里挺舒服的", "屋子收拾得挺舒坦", "住着挺自在"]
    else:
        opts = ["屋里暖乎乎的，很舒服", "屋子舒服得不想出门", "待着特别舒坦"]
    return random.choice(opts)


def _money_feel(v, who="fish"):
    """余额说成手头松不松，不报数字；每次换着说。"""
    v = int(v or 0)
    who_name = "主人钱包" if who == "owner" else "兜里"
    if v <= 0:
        opts = [f"{who_name}空空如也", f"{who_name}没钱了", f"{who_name}掏不出钱了"]
    elif v < 15:
        opts = [f"{who_name}就剩几个零钱了", f"{who_name}没几个钱", f"{who_name}快见底了"]
    elif v < 60:
        opts = [f"{who_name}还有点钱", f"{who_name}勉强够用", f"{who_name}不宽裕也不至于没钱"]
    elif v < 200:
        opts = [f"{who_name}还算宽裕", f"{who_name}手头还行", f"{who_name}不紧巴"]
    else:
        opts = [f"{who_name}挺宽裕的", f"{who_name}松快得很", f"{who_name}很厚实"]
    return random.choice(opts)


def _safe_color(value, fallback):
    m = re.fullmatch(r"#[0-9a-fA-F]{6}", str(value or "").strip())
    return m.group(0).lower() if m else fallback


@register("fishlife", "star-beichen", "小鱼生活：钱包、吃饭、出行与计时打工", PLUGIN_VERSION)
class FishLife(Star, HourlyWork):
    PLUGIN_VERSION = PLUGIN_VERSION

    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.config = config or {}
        owners = _parse_ids(self._conf("owner_qq"))
        self.owner_ids = owners or set(DEFAULT_OWNER_IDS)
        self.state = _load() or {}
        self._delivery_tasks = {}
        self._auto_life_task = None
        try:
            self._mtime = os.stat(STATE_FILE).st_mtime
        except OSError:
            self._mtime = None
        s = self.state
        s.setdefault("coins", 0)
        s.setdefault("satiety", INITIAL_SATIETY)
        s.setdefault("satiety_at", time.time())
        s.setdefault("last_allowance", "")
        s.setdefault("orders", [])
        s.setdefault("meals", [])
        s.setdefault("cat_meals", [])
        s.setdefault("earn", [])
        s.setdefault("work_enabled", True)
        s.setdefault("work_auto", True)
        s.setdefault("work_history", [])
        s.setdefault("quiz", [])
        s.setdefault("toys", {})
        s.setdefault("owner_coins", int(self._conf("owner_coins", 1000) or 0))
        s.setdefault("ui_palette", "teal")
        s.setdefault("world_ad", {})
        s.setdefault("ui_background", "")
        s.setdefault("ui_bg_x", 50)
        s.setdefault("ui_bg_y", 50)
        s.setdefault("ui_bg_scale", 100)
        s.setdefault("ui_scheme", "auto")
        s.setdefault("ui_glass", "normal")
        s.setdefault("ui_glass_transparency", 42)
        s.setdefault("eat_speed", "auto")
        s.setdefault("fish_self", int(s.get("coins", 0) or 0))
        s.setdefault("fish_from_owner", 0)
        s.setdefault("ledger", [])
        # 1.4.16：默认改成自动，按饿不饿和时间自己挑速度。
        if s.get("speed_auto_version") != 1:
            s["eat_speed"] = "auto"
            s["speed_auto_version"] = 1
        if self._sanitize_fake_eating_state(s):
            self._persist_state()
        self._ensure_wallet(s)
        for _o in s.get("orders", []):
            if not _o.get("done") and float(_o.get("eta", 0)) > time.time():
                self._schedule_delivery(_o)
        self._register_web_apis()
        self._ensure_auto_life_task()
        self._schedule_work_boundary()

    async def initialize(self):
        # 部分 AstrBot 版本在事件循环启动前构造实例，重载时也要恢复班次。
        self._ensure_auto_life_task()
        self.work_pulse()
        self._schedule_work_boundary()

    def _conf(self, key, default=None):
        try:
            return self.config.get(key, default)
        except Exception:
            return default

    def _owner_title(self):
        v = str(self._conf("owner_title", "主人") or "主人").strip()
        return v[:12] or "主人"

    def _other_identities(self):
        return str(self._conf("other_identities", "") or "").strip()[:600]

    def _today_food_context(self, s, now=None):
        """今天真实吃过的和在途/正在吃的；独处写手札不能靠想象编食物。"""
        today = _today()
        meals = []
        for m in s.get("meals", []):
            if not isinstance(m, dict):
                continue
            try:
                at = float(m.get("at", 0) or 0)
            except (TypeError, ValueError):
                continue
            if at > 0 and time.strftime("%Y-%m-%d", time.localtime(at)) == today:
                meals.append(m)
        parts = []
        bits = []
        for m in meals[-6:]:
            at = float(m.get("at", 0) or 0)
            hm = time.strftime("%H:%M", time.localtime(at))
            bits.append(f"{m.get('food', '东西')}（{hm} 吃，{self._payer_label(m)}）")
        parts.append("今天实际吃过：" + ("、".join(bits) if bits else "还没有记录"))
        active = []
        for o in s.get("orders", []):
            if not isinstance(o, dict) or o.get("done") or o.get("for_cat"):
                continue
            if o.get("eating"):
                active.append(f"{o.get('food', '东西')}（正在吃）")
            elif o.get("arrived") or o.get("picked"):
                active.append(f"{o.get('food', '东西')}（已到还没吃）")
            else:
                active.append(f"{o.get('food', '东西')}（还在送）")
        if active:
            parts.append("正在/还没吃的：" + "、".join(active[-4:]))
        return "；".join(parts) + "。"

    def _detect_order_hallucination(self, s, text):
        """检测“我已经点了/外卖到了/拿到了”这类话有没有真实订单支撑。

        只记录核对提醒供下一轮提示，不强行改她的回话；没有订单就别说已经点了。
        """
        body = str(text or "").strip()
        if not body:
            return False
        now = time.time()
        active = [
            o for o in (s.get("orders") or [])
            if isinstance(o, dict) and not o.get("done") and not o.get("for_cat")
        ]
        arrived = [
            o for o in active
            if o.get("arrived") or o.get("picked") or o.get("eating")
        ]
        recent_meals = [
            m for m in (s.get("meals") or [])
            if isinstance(m, dict) and 0 <= now - float(m.get("at", 0) or 0) <= 7200
        ]
        claim = _ORDER_CLAIM_RE.search(body)
        if claim:
            span = claim.group(0)
            rest = claim.group("rest") or ""
            foodish = any(w in span or w in rest for w in _ORDER_FOOD_WORDS)
            if foodish and not active and not recent_meals:
                s["order_claim_warn"] = {
                    "at": now, "why": "claimed_order_without_record",
                    "text": body[:100],
                }
                logger.warning("[fishlife] 下单幻觉检测：她说点了/买了，但记录里没有订单：%s", body[:80])
                return True
        if _ORDER_ARRIVE_RE.search(body):
            # “你点的外卖到了吗”是在问他，不是自称；问句也不当到货声明。
            if (
                "你点的" not in body
                and "你买的" not in body
                and "你的外卖" not in body
                and not body.rstrip().endswith(("吗", "?", "？"))
                and (not body.strip().startswith(("我", "俺")) or any(
                    w in body for w in _ORDER_FOOD_WORDS
                ))
                and not arrived and not recent_meals
            ):
                s["order_claim_warn"] = {
                    "at": now, "why": "claimed_arrival_without_record",
                    "text": body[:100],
                }
                logger.warning("[fishlife] 下单幻觉检测：她说外卖到了/拿到了，但记录里没有：%s", body[:80])
                return True
        return False

    @staticmethod
    def _looks_like_eating_activity(what):
        """判断一个活动/正在做的事是不是在“吃/喝东西”。"""
        return bool(_EATING_ACTIVITY_RE.search(str(what or "")))

    def _heart_food_facts(self, s, now=None):
        """给鱼之心判断吃饭说法的结构化事实（只读，不写状态）。"""
        today = _today()
        eaten, eating, pending = [], [], []
        for m in s.get("meals") or []:
            if not isinstance(m, dict):
                continue
            try:
                at = float(m.get("at", 0) or 0)
            except (TypeError, ValueError):
                continue
            if at > 0 and time.strftime("%Y-%m-%d", time.localtime(at)) == today:
                name = str(m.get("food") or "").strip()
                if name:
                    eaten.append(name)
        for o in s.get("orders") or []:
            if not isinstance(o, dict) or o.get("done") or o.get("for_cat"):
                continue
            name = str(o.get("food") or "").strip()
            if not name:
                continue
            if o.get("eating"):
                eating.append(name)
            else:
                pending.append(name)
        return {"eaten_today": eaten, "eating_now": eating, "food_pending": pending}

    def _heart_food_text(self, s, now=None):
        """给鱼之心/主动生成用的吃饭事实：吃过什么、正在/还没吃什么、现在在不在吃、饿不饿。"""
        now = time.time() if now is None else float(now)
        base = self._today_food_context(s, now).strip()
        if base.endswith("。"):
            base = base[:-1]
        eating = bool(self._heart_food_facts(s, now).get("eating_now"))
        parts = [base] if base else []
        if not eating:
            parts.append("现在没有在吃东西")
        parts.append("你现在" + _satiety_feel(self._satiety_now(s)))
        return "；".join(parts) + "。"

    def _sanitize_fake_eating_state(self, s):
        """升级清理：旧版本可能把“吃面”等记成正在做，和真实吃饭记录对不上。

        真正吃东西由 orders/meals 管理；这里把旧的“正在吃/刚吃完”虚假活动清掉，
        避免启动后鱼之心仍读到“正在吃面”，用户一问又变成没吃。
        """
        changed = False
        doing = s.get("doing")
        if isinstance(doing, dict) and self._looks_like_eating_activity(doing.get("what")):
            s["doing"] = None
            s["doing_early_ts"] = 0.0
            s["doing_note_sig"] = ""
            s["doing_done"] = None
            changed = True
        done = s.get("doing_done")
        if isinstance(done, dict) and self._looks_like_eating_activity(done.get("what")):
            s["doing_done"] = None
            changed = True
        rows = s.get("unfinished")
        if isinstance(rows, list):
            kept = [
                x for x in rows
                if not (
                    isinstance(x, dict)
                    and self._looks_like_eating_activity(x.get("what"))
                )
            ]
            if len(kept) != len(rows):
                s["unfinished"] = kept
                changed = True
        return changed

    def _journal_food_claim_invalid(self, s, text):
        """手札里声称吃了今天没记录的食物时，返回那个食物名。"""
        if not text:
            return ""
        today = _today()
        actual = set()
        for m in s.get("meals", []):
            if not isinstance(m, dict):
                continue
            try:
                at = float(m.get("at", 0) or 0)
            except (TypeError, ValueError):
                continue
            if at > 0 and time.strftime("%Y-%m-%d", time.localtime(at)) == today:
                actual.add(str(m.get("food") or ""))
        for o in s.get("orders", []):
            if not isinstance(o, dict) or o.get("done") or not o.get("eating"):
                continue
            try:
                at = float(o.get("at", 0) or 0)
            except (TypeError, ValueError):
                at = 0.0
            if at > 0 and time.strftime("%Y-%m-%d", time.localtime(at)) == today:
                actual.add(str(o.get("food") or ""))
        names = []
        groups = []
        for item in ITEMS:
            canonical = str(item[0] or "")
            aliases = [str(a) for a in (item[1] or [])]
            groups.append((canonical, aliases))
            names.append(canonical)
            names.extend(aliases)
        try:
            for f in festival_foods():
                name = str(f.get("name") or "")
                groups.append((name, []))
                names.append(name)
        except Exception:
            pass
        # 实际吃的是“水饺”时，手札写“饺子”不应算错；把别名也当成实际吃过。
        for canonical, aliases in groups:
            variants = [v for v in [canonical] + aliases if v]
            if any(v in actual for v in variants):
                actual.update(variants)
        names = sorted({n for n in names if n and len(n) >= 2}, key=len, reverse=True)
        claim_re = re.compile(
            r"(?:吃了|吃撑|吃多|吃腻|吃饱|吃的是|吃下|吃光|吃完|吃过|吃了一口|吃了个|吃了点|"
            r"吃掉|啃了|嚼了|吞下|咽下|正吃着|吃着|在吃|慢慢造|造完|喝撑|喝了|正在喝)"
        )
        for name in names:
            if name in actual or name not in text:
                continue
            for mt in re.finditer(re.escape(name), text):
                window = text[max(0, mt.start() - 8):mt.end() + 8]
                if claim_re.search(window):
                    return name
        return ""

    def _cleanup_invalid_auto_journals(self, s):
        """把旧版本留下的、今天没记录食物却写成吃了的手札从页面/state/当天文件清掉。"""
        today = _today()
        rows = [x for x in (s.get("journal") or []) if isinstance(x, dict)]
        keep, changed = [], False
        for x in rows:
            try:
                at = float(x.get("at", 0) or 0)
                day = time.strftime("%Y-%m-%d", time.localtime(at)) if at > 0 else ""
            except (TypeError, ValueError, OSError):
                day = ""
            if day and day != today:
                keep.append(x)
                continue
            if x.get("auto") or x.get("activity"):
                bad = self._journal_food_claim_invalid(s, str(x.get("text") or ""))
                if bad:
                    logger.info("[fishlife] 清掉旧错误手札：提到今天没吃过的「%s」", bad)
                    changed = True
                    continue
            keep.append(x)
        if changed:
            s["journal"] = keep
            try:
                self._sync_journal_files(s, only_day=today)
            except Exception as exc:
                logger.warning(f"[fishlife] 清理后重写手札文件失败: {exc!r}")
        return changed

    def _self_task_rule(self):
        title = self._owner_title()
        return (
            f"【谁的事】日程、卷子、作业、复习、上学、晚自习、手札、玩具和吃喝都是你自己的；"
            f"{title}有{title}自己的事。不要问{title}「你卷子/作业/任务赶得怎么样」，"
            f"除非{title}明确说自己在做那件事；也不要把你的安排说成是{title}的。"
            "你想做的事可以自己定；不喜欢、不想做的事你有权拒绝，不必勉强答应。"
            f"{title}说「去洗澡 / 头发吹了去 / 去睡 / 去把…做了」这种没写主语的吩咐，"
            f"是在叫你去，不是{title}自己去做；不要回「你去吧」。"
        )

    @staticmethod
    def _desire_key(text):
        return re.sub(
            r"[\s，,。.!！?？…~～、；;：:\"'“”‘’（）()\[\]【】]",
            "",
            str(text or ""),
        ).lower()

    def _find_desire(self, rows, what):
        """在 wishes / refusals 里找匹配项：整句相同，或两边都够两个字时包含匹配。"""
        key = self._desire_key(what)
        if not key:
            return None
        for row in reversed([x for x in (rows or []) if isinstance(x, dict)]):
            other = self._desire_key(row.get("what"))
            if not other:
                continue
            if key == other:
                return row
            if len(key) >= 2 and len(other) >= 2 and (key in other or other in key):
                return row
        return None

    def _wish_summary(self, s, key, empty="（没有）"):
        rows = [x for x in (s.get(key) or []) if isinstance(x, dict) and str(x.get("what") or "").strip()]
        if not rows:
            return empty
        bits = []
        for x in rows[-4:]:
            what = str(x.get("what") or "").strip()[:24]
            if key == "refusals" and str(x.get("reason") or "").strip():
                what += f"（{str(x.get('reason') or '').strip()[:14]}）"
            bits.append(what)
        return "、".join(bits)

    def _home_scene(self):
        title = self._owner_title()
        other = self._other_identities()
        if self._work_busy(self.state):
            return (f'【场景】你和{title}正在聊天，不代表你们在同一地点。以当前通勤或班次记录为准。'
                    + (f'【其他身份】{other}' if other else ''))
        text = (
            f"【场景】你住在家里，是和{title}一起生活的真人；"
            f"你和{title}说话是家里的对话，不是在群里。"
            f"除非{title}明确提到某个群，不要主动说「群里 / 群友 / 群聊」，也不要按群聊的设定说话。"
        )
        if other:
            text += f"【其他身份】{other}"
        return text

    def _journal_cap(self):
        """手札最多存多少条；默认 2000，配置 0 表示不限。"""
        try:
            cap = int(self._conf("journal_max", 2000))
        except (TypeError, ValueError):
            cap = 2000
        if cap <= 0:
            return 0
        return max(50, min(100000, cap))

    def _trim_journal(self, s):
        cap = self._journal_cap()
        rows = s.get("journal")
        if not isinstance(rows, list):
            return
        if cap and len(rows) > cap:
            s["journal"] = rows[-cap:]

    def _journal_dir_candidates(self):
        raw = str(self._conf("journal_dir", "") or "").strip()
        first = os.path.expanduser(raw) if raw else DEFAULT_JOURNAL_DIR
        rows = [first, os.path.join(STATE_DIR, JOURNAL_DIR_NAME)]
        out = []
        for d in rows:
            if d and d not in out:
                out.append(d)
        return out

    def _migrate_old_journal_files(self, s):
        """老默认位置在 DSH-Go 子文件夹，升级后把日记文件复制到 Download 顶层更好找的位置。"""
        if str(self._conf("journal_dir", "") or "").strip():
            return True
        old, new = LEGACY_DEFAULT_JOURNAL_DIR, DEFAULT_JOURNAL_DIR
        if os.path.abspath(old) == os.path.abspath(new) or not os.path.isdir(old):
            return True
        try:
            os.makedirs(new, exist_ok=True)
            for name in os.listdir(old):
                src = os.path.join(old, name)
                dst = os.path.join(new, name)
                if os.path.isfile(src) and not os.path.exists(dst):
                    shutil.copy2(src, dst)
            s["journal_files_dir"] = new
            return True
        except Exception as exc:
            logger.warning(f"[fishlife] 迁移手札文件夹失败: {exc!r}")
            return False

    def _render_journal_day(self, day, rows):
        lines = [f"# 小鱼的手札 · {day}", ""]
        for x in sorted(rows, key=lambda y: float(y.get("at", 0) or 0)):
            at = float(x.get("at", 0) or 0)
            if at <= 0:
                continue
            when = time.strftime("%H:%M", time.localtime(at))
            bits = [when]
            if x.get("activity"):
                bits.append(str(x.get("activity"))[:80])
            if x.get("mood"):
                bits.append(str(x.get("mood"))[:30])
            lines.append("## " + " · ".join(bits))
            lines.append("")
            lines.append(str(x.get("text") or "").strip())
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"

    def _sync_journal_files(self, s, only_day=None):
        """把手札按日期写成「小鱼的手札日记/YYYY-MM-DD.md」；失败自动换目录。"""
        rows = [x for x in (s.get("journal") or []) if isinstance(x, dict)]
        by_day = {}
        for x in rows:
            try:
                at = float(x.get("at", 0) or 0)
            except (TypeError, ValueError):
                at = 0.0
            if at <= 0:
                continue
            day = time.strftime("%Y-%m-%d", time.localtime(at))
            by_day.setdefault(day, []).append(x)
        for base in self._journal_dir_candidates():
            try:
                os.makedirs(base, exist_ok=True)
                if only_day and str(s.get("journal_files_dir") or "") == base:
                    days = [only_day] if only_day in by_day else []
                else:
                    days = sorted(by_day)
                for day in days:
                    path = os.path.join(base, f"{day}.md")
                    tmp = path + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        f.write(self._render_journal_day(day, by_day.get(day) or []))
                    os.replace(tmp, path)
                s["journal_files_dir"] = base
                s["journal_files_synced"] = True
                return base
            except Exception as exc:
                logger.warning(f"[fishlife] 手札文件写入失败，换下一个位置: {base} ({exc!r})")
        return ""

    def _append_journal(self, s, entry):
        s.setdefault("journal", []).append(entry)
        self._trim_journal(s)
        try:
            at = float(entry.get("at", 0) or 0)
            day = time.strftime("%Y-%m-%d", time.localtime(at)) if at > 0 else _today()
            self._sync_journal_files(s, only_day=day)
        except Exception as exc:
            logger.warning(f"[fishlife] 手札写文件失败: {exc!r}")

    def _archive_past_journals(self, s):
        """一天结束后旧手札只留在文件夹，从插件页面/state 里拿掉；当前天的留着。"""
        today = _today()
        # 过夜后先保留待补写那一天的整组手札，否则只剩补写的一篇覆盖旧文件。
        doing = s.get("doing") or {}
        waiting_day = ""
        if isinstance(doing, dict) and doing.get("journal") and doing.get("until"):
            waiting_day = time.strftime("%Y-%m-%d", time.localtime(float(doing["until"])))
        rows = [x for x in (s.get("journal") or []) if isinstance(x, dict)]
        keep, old = [], []
        for x in rows:
            try:
                at = float(x.get("at", 0) or 0)
                day = time.strftime("%Y-%m-%d", time.localtime(at)) if at > 0 else ""
            except (TypeError, ValueError, OSError):
                day = ""
            if day and day not in (today, waiting_day):
                old.append(x)
            else:
                keep.append(x)
        if not old:
            return
        if self._sync_journal_files(s):
            s["journal"] = keep

    def _initial_weight(self):
        try:
            w = float(self._conf("initial_weight", INITIAL_WEIGHT))
        except (TypeError, ValueError):
            w = INITIAL_WEIGHT
        return max(30.0, min(120.0, round(w, 2)))

    # ---------- 外卖自动送达 ----------
    def _order_key(self, o):
        return str(o.get("id") or f"{o.get('food', '')}:{o.get('eta', 0)}")

    def _schedule_delivery(self, order):
        if not order or order.get("done") or order.get("arrived"):
            return
        key = self._order_key(order)
        old = self._delivery_tasks.get(key)
        if old is not None and not old.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(
            self._deliver_after(float(order.get("eta", time.time())), key)
        )
        self._delivery_tasks[key] = task

        def _done(_t, k=key):
            self._delivery_tasks.pop(k, None)

        task.add_done_callback(_done)

    async def _deliver_after(self, eta, key):
        try:
            await asyncio.sleep(max(0.2, float(eta) - time.time() + 0.3))
            s = self.state
            self._tick(s)
            self._persist_state()
            logger.info(f"[fishlife] 页面外卖到点，已按时间推进（{key}）")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"[fishlife] 自动送达失败: {exc!r}")

    # ---------- 钱包 ----------
    def _ensure_wallet(self, s):
        """把余额拆成「她自己赚的」和「主人给的」，并保证加起来等于 coins。"""
        s.setdefault("owner_coins", int(self._conf("owner_coins", 1000) or 0))
        s.setdefault("fish_self", int(s.get("coins", 0) or 0))
        s.setdefault("fish_from_owner", 0)
        s.setdefault("ui_palette", "teal")
        s.setdefault("world_ad", {})
        s.setdefault("ui_background", "")
        s.setdefault("ui_bg_x", 50)
        s.setdefault("ui_bg_y", 50)
        s.setdefault("ui_bg_scale", 100)
        s.setdefault("ui_scheme", "auto")
        s.setdefault("ui_glass", "normal")
        s.setdefault("ui_glass_transparency", 42)
        s.setdefault("eat_speed", "auto")
        s.setdefault("cat_meals", [])
        s.setdefault("ledger", [])
        s.setdefault("joy", INITIAL_JOY)
        s.setdefault("joy_at", time.time())
        s.setdefault("play", None)
        s.setdefault("furniture", {})
        s.setdefault("furniture_pieces", None)
        s.setdefault("comfort", INITIAL_COMFORT)
        s.setdefault("broken_furniture", [])
        s.setdefault("flower", None)
        s.setdefault("flower_remind", "")
        s.setdefault("avatar", None)
        s.setdefault("gift_auto", None)
        s.setdefault("doing", None)
        s.setdefault("doing_done", None)
        s.setdefault("doing_early_ts", 0.0)
        # 她自己的位置状态（1.9.23）：和鱼之心共享，默认在家里。
        s.setdefault("self_location", {"kind": "家里", "quote": "", "at": 0.0})
        # 她自己的意愿（1.9.26）：想做的事 / 不想做、拒绝过的事
        s.setdefault("wishes", [])
        s.setdefault("refusals", [])
        s.setdefault("doing_note_sig", "")
        s.setdefault("play_note_sig", "")
        s.setdefault("recent_replies", [])
        s.setdefault("journal", [])
        if not s.get("journal_dir_migrated"):
            if self._migrate_old_journal_files(s):
                s["journal_dir_migrated"] = True
        if not s.get("journal_files_synced"):
            self._sync_journal_files(s)
        self._archive_past_journals(s)
        if not s.get("invalid_auto_journals_cleaned"):
            if self._cleanup_invalid_auto_journals(s):
                s["invalid_auto_journals_cleaned"] = True
            else:
                s["invalid_auto_journals_cleaned"] = True
        s.setdefault("plans", [])
        if not s.get("home_scene_migrated"):
            s["home_scene_migrated"] = True
            s["plans"] = [
                p for p in (s.get("plans") or [])
                if not (isinstance(p, dict) and p.get("auto")
                        and any(w in str(p.get("text") or "") for w in ("群里", "群聊", "群友")))
            ]
        # 1.9.39：自动日程改成“想做的事，不固定几点”；旧自动计划里的时间清掉，
        # 时间由她自己决定（手动加的计划本来就不带时间）。
        for _p in (s.get("plans") or []):
            if (
                isinstance(_p, dict)
                and _p.get("auto")
                and str(_p.get("date") or "") >= _today()
                and (
                    str(_p.get("start") or "").strip()
                    or str(_p.get("end") or "").strip()
                )
            ):
                _p["start"] = ""
                _p["end"] = ""
        s.setdefault("auto_life", {})
        s.setdefault("recent_by_chat", {})
        s.setdefault("coin_notices", [])
        s.setdefault("unfinished", [])
        # 1.9.1 之前页面给的今日钱没有到账提醒；升级后补一次（只补今天、只补一次）
        if not s.get("coin_notice_migrated"):
            s["coin_notice_migrated"] = True
            if not s.get("coin_notices"):
                _rows = []
                for _x in (s.get("ledger") or []):
                    if not isinstance(_x, dict):
                        continue
                    if (_x.get("dir") == "in" and _x.get("source") == "我给的"
                            and time.strftime("%Y-%m-%d", time.localtime(_x.get("at", 0) or 0)) == _today()):
                        _rows.append({
                            "at": float(_x.get("at", 0) or 0),
                            "amount": int(_x.get("amount", 0) or 0),
                            "note": str(_x.get("note") or "")[:60],
                        })
                s["coin_notices"] = _rows[-20:]
        s.setdefault("weight", self._initial_weight())
        # 还没运动过时允许在设置里调整「初始体重」
        if not s.get("workouts") and not s.get("weight_log"):
            s["weight"] = self._initial_weight()
        s.setdefault("workout", None)
        s.setdefault("workout_note_sig", "")
        s.setdefault("workouts", [])
        s.setdefault("weight_log", [])
        s.setdefault("weight_gain_at", 0.0)
        s.setdefault("weather", None)
        s.setdefault("last_talk", 0)
        s.setdefault("last_talk_text", "")
        self._ensure_toys(s)
        coins = max(0, int(s.get("coins", 0) or 0))
        from_owner = max(0, min(int(s.get("fish_from_owner", 0) or 0), coins))
        s["coins"] = coins
        s["fish_from_owner"] = from_owner
        s["fish_self"] = max(0, coins - from_owner)
        s["owner_coins"] = max(0, int(s.get("owner_coins", 0) or 0))
        if not isinstance(s.get("ledger"), list):
            s["ledger"] = []

    def _ledger(self, s, direction, amount, who, source, note=""):
        s.setdefault("ledger", [])
        s["ledger"].append({
            "at": time.time(),
            "dir": direction,
            "amount": int(amount),
            "who": who,
            "source": source,
            "note": str(note or "")[:80],
        })
        s["ledger"] = s["ledger"][-300:]

    def _add_fish(self, s, amount, origin="self", note="", who="小鱼"):
        amount = int(amount)
        if amount <= 0:
            return
        s["coins"] = int(s.get("coins", 0)) + amount
        if origin == "owner":
            s["fish_from_owner"] = int(s.get("fish_from_owner", 0)) + amount
            self._ledger(s, "in", amount, who or "主人", "我给的", note)
        else:
            s["fish_self"] = int(s.get("fish_self", 0)) + amount
            self._ledger(s, "in", amount, "小鱼", "自己赚的", note)

    def _spend_fish(self, s, amount, note=""):
        """先花她自己赚的，再花主人给的。

        返回 (实际扣掉的数, 两个桶各扣了多少)。退款时按这个拆分原样退回去，
        免得「算我请」以后她的钱全变成「主人给的」。
        """
        amount = max(0, min(int(amount), int(s.get("coins", 0))))
        if amount <= 0:
            return 0, {"self": 0, "from_owner": 0}
        take_self = min(amount, int(s.get("fish_self", 0)))
        s["fish_self"] = int(s.get("fish_self", 0)) - take_self
        rest = amount - take_self
        s["fish_from_owner"] = max(0, int(s.get("fish_from_owner", 0)) - rest)
        s["coins"] = int(s.get("coins", 0)) - amount
        self._ledger(s, "out", amount, "小鱼", "小鱼花的", note)
        return amount, {"self": take_self, "from_owner": rest}

    def _gift(self, s, amount, note="", notify=True):
        amount = int(amount)
        if amount <= 0:
            return False, "金额要大于 0。"
        if int(s.get("owner_coins", 0)) < amount:
            return False, f"主人钱包只有 {s.get('owner_coins', 0)} 币，不够给 {amount}。"
        s["owner_coins"] = int(s.get("owner_coins", 0)) - amount
        self._add_fish(s, amount, "owner", note or "主人给的", who="主人")
        if notify:
            s.setdefault("coin_notices", []).append({
                "at": time.time(), "amount": amount, "note": str(note or "")[:60],
            })
            s["coin_notices"] = s["coin_notices"][-20:]
        return True, ""

    def _coin_notice_line(self, s):
        """把还没告诉她的主人到账合并成一句，避免页面给钱/工具给钱后她不知道。"""
        rows = [x for x in (s.get("coin_notices") or []) if isinstance(x, dict)]
        if not rows:
            return ""
        s["coin_notices"] = []
        bits = []
        total = 0
        for x in rows:
            amt = int(x.get("amount", 0) or 0)
            if amt <= 0:
                continue
            total += amt
            note = str(x.get("note") or "").strip()
            label = "" if note in ("", "主人给的", "主人给的红包") else f"（{note}）"
            bits.append(f"{amt} 币{label}")
        if not bits:
            return ""
        return (f"主人给你发了钱：{'、'.join(bits)}，一共 {total} 币，已经到账，"
                f"现在{_money_feel(s.get('coins', 0))}；记得道谢，别再说没到账、没钱。")

    def _set_owner_wallet(self, s, amount):
        amount = max(0, min(999999999, int(amount)))
        s["owner_coins"] = amount
        self._ledger(s, "set", amount, "主人", "我自定义的", "设置主人钱包")
        return amount

    # ---------- 开心和玩具 ----------
    def _ensure_toys(self, s):
        """库存统一成 {名字: {"uses": 剩几次, "max": 一共几次}}，兼容旧的整数写法。"""
        raw = s.get("toys")
        if not isinstance(raw, dict):
            raw = {}
        out = {}
        for name, v in raw.items():
            if isinstance(v, dict):
                uses = max(0, int(v.get("uses", 0) or 0))
                mx = max(uses, int(v.get("max", uses) or uses))
            else:
                try:
                    uses = max(0, int(v))
                except (TypeError, ValueError):
                    uses = 0
                mx = uses
            out[str(name)] = {"uses": uses, "max": mx}
        s["toys"] = out

    def _joy_now(self, s):
        base = int(s.get("joy", INITIAL_JOY) or 0)
        since = float(s.get("joy_at", time.time()) or time.time())
        hours = max(0.0, (time.time() - since) / 3600.0)
        return max(0, min(100, round(base - hours * JOY_PER_HOUR)))

    def _toy_left(self, s, name):
        entry = (s.get("toys") or {}).get(name) or {}
        try:
            return max(0, int(entry.get("uses", 0) or 0))
        except (TypeError, ValueError):
            return 0

    def _start_play(self, s, toy, now=None):
        """开始玩一样玩具：扣一次次数，开心立刻涨，玩多久她自己说了算。

        返回 (玩了几次后剩多少, 这次涨了多少开心)；玩不了返回 None。
        """
        if self._work_busy(s):
            return None
        item = TOY_INDEX.get(toy) or next(
            (i for i in festival_toys() if i["name"] == toy), None)
        if not item:
            return None
        entry = s.setdefault("toys", {}).setdefault(toy, {"uses": 0, "max": 0})
        uses = int(entry.get("uses", 0) or 0)
        if uses <= 0:
            return None
        entry["uses"] = uses - 1
        now = time.time() if now is None else now
        gain = int(item["joy"])
        base = self._joy_now(s)
        s["joy"] = min(100, base + gain)
        s["joy_at"] = now
        s["play"] = {"toy": toy, "since": now, "gain": gain}
        return max(0, uses - 1), max(0, min(100, base + gain) - base)

    def _stop_play(self, s):
        """不玩了。玩多久是她自己的事，这里只把「正在玩」放掉。"""
        was = s.get("play")
        s["play"] = None
        return (was or {}).get("toy", "")

    def _buy_toy(self, s, toy, payer="fish"):
        item = TOY_INDEX.get(toy) or next(
            (i for i in festival_toys() if i["name"] == toy), None)
        if not item:
            return False, "店里没有这样玩具。"
        price = int(item["price"])
        if payer == "owner":
            if int(s.get("owner_coins", 0)) < price:
                return False, f"主人钱包只有 {s.get('owner_coins', 0)} 币，这样玩具要 {price}。"
            s["owner_coins"] = int(s.get("owner_coins", 0)) - price
            self._ledger(s, "out", price, "主人", "主人请的", f"玩具：{toy}")
        else:
            if int(s.get("coins", 0)) < price:
                return False, f"买不起：{toy} 要 {price} 币，{_money_feel(s.get('coins', 0))}。"
            self._spend_fish(s, price, f"玩具：{toy}")
        entry = s.setdefault("toys", {}).setdefault(toy, {"uses": 0, "max": 0})
        add = max(1, int(item["uses"]))
        entry["uses"] = int(entry.get("uses", 0) or 0) + add
        entry["max"] = int(entry.get("max", 0) or 0) + add
        return True, ""

    # ---------- 种花 / 头像 ----------
    def _flower_now(self, s):
        """把花的进度算出来：浇了几次、现在什么阶段、今天还能不能浇。"""
        f = s.get("flower")
        if not isinstance(f, dict) or not f.get("type"):
            return None
        spec = lookup_flower(f.get("type")) or FLOWERS[0]
        waters = [w for w in (f.get("waters") or []) if isinstance(w, str)]
        need = max(1, int(spec["days"]))
        done = min(len(waters), need)
        stage = min(len(FLOWER_STAGES) - 1,
                    int(done * (len(FLOWER_STAGES) - 1) / need))
        if done >= need:
            stage = len(FLOWER_STAGES) - 1
        today = _today()
        return {
            "type": spec["name"],
            "price": int(spec.get("price", 0) or 0),
            "petal": spec["petal"],
            "core": spec["core"],
            "leaf": spec["leaf"],
            "waters": len(waters),
            "need": need,
            "stage": stage,
            "stage_name": FLOWER_STAGES[stage],
            "watered_today": today in waters,
            "bloomed": done >= need,
            "planted_at": float(f.get("planted_at", 0) or 0),
            "last_water": waters[-1] if waters else "",
            "days_left": max(0, need - len(waters)),
        }

    def _plant_flower(self, s, name):
        """种一盆：花种从她自己兜里买。返回 (种上没有, 说明, 花的规格)。"""
        spec = lookup_flower(name) or FLOWERS[0]
        price = int(spec.get("price", 0) or 0)
        if int(s.get("coins", 0)) < price:
            return False, f"买不起{spec['name']}的种子：要 {price} 币，{_money_feel(s.get('coins', 0))}。", spec
        if price:
            self._spend_fish(s, price, f"花种：{spec['name']}")
        s["flower"] = {"type": spec["name"], "planted_at": time.time(),
                       "waters": [], "bloomed_at": 0, "price": price}
        return True, f"种下了{spec['name']}（种子 {price} 币）。", spec

    def _water_flower(self, s):
        """浇一次水，一天只算一次。返回 (浇上没有, 说明, 花的状态)。"""
        info = self._flower_now(s)
        if not info:
            return False, "还没种花，先种一盆吧。", None
        if info["bloomed"]:
            return False, f"{info['type']}已经开了，不用再浇了。", info
        if info["watered_today"]:
            return False, f"今天已经浇过{info['type']}了，明天再来。", info
        f = s.setdefault("flower", {})
        waters = f.setdefault("waters", [])
        waters.append(_today())
        f["waters"] = waters[-60:]
        info = self._flower_now(s)
        if info["bloomed"] and not f.get("bloomed_at"):
            f["bloomed_at"] = time.time()
            s["joy"] = min(100, self._joy_now(s) + 12)
            s["joy_at"] = time.time()
            return True, f"{info['type']}开了！开心 +12。", info
        return True, f"浇好了，{info['type']}现在{info['stage_name']}（{info['waters']}/{info['need']}）。", info

    def _avatar_now(self, s):
        raw = s.get("avatar") if isinstance(s.get("avatar"), dict) else {}
        av = dict(AVATAR_DEFAULTS)
        for k, v in raw.items():
            if k in AVATAR_RANGES:
                try:
                    av[k] = max(0, min(AVATAR_RANGES[k] - 1, int(v)))
                except (TypeError, ValueError):
                    pass
            elif k in ("hair_color", "cloth", "skin"):
                av[k] = _safe_color(v, AVATAR_DEFAULTS[k])
        return av

    # ---------- 家具 / 舒服值 ----------
    @staticmethod
    def _furniture_item(name):
        return FURNITURE_INDEX.get(name) or next(
            (f for f in festival_furniture() if f["name"] == name), None)

    @staticmethod
    def _furniture_life_hours(name):
        """这件家具能用多久（小时）：便宜的坏得快，贵的耐用。"""
        item = FishLife._furniture_item(name)
        price = int(item["price"]) if item else 10
        days = FURNITURE_LIFE_DAYS_BASE + price * FURNITURE_LIFE_DAYS_RATE
        return round(days * 24, 1)

    def _ensure_furniture(self, s):
        """把旧的「名字→件数」迁成一件一条的家具记录（带耐用度）。"""
        if not isinstance(s.get("furniture_pieces"), list):
            pieces = []
            now = time.time()
            for name, cnt in (s.get("furniture") or {}).items():
                try:
                    n = int(cnt)
                except (TypeError, ValueError):
                    n = 0
                life = self._furniture_life_hours(str(name))
                for _ in range(max(0, n)):
                    pieces.append({"name": str(name), "left": life, "max": life, "at": now})
            s["furniture_pieces"] = pieces
        s.setdefault("broken_furniture", [])

    def _remove_furniture_piece(self, s, name):
        """拿掉一件家具（卖掉、换掉），返回被拿掉的那件。"""
        self._ensure_furniture(s)
        pieces = s.get("furniture_pieces") or []
        cands = [p for p in pieces if p.get("name") == name]
        if not cands:
            return None
        worst = min(cands, key=lambda p: float(p.get("left", 0) or 0))
        pieces.remove(worst)
        return worst

    def _add_furniture_piece(self, s, name):
        self._ensure_furniture(s)
        life = self._furniture_life_hours(name)
        piece = {"name": name, "left": life, "max": life, "at": time.time()}
        s.setdefault("furniture_pieces", []).append(piece)
        return piece

    def _refresh_furniture(self, s, now=None):
        """按时间磨家具：磨到 0 就坏，坏一件舒服值掉一件。返回这一轮坏掉的。"""
        now = time.time() if now is None else now
        self._ensure_furniture(s)
        broken = []
        keep = []
        for p in s.get("furniture_pieces") or []:
            if not isinstance(p, dict):
                continue
            name = str(p.get("name") or "")
            item = self._furniture_item(name)
            if not item:
                continue
            maxh = float(p.get("max") or self._furniture_life_hours(name) or 1)
            left = float(p.get("left", maxh) or 0)
            at = float(p.get("at", now) or now)
            if now > at:
                left -= (now - at) / 3600.0
            left = max(0.0, left)
            p["left"] = left
            p["max"] = maxh
            p["at"] = now
            if left <= 0:
                broken.append(name)
                continue
            keep.append(p)
        s["furniture_pieces"] = keep

        counts = {}
        comfort = 0.0
        for p in keep:
            name = p["name"]
            item = self._furniture_item(name)
            if not item:
                continue
            counts[name] = counts.get(name, 0) + 1
            frac = max(0.0, min(1.0, float(p["left"]) / max(1.0, float(p["max"]))))
            comfort += int(item["comfort"]) * frac
        s["furniture"] = counts
        s["comfort"] = min(100, int(round(comfort)))
        if broken:
            recent = [x for x in (s.get("broken_furniture") or [])
                      if isinstance(x, dict) and now - float(x.get("at", 0) or 0) <= 86400]
            for name in broken:
                recent.append({"name": name, "at": now})
            s["broken_furniture"] = recent[-30:]
        return broken

    def _comfort_now(self, s):
        """舒服值 = 屋里每件家具的舒服值 × 它还剩多少耐用；坏一件就少一件。"""
        self._refresh_furniture(s)
        return max(0, min(100, int(s.get("comfort", INITIAL_COMFORT) or 0)))

    def _sell_furniture(self, s, name):
        """不喜欢了卖掉一件：按六折退钱，舒服值跟着减掉那件。"""
        item = self._furniture_item(name)
        if not item:
            return False, "没有这件家具。", 0
        if not self._remove_furniture_piece(s, name):
            return False, f"手上没有{name}。", 0
        back = resale_price(name)
        self._add_fish(s, back, "self", f"卖{name}")
        after = self._comfort_now(s)
        room = s.get("furniture") or {}
        if not room.get(name):
            (s.get("placement") or {}).pop(name, None)
        return True, f"把{name}卖了，退回 {back} 币，屋里少了点舒服（{_comfort_feel(after)}）。", back

    def _swap_furniture(self, s, old, new):
        """置换：旧家具六折抵给店里，补差价换新的；不够就说差多少。"""
        self._ensure_furniture(s)
        a = self._furniture_item(old)
        b = self._furniture_item(new)
        if not a or not b:
            return False, "店里没有这件家具。", 0
        if not any(p.get("name") == old for p in (s.get("furniture_pieces") or [])):
            return False, f"手上没有{old}，换不了。", 0
        credit = resale_price(old)
        need = max(0, int(b["price"]) - credit)
        if int(s.get("coins", 0)) < need:
            return False, (f"换{b['name']}要补 {need} 币（{old}抵 {credit}），"
                           f"{_money_feel(s.get('coins', 0))}。"), need
        self._remove_furniture_piece(s, old)
        price = int(b["price"])
        if price > credit:
            self._spend_fish(s, price - credit, f"家具补差：{new}")
        elif credit > price:
            self._add_fish(s, credit - price, "self", f"家具置换退差：{new}")
        self._add_furniture_piece(s, new)
        after = self._comfort_now(s)
        tail = f"补了 {price - credit} 币" if price > credit else f"还多退 {credit - price} 币"
        return True, (f"把{old}换成{new}了（{old}抵 {credit}，{tail}），"
                      f"{_comfort_feel(after)}。"), price

    def _buy_furniture(self, s, name, where=""):
        """买一件家具：从她自己的币里扣，舒服值按这件家具的耐用度算。

        买完放哪儿、怎么摆，是她自己的事，插件只管记「有这件」；
        她愿意说位置就顺手记下来，不说也不催。
        """
        item = self._furniture_item(name)
        if not item:
            return False, "店里没有这件家具。", None
        price = int(item["price"])
        if int(s.get("coins", 0)) < price:
            return False, f"买不起：{name} 要 {price} 币，{_money_feel(s.get('coins', 0))}。", item
        self._spend_fish(s, price, f"家具：{name}")
        self._add_furniture_piece(s, name)
        note = str(where or "").strip()[:40]
        if note:
            s.setdefault("placement", {})[name] = note
        after = self._comfort_now(s)
        life_days = round(self._furniture_life_hours(name) / 24.0, 1)
        tail = f"，她自己摆在了{note}" if note else "，放哪儿她说了算"
        return (True,
                f"买到了{name}（{price} 币），摆好了，{_comfort_feel(after)}，"
                f"大约能用 {life_days} 天{tail}。", item)

    # ---------- 主人多久没说话了 ----------
    def _idle_now(self, s):
        last = float(s.get("last_talk", 0) or 0)
        if last <= 0:
            return {"minutes": 0, "text": "", "level": 0}
        title = self._owner_title()
        mins = max(0, int((time.time() - last) / 60))
        if mins < 2:
            return {"minutes": mins, "text": "", "level": 0}
        if mins < 8:
            return {
                "minutes": mins,
                "text": f"{title}上一条消息是约 {mins} 分钟前发的；中间过了约 {mins} 分钟，别把刚才的事当成现在才发生。",
                "level": 1,
            }
        if mins < 25:
            text = f"{title}刚才有一会儿没说话。"
            level = 1
        elif mins < 50:
            text = f"{title}刚才隔了半个多小时才说话。"
            level = 2
        elif mins < 70:
            text = f"{title}刚才隔了快一个小时才说话。"
            level = 3
        elif mins < 130:
            text = f"{title}刚才隔了一个多小时才说话。"
            level = 4
        elif mins < 240:
            text = f"{title}刚才隔了两个多小时才说话。"
            level = 5
        elif mins < 420:
            text = f"{title}刚才隔了好几个小时才说话。"
            level = 6
        else:
            text = f"{title}刚才隔了大半天才说话。"
            level = 7
        return {"minutes": mins, "text": text, "level": level}

    def _touch_talk(self, s, text: str):
        """主人一说话就记一下；同一条消息重复进入不刷新。"""
        if not text:
            return
        now = time.time()
        if s.get("last_talk_text") == text and now - float(s.get("last_talk", 0) or 0) < 120:
            return
        s["last_talk"] = now
        s["last_talk_text"] = text[:120]
        s["idle_noted_level"] = 0
        s["idle_noted_at"] = 0

    # ---------- 时间 ----------
    def _clock_text(self) -> str:
        """现在几点：日期、星期、时间。饭点不预测，吃不吃她自己定。"""
        lt = time.localtime()
        week = "一二三四五六日"[lt.tm_wday]
        return (f"现在是 {lt.tm_year}年{lt.tm_mon}月{lt.tm_mday}日 星期{week} "
                f"{time.strftime('%H:%M', lt)}")

    @staticmethod
    def _day_part(hour: int) -> str:
        if 5 <= hour < 11:
            return "早上"
        if 11 <= hour < 13:
            return "中午"
        if 13 <= hour < 16:
            return "下午"
        if 16 <= hour < 19:
            return "傍晚"
        if 19 <= hour < 23:
            return "晚上"
        return "深夜"

    def _where_kind(self, s) -> str:
        """她现在在哪里：家里 / 外面。优先用聊过并记下的位置，没记过再看正在做的事。"""
        if active_job(s):
            return "外面"
        sl = s.get("self_location") if isinstance(s.get("self_location"), dict) else {}
        kind = str(sl.get("kind") or "").strip()
        if kind == "外面":
            at = float(sl.get("at", 0.0) or 0.0)
            if at > 0.0 and time.time() - at > 6 * 3600:
                return "家里"
            return kind
        if kind == "家里":
            return kind
        doing = s.get("doing")
        if isinstance(doing, dict):
            what = str(doing.get("what") or "")
            if re.search(r"出门|出去|在下楼|下楼|在路上|路上|走路|路边|逛街|超市|公园|水果摊|菜场|散步|买东西|取快递|上班|上学", what):
                return "外面"
        return "家里"

    def _set_location(self, s, kind: str, quote: str = "", now=None) -> bool:
        kind = "外面" if kind == "外面" else "家里"
        sl = s.get("self_location")
        if not isinstance(sl, dict):
            sl = {"kind": "家里", "quote": "", "at": 0.0}
            s["self_location"] = sl
        old = str(sl.get("kind") or "家里")
        sl["kind"] = kind
        if quote:
            sl["quote"] = str(quote)[:80]
        if kind == "家里":
            self._clear_home_refusal(s)
        if old != kind:
            sl["at"] = time.time() if now is None else float(now)
            return True
        if quote:
            # 她再次明确说「还在外面 / 在家」时刷新时间，
            # 否则 6 小时过期判断会把刚刚亲口说的位置又当成过期。
            sl["at"] = time.time() if now is None else float(now)
        return False

    def _note_location_from_text(self, s, text: str, now=None) -> bool:
        """从她的话里记位置；已说在家时，不因为一句没头没脑的「还在水果摊」就改口。"""
        if self._work_busy(s) or (s.get('doing') or {}).get('movie'):
            return False
        t = self._self_location_text(text)
        if not t:
            return False
        if self._home_refusal_text(t):
            return False
        if re.search(
            r"还没(?:到家|回家|回去|回)|没(?:有)?(?:到家|回家)|"
            r"(?:快|快要|马上|就要|还得)到家|"
            r"(?:就|马上|一会儿|等会|待会|晚点|回头)回(?:家|去)|"
            r"不(?:在家|在家里)|没(?:有)?(?:在家|在家里)",
            t,
        ):
            return self._set_location(s, "外面", t, now)
        _future_home = re.search(
            r"(?:等会|等会儿|待会|待会儿|一会儿|晚点|回头|过会|稍后|还没|没)"
            r"[^，。！？!?；;\n]{0,6}?(?:回屋|进屋|回房|进房|回家|回去)",
            t,
        )
        if not _future_home and re.search(
            r"到家了|到家|回家(?:了|啦)|回到(?:家|来)|进门了|正换鞋|换鞋呢|在家|"
            r"回屋(?:了|啦)?|进屋(?:了|啦)?|回房间(?:了|啦)?|进房间(?:了|啦)?|"
            r"回卧室(?:了|啦)?|进卧室(?:了|啦)?|回屋里|进屋里|回到屋里",
            t,
        ):
            return self._set_location(s, "家里", t, now)
        # 被窝、床上、赖床这些也是在家；不认出来会出现「人在被窝里、插件还以为在外面」。
        if not re.search(r"(?:你|他|她)(?:的)?(?:被窝|床上|床里|卧室|房间|沙发)", t) and re.search(
            r"(?:我|俺)?(?:还|正|就|刚|已经)?(?:在|躺|窝|趴|赖|缩)(?:在|进|到)?"
            r"(?:被窝|床上|床里|被子|卧室|屋里|房间|客厅|沙发)|"
            r"赖(?:床|被窝)|还没(?:起|起床)|没起床|刚(?:醒|睡醒)|在被窝",
            t,
        ):
            return self._set_location(s, "家里", t, now)
        if re.search(r"(?<!没)(?<!不)(?:出门|出去|下楼|去散步|去买|去拿|去超市|去公园|去水果摊|去菜场|去取快递)|还在外面|在外面|(?:^|，|我|我还|我正)在路上|正往回走", t):
            return self._set_location(s, "外面", t, now)
        # 没有明确“出门”却忽然说在水果摊/还没挑：若已经在家里，不改位置，避免前后矛盾。
        if re.search(r"水果摊|橘子摊|摊上|还没挑|还在挑", t):
            if self._where_kind(s) == "家里":
                return False
            return self._set_location(s, "外面", t, now)
        return False

    @staticmethod
    def _clear_home_refusal(s):
        s.pop('home_refusal', None)
        if s.get('refusals'):
            s['refusals'] = [x for x in s['refusals'] if not (isinstance(x, dict) and re.fullmatch(
                r'(?:现在|马上|立刻)?(?:回屋|进屋|回家|回去|回房间?|进房间?)', str(x.get('what') or '')))]

    @staticmethod
    def _home_refusal_text(text: str) -> bool:
        """她明确不想回屋/还想在外面待会儿。"""
        t = re.sub(r"\s+", "", str(text or ""))
        return bool(re.search(
            r"(?:还?不想|先不|暂时不|不想)(?:回屋|进屋|回房|进房|进房间|回家|回去|进去)|"
            r"不(?:回屋|进屋|回房|进房|进房间|回家|回去|进去)|"
            r"(?:还?想|想再|再)(?:在外面|呆在外面|待在外面|待在外头)(?:待|多待|坐|听|写|看)?|"
            r"(?:再|多)(?:待|呆|坐|站|吹|听|写)[^，。！？]{0,10}(?:回屋|进屋|回房|进房|回家|回去|进去)|"
            r"(?:等会|等会儿|待会|待会儿|一会儿|晚点|回头)[^，。！？!?；;\n]{0,6}?"
            r"(?:回屋|进屋|回房|进房|回家|回去|进去)",
            t,
        ))

    def _note_home_refusal(self, s, text: str, now=None) -> bool:
        """她在外面拒绝回屋时记一下，不改位置；真回屋会自动清掉。"""
        if self._where_kind(s) != "外面":
            return False
        if not self._home_refusal_text(self._self_location_text(text)):
            return False
        s["home_refusal"] = {
            "at": time.time() if now is None else float(now),
            "quote": str(text or "")[:80],
        }
        return True

    @staticmethod
    def _self_location_text(text: str) -> str:
        """只留她自己的位置陈述，跳掉「你到家了吗 / 你快回家吧」这种对主人说的问句。"""
        chunks = re.findall(r"[^。！!？?；;\n，,]+[?？]?", str(text or ""))
        keep = []
        for c in chunks:
            c = re.sub(r'\s+', '', c)
            if not c or c.endswith(('?', '？')) or re.search(r'^(?:你|他|她)(?!.*[我俺])', c):
                continue
            c = re.sub(
                r"(?:你|他|她)(?:们)?(?:赶紧|赶快|快点|早点|快些|要|快|先|已经|刚|现在|还|也|这就|就|马上|是不是)?"
                r"(?:回(?:家|去|屋|房|房间)|进(?:屋|房|房间)|到家|回家|出门|出去|下楼|在(?:家|外面|路上|哪))",
                "",
                c,
            ).strip()
            if not c:
                continue
            if re.search(r"(?:到家|回家|回屋|进屋|回房间?|进房间?|出门|在外面|在家|在路上)(?:了|啦)?(?:没有|没|吗|么)", c):
                continue
            keep.append(c)
        return "，".join(keep)

    def _life_now_text(self, s, now=None) -> str:
        """每轮都给的底：现在几点、她在哪、正在做什么。让她自己知道，不靠临场瞎编。"""
        now = time.time() if now is None else float(now)
        lt = time.localtime(now)
        hour = lt.tm_hour
        week = "一二三四五六日"[lt.tm_wday]
        clock_now = (
            f"现在是 {lt.tm_year}年{lt.tm_mon}月{lt.tm_mday}日 星期{week} "
            f"{time.strftime('%H:%M', lt)}"
        )
        if self._work_busy(s):
            return '【此刻】' + clock_now + '；' + self._work_line(s, now) + '想提前下班或取消预约用 life_work。'
        where = self._where_kind(s)
        parts = [
            "【此刻】" + clock_now + f"（{self._day_part(hour)}）；你所在：{where}。"
        ]
        doing = s.get("doing")
        play = s.get("play")
        wk = s.get("workout")
        if isinstance(doing, dict) and doing.get("what"):
            # 正在做的详细状态由 lines 里的【状态】条统一给，这里不重复。
            pass
        elif isinstance(play, dict) and play.get("toy"):
            begin = time.strftime("%H:%M", time.localtime(float(play.get("since", now) or now)))
            parts.append(f"你正在玩：{play.get('toy')}（{begin} 开始）。")
        elif isinstance(wk, dict) and wk.get("kind"):
            left = max(1, round((float(wk.get("until", now) or now) - now) / 60))
            parts.append(f"你正在运动：{wk.get('kind')}（还剩约 {left} 分钟）。")
        else:
            parts.append("你手头现在没有正在做的特别事。")
        if where == "外面":
            try:
                title = self._owner_title()
            except Exception:
                title = "主人"
            parts.append(
                f"【位置视角】提示词里的「你」是你自己（小鱼）。现在在外面的是你，不是{title}；"
                f"{title}从屋里来找你是{title}「出来」，你自己回屋才是「进去」。"
                "别把谁在里、谁在外说反。"
                "回不回屋、什么时候回由你自己决定，可以拒绝或改主意。区分打算和已做的事，不用反复报位置。"
            )
            _ref = s.get("home_refusal")
            if (
                isinstance(_ref, dict)
                and now - float(_ref.get("at", 0.0) or 0.0) <= 2 * 3600
            ):
                _q = str(_ref.get("quote") or "").strip()[:40]
                parts.append(
                    "【不想回】你刚才说过还想在外面待一会儿"
                    + (f"（「{_q}」）" if _q else "")
                    + "；主人催你回屋也不用马上回，除非你自己改主意。"
                )
        parts.append("（仅背景状态，不替你回复。）")
        return " ".join(parts)

    # ---------- 天气 ----------
    def _weather_live_enabled(self):
        v = self._conf("live_weather_enabled", False)
        if isinstance(v, str):
            return v.strip().lower() in ("1", "true", "yes", "on", "开")
        return bool(v)

    def _weather_live_cfg(self):
        city = str(self._conf("weather_city", "") or "").strip()
        lat = str(self._conf("weather_lat", "") or "").strip()
        lon = str(self._conf("weather_lon", "") or "").strip()
        return city, lat, lon

    def _fetch_open_meteo_sync(self, city, lat, lon, timeout=5):
        """同步请求 Open-Meteo（免费免 key）：先按城市查经纬度，再取今天的天气。"""
        import json as _json
        import urllib.parse
        import urllib.request
        headers = {"User-Agent": "astrbot-plugin-fishlife/1.0"}
        place = str(city or "").strip()
        if lat is None or lon is None:
            q = urllib.parse.urlencode({
                "name": place, "count": 1, "language": "zh", "format": "json",
            })
            req = urllib.request.Request(OPEN_METEO_GEO + "?" + q, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                geo = _json.loads(resp.read().decode("utf-8"))
            rows = geo.get("results") or []
            if not rows:
                return None
            lat = rows[0].get("latitude")
            lon = rows[0].get("longitude")
            place = rows[0].get("name") or place
        q = urllib.parse.urlencode({
            "latitude": lat, "longitude": lon,
            "current": "temperature_2m,weather_code",
            "daily": "temperature_2m_max,temperature_2m_min",
            "timezone": "Asia/Shanghai", "forecast_days": 1,
        })
        req = urllib.request.Request(OPEN_METEO_FORECAST + "?" + q, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = _json.loads(resp.read().decode("utf-8"))
        cur = data.get("current") or {}
        daily = data.get("daily") or {}
        highs = daily.get("temperature_2m_max") or []
        lows = daily.get("temperature_2m_min") or []
        now_t = cur.get("temperature_2m")
        if now_t is None:
            return None
        high = highs[0] if highs else now_t
        low = lows[0] if lows else now_t
        kind, icon = _open_meteo_kind(cur.get("weather_code", 0))
        return {
            "lat": lat, "lon": lon, "place": place,
            "kind": kind, "icon": icon,
            "low": int(round(float(low))), "high": int(round(float(high))),
            "now": int(round(float(now_t))),
            "source": "live", "fetched": time.time(),
        }

    async def _refresh_live_weather(self, s, force=False):
        """打开实时天气并填了城市/经纬度时，拉一次今天的实时天气；失败就安静退回虚拟天气。"""
        if not self._weather_live_enabled():
            return None
        city, lat_s, lon_s = self._weather_live_cfg()
        if not city and not (lat_s and lon_s):
            return None
        cfg_key = city or f"{lat_s},{lon_s}"
        now_ts = time.time()
        live = s.get("live_weather") if isinstance(s.get("live_weather"), dict) else {}
        if (not force and live.get("date") == _today()
                and live.get("place_cfg") == cfg_key
                and now_ts - float(live.get("fetched", 0) or 0) < LIVE_WEATHER_TTL):
            return live
        fail = s.get("live_weather_fail") if isinstance(s.get("live_weather_fail"), dict) else {}
        if (not force and fail.get("cfg") == cfg_key
                and now_ts - float(fail.get("at", 0) or 0) < LIVE_WEATHER_FAIL_TTL):
            return (live if live.get("date") == _today()
                    and live.get("place_cfg") == cfg_key else None)
        lat = lon = None
        if lat_s and lon_s:
            try:
                lat, lon = float(lat_s), float(lon_s)
            except (TypeError, ValueError):
                lat = lon = None
        # 同一个城市配置上次已经拿到经纬度时直接复用，少一次地理编码请求；地理编码临时失败也不影响
        elif live.get("place_cfg") == cfg_key and live.get("lat") is not None and live.get("lon") is not None:
            lat, lon = live.get("lat"), live.get("lon")
        try:
            timeout = max(2, min(20, int(self._conf("weather_timeout", 8) or 8)))
        except (TypeError, ValueError):
            timeout = 8
        try:
            loop = asyncio.get_running_loop()
            res = await asyncio.wait_for(
                loop.run_in_executor(
                    None, self._fetch_open_meteo_sync, city, lat, lon, timeout
                ),
                timeout=timeout + 2,
            )
        except Exception as exc:
            logger.warning(f"[fishlife] 实时天气请求失败，先用虚拟天气: {exc!r}")
            s["live_weather_fail"] = {"cfg": cfg_key, "at": now_ts}
            res = None
        if not res:
            s["live_weather_fail"] = {"cfg": cfg_key, "at": now_ts}
            return (live if live.get("date") == _today()
                    and live.get("place_cfg") == cfg_key else None)
        res.update({"date": _today(), "season": season_of(_today()), "place_cfg": cfg_key})
        s["live_weather"] = res
        s["live_weather_fail"] = {}
        return res

    def _weather_now(self, s):
        day = _today()
        city, lat_s, lon_s = self._weather_live_cfg()
        live_off = not self._weather_live_enabled() or not (city or (lat_s and lon_s))
        live = s.get("live_weather")
        cfg_key = city or f"{lat_s},{lon_s}"
        fail = s.get("live_weather_fail") if isinstance(s.get("live_weather_fail"), dict) else {}
        fail_at = float(fail.get("at", 0) or 0) if fail.get("cfg") == cfg_key else 0.0
        if (not live_off and isinstance(live, dict)
                and live.get("date") == day and live.get("source") == "live"
                and live.get("place_cfg") == cfg_key):
            w = dict(live)
            w["month"] = int(day[5:7])
            w["day"] = int(day[8:10])
            w["live_enabled"] = True
            w["live_failed"] = bool(fail_at and fail_at > float(w.get("fetched", 0) or 0))
            return w
        w = s.get("weather")
        if not isinstance(w, dict) or w.get("date") != day:
            w = make_weather(day)
            s["weather"] = w
        w = dict(w)
        w["now"] = now_temp(w)
        w["month"] = int(day[5:7])
        w["day"] = int(day[8:10])
        w["source"] = w.get("source", "generated")
        w["place"] = w.get("place", "")
        w["live_enabled"] = self._weather_live_enabled()
        w["live_failed"] = bool(self._weather_live_enabled() and fail)
        return w

    # ---------- 结算 ----------
    def _satiety_now(self, s):
        hours = max(0.0, (time.time() - s["satiety_at"]) / 3600.0)
        return max(0, min(100, round(s["satiety"] - hours * HUNGER_PER_HOUR)))

    def _sync_wallet(self):
        """玩具店会直接改 state.json 里的币和库存；这边保存前先认一下盘上最新的数。"""
        try:
            st = os.stat(STATE_FILE)
        except OSError:
            return
        if getattr(self, "_mtime", None) == st.st_mtime:
            return
        data = _load()
        if not isinstance(data, dict):
            return
        self._mtime = st.st_mtime
        s = self.state
        for key in (
            "coins", "toys", "orders", "meals", "cat_meals", "earn", "quiz",
            "satiety", "satiety_at", "last_allowance",
            "owner_coins", "fish_self", "fish_from_owner", "ledger", "ui_palette", "ui_background", "ui_bg_x", "ui_bg_y", "ui_bg_scale", "ui_scheme", "ui_glass", "ui_glass_transparency", "eat_speed",
            "joy", "joy_at", "play",
        ):
            if key in data:
                s[key] = data[key]
        self._ensure_wallet(s)
        for o in s.get("orders", []):
            if not o.get("done"):
                self._schedule_delivery(o)

    def _persist_state(self) -> bool:
        # 手札/账本变大后，页面每 10 秒会来要一次数据；没变化就别反复写盘。
        try:
            snapshot = json.dumps(self.state, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        except Exception:
            snapshot = None
        if (snapshot is not None and getattr(self, "_last_state_snapshot", None) == snapshot
                and os.path.exists(STATE_FILE)):
            return True
        ok = _save(self.state)
        self._last_state_snapshot = snapshot if ok else None
        try:
            self._mtime = os.stat(STATE_FILE).st_mtime
        except OSError:
            self._mtime = None
        return bool(ok)

    def _daily_allowance(self):
        v = self._conf("daily_allowance", DAILY_ALLOWANCE)
        if v is None:
            return DAILY_ALLOWANCE
        try:
            return max(0, int(v))
        except (TypeError, ValueError):
            return DAILY_ALLOWANCE

    def _owner_auto_income_enabled(self):
        v = self._conf("owner_auto_income_enabled", False)
        if isinstance(v, str):
            return v.strip().lower() not in ("0", "false", "no", "off", "关", "停")
        return bool(v)

    def _owner_auto_income_settle(self, s, now=None):
        """我的钱包按天/按星期自动加钱；返回本次实际增加的金额。"""
        if not self._owner_auto_income_enabled():
            return 0
        try:
            amount = max(0, min(100000, int(float(self._conf("owner_auto_income_amount", 100)))))
        except (TypeError, ValueError):
            amount = 100
        if amount <= 0:
            return 0
        period = str(self._conf("owner_auto_income_period", "day") or "day").strip().lower()
        now = time.time() if now is None else float(now)
        if period in ("week", "weekly", "每星期", "每周", "星期"):
            key = "week:" + time.strftime("%G-W%V", time.localtime(now))
        else:
            key = "day:" + time.strftime("%Y-%m-%d", time.localtime(now))
        if str(s.get("owner_auto_income_key") or "") == key:
            return 0
        s["owner_coins"] = max(0, int(s.get("owner_coins", 0) or 0)) + amount
        s["owner_auto_income_key"] = key
        s["owner_auto_income_last_at"] = now
        s["owner_auto_income_last_amount"] = amount
        return amount

    def _advance_eating(self, s, now=None):
        """边吃边加饱腹：按已经吃掉的进度一点点加，吃完再把零头补齐。

        返回这一轮真正吃完的订单。
        """
        now = time.time() if now is None else now
        done = []
        for o in s.get("orders", []):
            if o.get("done") or not o.get("eating"):
                continue
            start = float(o.get("eat_started") or now)
            ready = float(o.get("eat_ready") or now)
            total = max(0, int(o.get("gain", 0)))
            applied = max(0.0, float(o.get("eat_applied", 0) or 0))
            span = max(1.0, ready - start)
            ratio = 1.0 if now >= ready else max(0.0, min(1.0, (now - start) / span))
            add = int(total * ratio - applied)
            if add > 0:
                base = self._satiety_now(s)
                s["satiety"] = min(100, base + add)
                s["satiety_at"] = now
                o["eat_applied"] = applied + add

            if now >= ready:
                left = int(total - float(o.get("eat_applied", 0) or 0))
                if left > 0:
                    base = self._satiety_now(s)
                    s["satiety"] = min(100, base + left)
                    s["satiety_at"] = now
                o["eat_applied"] = total
                _meal = {
                    "food": o.get("food", ""),
                    "price": int(o.get("price", 0)),
                    "at": min(now, float(o.get("eat_ready") or now)),
                    "paid_by": o.get("paid_by", "fish"),
                    "brought": bool(o.get("brought")),
                    "spent": o.get("spent") or {},
                }
                if o.get("brought"):
                    _meal["gift_at"] = float(o.get("at", 0) or 0)
                if o.get("ordered_after"):
                    _meal["ordered_after"] = str(o.get("ordered_after") or "")[:100]
                s.setdefault("meals", []).append(_meal)
                s["meals"] = s["meals"][-300:]
                o["done"] = True
                done.append(o)
        if done:
            s["orders"] = [o for o in s["orders"] if not o.get("done")]
        return done

    def _refund_one(self, s, rec):
        """把一条已经付过的单子改成主人付：钱回到原来的桶里，账单也对上。"""
        price = int(rec.get("price", 0) or 0)
        if price <= 0:
            return False, 0, "这单没记价格，补不了。"
        if int(s.get("owner_coins", 0)) < price:
            return False, price, f"主人钱包只有 {s.get('owner_coins', 0)} 币，不够补这单的 {price}。"
        spent = rec.get("spent") if isinstance(rec.get("spent"), dict) else {}
        back_self = max(0, int(spent.get("self", 0) or 0))
        back_owner = max(0, int(spent.get("from_owner", 0) or 0))
        if back_self + back_owner <= 0:      # 旧数据没记拆分：她先花自己的，就按自己的退
            back_self = price
        s["owner_coins"] = int(s.get("owner_coins", 0)) - price
        s["coins"] = int(s.get("coins", 0)) + back_self + back_owner
        s["fish_self"] = int(s.get("fish_self", 0)) + back_self
        s["fish_from_owner"] = int(s.get("fish_from_owner", 0)) + back_owner
        self._refund_ledger(s, price, str(rec.get("food", "") or ""))
        rec["paid_by"] = "owner"
        return True, price, ""

    def _refund_ledger(self, s, price: int, food: str):
        """原来那笔「小鱼花的」改记成主人请的，再补一笔她收到的，收支统计不会虚高。"""
        replaced = False
        for x in reversed(s.get("ledger", [])):
            if not isinstance(x, dict):
                continue
            if (x.get("dir") == "out" and x.get("source") == "小鱼花的"
                    and int(x.get("amount", 0) or 0) == price
                    and (not food or food in str(x.get("note", "")))):
                x["who"] = "主人"
                x["source"] = "主人请的"
                replaced = True
                break
        if not replaced:
            self._ledger(s, "out", price, "主人", "主人请的", food)
        self._ledger(s, "in", price, "小鱼", "主人补请", food)

    def _has_recent_fish_paid(self, s, hours: float = 2.0) -> bool:
        """最近有没有她自己付的单/顿：只有这种才值得「算我请」退款。"""
        cutoff = time.time() - hours * 3600
        for o in s.get("orders", []):
            if o.get("paid_by") == "fish" and float(o.get("at", 0) or 0) >= cutoff:
                return True
        for m in s.get("meals", []):
            if (isinstance(m, dict) and m.get("paid_by") == "fish"
                    and float(m.get("at", 0) or 0) >= cutoff):
                return True
        return False

    def _refund_latest_fish_paid(self, s, food: str = "", order_id: str = ""):
        """把最近一笔她自己付的外卖/饭改成主人付，返回 (成功, 金额, 提示)。"""
        for o in reversed(s.get("orders", [])):
            if o.get("paid_by") != "fish":
                continue
            if order_id and str(o.get("id", "")) != str(order_id):
                continue
            if food and food not in o.get("food", ""):
                continue
            ok, price, why = self._refund_one(s, o)
            if not ok:
                return False, price, why
            return True, price, (f"这单改记成主人请的了，退她 {price} 币，"
                                 f"{_money_feel(s.get('owner_coins', 0), 'owner')}。")
        for m in reversed(s.get("meals", [])):
            if not isinstance(m, dict) or m.get("paid_by") != "fish":
                continue
            if food and food not in str(m.get("food", "")):
                continue
            ok, price, why = self._refund_one(s, m)
            if not ok:
                return False, price, why
            return True, price, (f"刚才那顿改记成主人请的了，退她 {price} 币，"
                                 f"{_money_feel(s.get('owner_coins', 0), 'owner')}。")
        return False, 0, "没找到她自己付的外卖，补不了。"

    def _pick_eat_speed(self, s, food: str) -> str:
        """按饿不饿、时间和吃的什么，自己挑一个速度。"""
        sat = self._satiety_now(s)
        hour = time.localtime().tm_hour
        if sat < 30:
            return "fast"          # 饿狠了，先赶紧吃
        if sat >= 85:
            return "slow"          # 很饱，慢慢吃
        if hour >= 23 or hour < 6:
            return "fast"          # 太晚了，吃完睡
        if sat < 55:
            return "medium"        # 有点饿，吃快些
        if any(w in (food or "") for w in (
            "火锅", "烧烤", "牛排", "烤鱼", "烤鸭", "小龙虾",
            "部队锅", "寿喜锅", "日料", "自助",
        )):
            return "slow" if sat >= 65 else "medium"
        return "normal"

    def _start_cooking(self, o, now=None):
        """开始煮一份生鲜外卖，返回要煮几分钟。"""
        now = time.time() if now is None else now
        mins = max(2, int(round(eat_minutes(o.get("food", "")) * 0.6)))
        o["cooking"] = True
        o["cook_started"] = now
        o["cook_ready"] = now + mins * 60
        o["cook_minutes"] = mins
        return mins

    def _start_eating(self, o, now=None):
        """让一份已经拿到手的外卖开始吃，返回按当前速度算出的分钟数。"""
        now = time.time() if now is None else now
        speed = self._pick_eat_speed(self.state, o.get("food", ""))
        base = eat_minutes(o.get("food", ""))
        mins = max(1, int(base * EAT_SPEED_FACTORS[speed] + 0.5))
        o["eating"] = True
        o["eat_started"] = now
        o["eat_ready"] = now + mins * 60
        o["eat_minutes"] = mins
        o["eat_base_minutes"] = base
        o["eat_speed"] = speed
        o["eat_applied"] = 0
        return mins

    def _tick(self, s):
        self._sync_wallet()
        events = []
        t = _today()
        self._ensure_wallet(s)
        self.work_pulse()
        allowance = self._daily_allowance()
        if allowance > 0 and s["last_allowance"] != t:
            self._add_fish(s, allowance, "self", "每日零花")
            s["last_allowance"] = t
            events.append(f"（今天的 {allowance} 币到账了，{_money_feel(s['coins'])}）")
            self._persist_state()
        owner_add = self._owner_auto_income_settle(s)
        if owner_add:
            events.append(f"（我的钱包自动增加了 {owner_add} 币）")
            self._persist_state()

        now = time.time()
        self._reconcile_plan_status(s, now)
        _doing = s.get("doing")
        if isinstance(_doing, dict) and not active_job(s) and now >= float(_doing.get("until", 0) or 0):
            self._end_doing(s, now)
        if isinstance(s.get("workout"), dict) and now >= float(s["workout"].get("until", 0) or 0):
            _w = self._finish_workout(s, now)
            if _w:
                events.append(f"「{_w.get('kind', '运动')}」运动完了，{int(_w.get('minutes', 0) or 0)} 分钟")
        _wg = self._tick_weight_gain(s, now)
        if _wg > 0:
            logger.info("[fishlife] 一直没运动，体重慢慢涨了 %.2f 公斤（现在 %.2f 公斤）",
                        _wg, self._weight_now(s))
        for _broken in self._refresh_furniture(s, now):
            events.append(f"「{_broken}」用坏了，舒服值掉了")
        for o in s["orders"]:
            if o.get("done"):
                continue
            if o.get("for_cat"):
                if not o.get("arrived") and now >= float(o.get("eta", now)):
                    t_arr = float(o.get("eta", now))
                    o["arrived"] = True
                    o["arrived_at"] = t_arr
                    o["auto_pick_at"] = t_arr + AUTO_PICKUP_MINUTES * 60
                    events.append(f"给米买的「{o.get('food')}」到了，她准备去拿")
                if o.get("arrived") and not o.get("picked") and now >= float(o.get("auto_pick_at", now)):
                    t_pick = float(o.get("auto_pick_at", now))
                    o["picked"] = True
                    o["picked_at"] = t_pick
                    o["auto_feed_at"] = t_pick + AUTO_EAT_MINUTES * 60
                    events.append(f"她拿到了给米的「{o.get('food')}」")
                if o.get("picked") and not o.get("done") and now >= float(
                    o.get("auto_feed_at", now + AUTO_EAT_MINUTES * 60)
                ):
                    t_feed = float(o.get("auto_feed_at", now))
                    o["done"] = True
                    s.setdefault("cat_meals", []).append({
                        "food": o.get("food", ""),
                        "price": int(o.get("price", 0)),
                        "at": min(now, t_feed),
                        "paid_by": o.get("paid_by", "fish"),
                        "spent": o.get("spent") or {},
                    })
                    s["cat_meals"] = s["cat_meals"][-100:]
                    events.append(f"她把给米的「{o.get('food')}」喂给米了")
                continue
            # 送到（按原定时间算，别把「刚才该到」说成「现在才到」）
            if not o.get("arrived") and not o.get("eating") and now >= float(o.get("eta", now)):
                t_arr = float(o.get("eta", now))
                o["arrived"] = True
                o["arrived_at"] = t_arr
                o["auto_pick_at"] = t_arr + AUTO_PICKUP_MINUTES * 60
                events.append(f"「{o['food']}」送到了，她准备去拿")
            # 自己去拿
            if o.get("arrived") and not o.get("picked"):
                if now >= float(o.get("auto_pick_at", now)):
                    t_pick = float(o.get("auto_pick_at", now))
                    o["picked"] = True
                    o["picked_at"] = t_pick
                    o["auto_eat_at"] = t_pick + AUTO_EAT_MINUTES * 60
                    events.append(f"她自己把「{o['food']}」拿回来了")
            # 煮生鲜
            if o.get("cooking") and now >= float(o.get("cook_ready", now)):
                t_cook = float(o.get("cook_ready", now))
                o["cooking"] = False
                o["cooked"] = True
                o["cooked_at"] = t_cook
                o["auto_eat_at"] = t_cook + AUTO_EAT_MINUTES * 60
                events.append(f"「{o['food']}」煮好了，等会儿自己吃")
            # 自己开吃（生的没煮不能吃；补算时从原定开吃时间算起）
            if o.get("picked") and not o.get("eating"):
                if o.get("raw") and not o.get("cooked"):
                    pass
                elif now >= float(o.get("auto_eat_at", now)):
                    t_eat = float(o.get("auto_eat_at", now))
                    mins = self._start_eating(o, t_eat)
                    events.append(f"她开始吃「{o['food']}」，约 {mins} 分钟")
        for o in self._advance_eating(s, now):
            events.append(f"「{o.get('food')}」吃完了，{_satiety_feel(s['satiety'])}")
        s["orders"] = [o for o in s["orders"] if not o.get("done")]
        return events

    def _mood(self, s):
        sat = self._satiety_now(s)
        if sat < 20:
            return "饿得肚子贴着背", ["（尾巴垂着）", "（没什么力气的样子）"]
        if sat < 40:
            return "饿", ["（尾巴耷拉）", "（拍了拍肚子）"]
        if sat < 60:
            return "半饱", ["（尾巴慢悠悠摆）", "（叼着根草）"]
        if sat < 80:
            return "不饿", ["（尾巴晃了晃）", "（窝着没动）"]
        if sat < 95:
            return "饱了", ["（尾巴轻轻摇）", "（懒懒地趴着）"]
        return "撑得不想动", ["（摊着）", "（尾巴都不想抬）"]

    @staticmethod
    def _resp_text(resp):
        for attr in ("completion_text", "text", "message", "content"):
            v = getattr(resp, attr, None)
            if v:
                return str(v)
        if isinstance(resp, dict):
            return str(resp.get("completion_text") or resp.get("text") or resp.get("content") or "")
        return str(resp or "")

    def _wash_going(self, text):
        t = re.sub(r"\s+", "", text or "")
        m = re.search(r"去(?:洗澡|洗个澡|洗洗|洗漱|冲凉|冲个澡|洗头|洗脸|洗了|洗个)", t)
        if not m:
            return False
        head = t[max(0, m.start() - 4):m.start()]
        if "你" in head and "我" not in head:
            return False
        return True

    def _wash_done(self, text):
        t = re.sub(r"\s+", "", text or "")
        return bool(re.search(r"(?:我)?(?:已经)?(?:洗完了|洗好了|洗完澡了|洗完脸了|洗完头了|洗漱完了|冲完凉了)", t))

    def _hair_going(self, text):
        t = re.sub(r"\s+", "", text or "")
        m = re.search(
            r"(?:去|这就去|先去|我去)?吹(?:了)?(?:头发|头)|头发吹(?:了)?去",
            t,
        )
        if not m:
            return False
        head = t[max(0, m.start() - 4):m.start()]
        if "你" in head and "我" not in head:
            return False
        return True

    def _doing_min_minutes(self, what, minutes=20):
        """做事要有过程：给正在做的事一个最短分钟数，不能一秒说做完。"""
        text = str(what or "")
        if any(w in text for w in ("洗澡", "洗头", "洗身", "泡澡", "洗漱", "洗个澡")):
            floor = 10
        elif "睡" in text:
            floor = 15
        elif any(w in text for w in ("做饭", "煮饭", "煮", "烧水", "洗碗")):
            floor = 8
        elif any(w in text for w in ("出门", "散步", "买东西", "买菜", "超市", "取快递")):
            floor = 5
        elif any(w in text for w in ("吹头发", "吹头")):
            floor = 5
        elif any(w in text for w in ("写作业", "卷子", "复习", "学习", "看书", "阅读", "写字")):
            floor = 6
        elif "玩" in text:
            floor = 5
        else:
            floor = 4
        return max(1, min(720, floor))

    def _start_doing(self, s, what, minutes=20):
        what = str(what or "").strip()[:20] or "忙"
        mins = max(1, min(720, int(minutes or 20)))
        now = time.time()
        min_mins = self._doing_min_minutes(what, mins)
        mins = max(mins, min_mins)
        s["doing"] = {
            "what": what, "started": now, "until": now + mins * 60,
            "min_until": now + min_mins * 60,
        }
        s["doing_early_ts"] = 0.0
        s["doing_note_sig"] = ""
        try:
            self._note_location_from_text(s, what, now)
        except Exception:
            pass
        return mins

    def _add_unfinished(self, s, kind, what, plan_id="", started=0, minutes=0, now=None,
                        attempts=1, frustration=0):
        """把做到一半不想做/不想玩的事放到一边，之后还能回来接着做。"""
        now = time.time() if now is None else now
        what = str(what or "").strip()[:40]
        if not what:
            return
        rows = s.setdefault("unfinished", [])
        for x in rows:
            if (isinstance(x, dict) and x.get("kind") == kind and str(x.get("what") or "") == what
                    and str(x.get("plan_id") or "") == str(plan_id or "")):
                x["paused_at"] = now
                x["minutes"] = max(0, int(minutes or 0))
                x["started"] = float(started or x.get("started") or now)
                x["attempts"] = max(int(x.get("attempts", 0) or 0), int(attempts or 0))
                x["frustration"] = max(int(x.get("frustration", 0) or 0), int(frustration or 0))
                return
        rows.append({
            "id": f"u{time.time_ns()}", "kind": kind, "what": what,
            "plan_id": str(plan_id or ""), "started": float(started or now),
            "paused_at": now, "minutes": max(0, int(minutes or 0)),
            "attempts": max(1, int(attempts or 1)), "frustration": max(0, int(frustration or 0)),
        })
        s["unfinished"] = rows[-20:]

    def _frustration_now(self, x, now=None):
        now = time.time() if now is None else now
        if not isinstance(x, dict):
            return 0
        try:
            base = int(x.get("frustration", 0) or 0)
        except (TypeError, ValueError):
            base = 0
        try:
            paused = float(x.get("paused_at", 0) or 0)
        except (TypeError, ValueError):
            paused = 0.0
        if paused > 0:
            base -= int(max(0.0, now - paused) / 60.0 * 0.5)
        return max(0, min(100, base))

    def _frustration_label(self, v):
        v = int(v or 0)
        if v >= 50:
            return "还在气头上"
        if v >= 20:
            return "还有点烦"
        if v > 0:
            return "差不多消气了"
        return ""

    def _pause_doing(self, s, now=None, angry=False):
        now = time.time() if now is None else now
        doing = s.get("doing")
        if not isinstance(doing, dict) or not doing.get("what"):
            return
        try:
            mins = max(0, int((now - float(doing.get("started") or now)) // 60))
        except (TypeError, ValueError):
            mins = 0
        attempts = int(doing.get("attempts", 0) or 0) + 1
        frustration = min(100, int(doing.get("frustration", 0) or 0) + (25 if angry else 10))
        self._add_unfinished(
            s, "doing", doing.get("what"), doing.get("plan_id", ""),
            doing.get("started", now), mins, now,
            attempts=attempts, frustration=frustration,
        )

    def _pause_play(self, s, now=None, angry=False):
        now = time.time() if now is None else now
        play = s.get("play")
        if not isinstance(play, dict) or not play.get("toy"):
            return
        try:
            mins = max(0, int((now - float(play.get("since") or now)) // 60))
        except (TypeError, ValueError):
            mins = 0
        self._add_unfinished(
            s, "play", play.get("toy"), "", play.get("since", now), mins, now,
            attempts=1, frustration=(25 if angry else 10),
        )

    @staticmethod
    def _elapsed_text(started, now=None, label="已过"):
        now = time.time() if now is None else now
        try:
            mins = max(0, int((now - float(started or now)) // 60))
        except (TypeError, ValueError):
            mins = 0
        return f"{label}不到 1 分钟" if mins < 1 else f"{label}约 {mins} 分钟"

    def _settle_doing_rewards(self, s, doing, now, finished=True):
        """结算一次活动的开心、饱腹消耗和工钱；带 activity_id 的只结一次。"""
        if not isinstance(doing, dict) or doing.get('job_id'):
            return {}
        aid = str(doing.get("activity_id") or "").strip()
        key = aid or f"legacy|{doing.get('what')}|{int(float(doing.get('started', 0) or 0))}"
        settled = s.get("settled_activities")
        if not isinstance(settled, list):
            settled = []
        if key in settled:
            return {}
        joy = max(0, int(doing.get("joy", 0) or 0))
        stamina = max(0, int(doing.get("stamina", 0) or 0))
        earn = max(0, int(doing.get("earn", 0) or 0))
        if not (joy or stamina or earn):
            return {}
        ratio = 1.0
        if not finished:
            started = float(doing.get("started", now) or now)
            until = float(doing.get("until", now) or now)
            total = max(60.0, until - started)
            ratio = max(0.0, min(1.0, (now - started) / total))
            # 做了一小会儿就撤：不值当算奖励，也别把这次当成刷分。
            if ratio < 0.25:
                return {}
        gains = {}
        part = (lambda n: int(round(n * ratio))) if ratio >= 1.0 else (lambda n: int(n * ratio))
        if joy:
            gain = max(1, part(joy)) if ratio >= 1.0 else part(joy)
            if gain > 0:
                s["joy"] = min(100, self._joy_now(s) + gain)
                s["joy_at"] = now
                gains["joy"] = gain
        if stamina:
            cost = max(1, part(stamina)) if ratio >= 1.0 else part(stamina)
            if cost > 0:
                s["satiety"] = max(0, self._satiety_now(s) - cost)
                s["satiety_at"] = now
                gains["satiety"] = cost
        if earn and ratio >= 0.5:
            wage = max(1, int(round(earn * ratio)))
            add_fish = getattr(self, "_add_fish", None)
            if callable(add_fish):
                add_fish(s, wage, "self", f"干活赚的：{str(doing.get('what') or '')[:40]}")
                gains["earn"] = wage
        settled.append(key)
        s["settled_activities"] = settled[-60:]
        gains["ratio"] = round(ratio, 2)
        return gains

    def _end_doing(self, s, now=None, finished=True, angry=False):
        now = time.time() if now is None else now
        doing = s.get("doing")
        if active_job(s):
            return self._work_finish(now, doing['activity_id'])
        if isinstance(doing, dict) and finished:
            min_until = float(doing.get("min_until", 0.0) or 0.0)
            if min_until - DOING_FINISH_GRACE_SEC > now:
                # 还没到最短过程时间：不许算“做完”，继续算还在做。
                s["doing_early_ts"] = now
                s["doing_note_sig"] = ""
                return
        if isinstance(doing, dict) and not finished:
            gains = self._settle_doing_rewards(s, doing, now, finished=False)
            self._pause_doing(s, now, angry=angry)
            s["doing"] = None
            s["doing_note_sig"] = ""
            s["doing_early_ts"] = 0.0
            s["doing_done"] = None
            if gains:
                try:
                    self._persist_state()
                except Exception:
                    pass
            return
        s["doing"] = None
        s["doing_early_ts"] = 0.0
        done_ts = now
        gains = {}
        if isinstance(doing, dict) and finished:
            _until = float(doing.get("until", 0.0) or 0.0)
            if _until > 0.0 and now > _until:
                # 插件离线/卡住后才结算：按原本该结束的时间记，不把补结算时间当发生时间。
                done_ts = _until
            gains = self._settle_doing_rewards(s, doing, done_ts, finished=True)
        if isinstance(doing, dict):
            _pid = str(doing.get("plan_id") or "")
            if _pid:
                for p in s.get("plans") or []:
                    if isinstance(p, dict) and str(p.get("id") or "") == _pid:
                        p["done"] = True
                        p["done_at"] = done_ts
                        p["done_by"] = "auto"
                        break
            # 自己独处时生成的那条手札，做完才真正记进来
            if doing.get("journal"):
                self._append_journal(s, {
                    "at": done_ts,
                    "text": str(doing.get("journal") or "")[:600],
                    "mood": str(doing.get("mood") or "")[:12],
                    "activity": str(doing.get("what") or "")[:20],
                    "auto": True,
                    "plan_id": _pid,
                })
            if doing.get("what"):
                _done_info = {"what": doing.get("what"), "at": done_ts}
                if doing.get("started"):
                    _done_info["minutes"] = max(0, int((done_ts - float(doing.get("started") or done_ts)) // 60))
                s["doing_done"] = _done_info
        s["doing_note_sig"] = ""
        if gains:
            try:
                self._persist_state()
            except Exception:
                pass

    def _doing_now(self, s):
        doing = s.get("doing")
        if not isinstance(doing, dict):
            return None
        if time.time() >= float(doing.get("until", 0) or 0):
            self._end_doing(s)
            return None
        return doing

    def _weight_now(self, s):
        try:
            w = float(s.get("weight", INITIAL_WEIGHT) or INITIAL_WEIGHT)
        except (TypeError, ValueError):
            w = INITIAL_WEIGHT
        return max(WEIGHT_FLOOR, round(w, 2))

    def _weight_gain_per_day(self):
        try:
            v = float(self._conf("weight_gain_per_day", WEIGHT_GAIN_PER_DAY))
        except (TypeError, ValueError):
            v = WEIGHT_GAIN_PER_DAY
        return max(0.0, min(1.0, v))

    def _tick_weight_gain(self, s, now=None):
        """按整天结算：一整天没运动，体重就慢慢长一点；运动过的那天不长。"""
        now = time.time() if now is None else now
        last = float(s.get("weight_gain_at", 0.0) or 0.0)
        if last <= 0.0 or last > now + 86400:
            s["weight_gain_at"] = now
            return 0.0
        days = int(max(0.0, now - last) // 86400)
        if days <= 0:
            return 0.0
        gain_per = self._weight_gain_per_day()
        wks = []
        for x in (s.get("workouts") or []):
            if isinstance(x, dict):
                ts = float(x.get("at", 0) or 0)
                if ts > 0:
                    wks.append(ts)
        wk = s.get("workout")
        if isinstance(wk, dict):
            ts = float(wk.get("started", 0) or 0)
            if ts > 0:
                wks.append(ts)
        total = 0.0
        for i in range(days):
            a = last + i * 86400
            b = a + 86400
            if not any(a <= ts < b for ts in wks):
                total += gain_per
        s["weight_gain_at"] = last + days * 86400
        if total <= 0.0:
            return 0.0
        cur = self._weight_now(s)
        new = min(WEIGHT_CEILING, round(cur + total, 2))
        gained = round(new - cur, 2)
        if gained <= 0.0:
            return 0.0
        s["weight"] = new
        s["weight_log"] = (s.get("weight_log") or [])[-50:] + [{
            "at": now, "weight": round(new, 2), "gain": round(gained, 2),
        }]
        return gained

    def _start_workout(self, s, kind="跑步", minutes=20):
        if s.get("workout"):
            return None
        kind = str(kind or "跑步").strip()[:10] or "跑步"
        mins = max(1, min(180, int(minutes or 20)))
        rate = exercise_rate(kind)
        now = time.time()
        s["workout"] = {
            "kind": kind, "started": now, "until": now + mins * 60,
            "minutes": mins, "burn": int(round(rate * mins)), "at": now,
        }
        s["workout_note_sig"] = ""
        return s["workout"]

    def _finish_workout(self, s, now=None):
        w = s.get("workout")
        if not isinstance(w, dict):
            return None
        now = time.time() if now is None else now
        done_ts = now
        _until = float(w.get("until", 0.0) or 0.0)
        if _until > 0.0 and now > _until:
            done_ts = _until
        burn = int(w.get("burn", 0) or 0)
        mins = int(w.get("minutes", 0) or 0)
        s["weight"] = max(WEIGHT_FLOOR, round(self._weight_now(s) - burn / 7700.0, 2))
        s["workouts"] = (s.get("workouts") or [])[-40:] + [{
            "kind": str(w.get("kind") or "运动"), "minutes": mins, "burn": burn, "at": done_ts,
        }]
        s["weight_log"] = (s.get("weight_log") or [])[-50:] + [{
            "at": done_ts, "weight": round(self._weight_now(s), 2),
        }]
        s["workout"] = None
        s["workout_note_sig"] = ""
        return w

    def _reply_scope(self, event):
        """按会话分开记她的最近回复，别让群聊和私聊互相影响复读检测。"""
        if event is None:
            return ""
        for attr in ("unified_msg_origin", "umo"):
            v = getattr(event, attr, None)
            if v:
                return str(v)
        fn = getattr(event, "get_sender_id", None)
        if callable(fn):
            try:
                v = fn()
                if v and not inspect.isawaitable(v):
                    return "sid:" + str(v)
            except Exception:
                pass
        return ""

    @staticmethod
    def _play_finish_text(text):
        t = re.sub(r"\s+", "", str(text or ""))
        return bool(re.search(r"(?:拼完了|拼好了|玩完了|完成了|做完了)(?![吗么？?])", t))

    @staticmethod
    def _play_pause_text(text):
        t = re.sub(r"\s+", "", str(text or ""))
        return bool(re.search(
            r"(?:不玩了|不想玩了|玩腻了|玩够了|不拼了|不想拼了|收起来了|放回去了|停下来了|"
            r"搁着|搁置|先放着|放着吧|先放一放|放一边|回头再|等会儿再|待会儿再|一会儿再|"
            r"先暂停|暂停一下|去眯|眯一会儿|先睡|睡醒再说|先休息|休息会儿)(?![吗么？?])",
            t,
        ))

    @staticmethod
    def _doing_finish_text(text, doing_what=""):
        t = re.sub(r"\s+", "", str(text or ""))
        if re.search(r"(?:做完了|弄完了|完成了|搞完了|搞定了)(?![吗么？?])", t):
            return True
        what = str(doing_what or "")
        pairs = (
            (r"(?:写完了)", ("写",)),
            (r"(?:看完了)", ("看", "剧", "书", "电影")),
            (r"(?:拼完了|拼好了)", ("拼", "图", "玩具")),
            (r"(?:跑完了)", ("跑", "运动")),
            (r"(?:洗完了|洗好了|洗漱完了|洗完澡了|洗完脸了|洗完头了)", ("洗",)),
            (r"(?:吹完了|吹好了|吹干了)", ("吹", "头发")),
            (r"(?:煮完了)", ("煮", "做饭")),
            (r"(?:吃完了)", ("吃",)),
        )
        if not what:
            return bool(re.search(
                r"(?:写完了|看完了|拼完了|拼好了|跑完了|洗完了|洗好了|洗漱完了|煮完了|吃完了)(?![吗么？?])",
                t,
            ))
        for pat, words in pairs:
            if re.search(pat, t) and any(w in what for w in words):
                return True
        return False

    @staticmethod
    def _doing_angry_text(text):
        t = re.sub(r"\s+", "", str(text or ""))
        return bool(re.search(r"(?:烦死了|好烦|有点烦|生气|气死|火大|恼火|做不出|解不出|不会做|卡住|崩溃|受不了)", t))

    @staticmethod
    def _doing_quit_text(text, doing_what=""):
        t = re.sub(r"\s+", "", str(text or ""))
        if re.search(
            r"(?:不做了|不想做了|不干了|不想干了|不继续了|不想继续了|不弄了|不想弄了|"
            r"腻了|停下来了|烦死了|好烦|有点烦|气死了|做不出来|解不出来|不会做|卡住了|卡住|崩溃|受不了|"
            r"搁着|搁置|先放着|放着吧|先放一放|放一边|回头再|等会儿再|待会儿再|一会儿再|"
            r"先暂停|暂停一下|先不赶|先不弄|不想赶|去眯|眯一会儿|先睡|睡醒再说|先休息|休息会儿)(?![吗么？?])",
            t,
        ):
            return True
        what = str(doing_what or "")
        pairs = (
            (r"(?:不玩了|不想玩了|玩够了)", ("玩", "拼", "图", "玩具")),
            (r"(?:不拼了|不想拼了)", ("拼", "图", "玩具")),
            (r"(?:不洗了|不想洗了)", ("洗",)),
            (r"(?:不吹了|不想吹了)", ("吹", "头发")),
            (r"(?:不写了|不想写了)", ("写", "作业", "卷子")),
            (r"(?:不看了|不想看了)", ("看", "书", "剧", "电影")),
        )
        if not what:
            return bool(re.search(
                r"(?:不玩了|不想玩了|玩够了|不拼了|不想拼了|不洗了|不想洗了|不写了|不想写了|不看了|不想看了)",
                t,
            ))
        for pat, words in pairs:
            if re.search(pat, t) and any(w in what for w in words):
                return True
        return False

    @on_llm_response()
    async def note_doing(self, event=None, resp=None):
        """她说「去洗澡了」就自己记下正在洗；说「洗完了」就收掉，免得被叫时又以为还没洗。"""
        try:
            text = self._resp_text(resp)
            if not text or not isinstance(getattr(self, "state", None), dict):
                return
            s = self.state
            changed = False
            if self._detect_order_hallucination(s, text):
                changed = True
            # 位置前后一致：把她说过的「出门 / 到家」记下来，供这一轮和后续对话用。
            was_outside = self._where_kind(s) == '外面'
            if self._note_location_from_text(s, text):
                changed = True
            came_home = was_outside and self._where_kind(s) == '家里'
            if self._note_home_refusal(s, text):
                changed = True
            doing = s.get("doing")
            washing = isinstance(doing, dict) and "洗" in str(doing.get("what") or "")
            if self._wash_done(text) and washing:
                self._end_doing(s)
                changed = True
            # 她说不想玩了/玩够了：正在玩立即放下；正在做的事也按完成/中途停下处理
            play = s.get("play")
            if isinstance(play, dict):
                if self._play_finish_text(text):
                    s["play"] = None
                    s["play_note_sig"] = ""
                    changed = True
                elif self._play_pause_text(text):
                    self._pause_play(s, angry=self._doing_angry_text(text))
                    s["play"] = None
                    s["play_note_sig"] = ""
                    changed = True
            doing_now = s.get("doing")
            if isinstance(doing_now, dict) and not active_job(s) and not doing_now.get('movie'):
                if self._doing_finish_text(text, str(doing_now.get("what") or "")):
                    self._end_doing(s, finished=True)
                    changed = True
                elif came_home or self._doing_quit_text(text, str(doing_now.get("what") or "")):
                    self._end_doing(s, finished=False, angry=self._doing_angry_text(text))
                    changed = True
            # 手头刚空了（或本来就空着）她说去洗澡，才记下洗澡；
            # 这样「写完了，这就去洗澡」也能先结束上一件再开始洗澡。
            if self._wash_going(text) and not self._work_busy(s) and not isinstance(s.get("doing"), dict):
                if self._find_desire(s.get("refusals"), "洗澡") is None:
                    self._start_doing(s, "洗澡", 20)
                    changed = True
                else:
                    logger.info("[fishlife] 洗澡已在不想做清单里，这次不自动开始")
            if self._hair_going(text) and not self._work_busy(s) and not isinstance(s.get("doing"), dict):
                if self._find_desire(s.get("refusals"), "吹头发") is None:
                    self._start_doing(s, "吹头发", 10)
                    changed = True
                else:
                    logger.info("[fishlife] 吹头发已在不想做清单里，这次不自动开始")
            # 自己记最后几条回复（按会话分开记），复读检测不依赖调用方给的上下文
            short = text[:500]
            scope = self._reply_scope(event)
            if scope:
                by_chat = s.get("recent_by_chat")
                if not isinstance(by_chat, dict):
                    by_chat = {}
                    s["recent_by_chat"] = by_chat
                rr = by_chat.get(scope)
                if not isinstance(rr, list):
                    rr = []
                # 原样重复也要记下来，不然「她每次说一模一样的话」反而检测不到
                rr.append(short)
                by_chat[scope] = rr[-12:]
                # 旧字段只留最近一次，给升级前没有分会话的兜底用
                s["recent_replies"] = by_chat[scope]
            else:
                rr = s.get("recent_replies")
                if not isinstance(rr, list):
                    rr = []
                rr.append(short)
                s["recent_replies"] = rr[-12:]
            changed = True
            if changed:
                self._persist_state()
        except Exception:
            pass

    def _add_brought(self, s, name, for_cat=False):
        """主人自己把东西带来了：不花钱、不配送，直接算「主人带的」在她手上。"""
        price, gain = lookup(name)
        now = time.time()
        order = {
            "id": f"b{time.time_ns()}",
            "food": name, "price": 0, "gain": gain,
            "at": now, "eta": now, "done": False,
            "paid_by": "owner", "brought": True,
            "spent": {"self": 0, "from_owner": 0},
            "for_cat": bool(for_cat or is_cat_food(name)),
            "ingredients": [], "custom_base": "", "raw": False,
            "arrived": True, "arrived_at": now,
            "picked": True, "picked_at": now,
            "auto_eat_at": now + AUTO_EAT_MINUTES * 60,
            "auto_feed_at": now + AUTO_EAT_MINUTES * 60,
        }
        s["orders"].append(order)
        return order

    def _orders_sig(self, s):
        """给当前所有外卖拍个「状态指纹」，用来判断要不要把进度再告诉她。"""
        parts = []
        for o in s.get("orders", []):
            if o.get("done"):
                continue
            if o.get("for_cat"):
                state = "cat"
            elif o.get("eating"):
                state = "eat"
            elif o.get("cooking"):
                state = "cook"
            elif o.get("picked"):
                state = "picked"
            elif o.get("arrived"):
                state = "arrived"
            else:
                state = "way"
            if o.get("raw"):
                state += "r"
            if o.get("cooked"):
                state += "c"
            parts.append(f"{o.get('id', '')}:{state}")
        return "|".join(sorted(parts))

    def _pending(self, s):
        return [o for o in s["orders"] if not o.get("done")]

    @staticmethod
    def _payer_label(o) -> str:
        if o.get("brought"):
            return "主人带的"
        return "主人请的" if o.get("paid_by") == "owner" else "你自己买的"

    def _quiz_today(self, s):
        t = _today()
        return [q for q in s["quiz"]
                if time.strftime("%Y-%m-%d", time.localtime(q["at"])) == t]
    def _wallet_detail_text(self, s):
        """她的余额明细：每日零花/自己赚的 + 主人给的，都在总余额里。"""
        coins = int(s.get("coins", 0) or 0)
        own = int(s.get("fish_self", 0) or 0)
        from_owner = int(s.get("fish_from_owner", 0) or 0)
        daily = self._daily_allowance()
        return (
            f"余额 {coins} 币（自己赚的/每日零花 {own}，你给的 {from_owner}；"
            f"每日零花设置 {daily} 币）"
        )

    def _status_card_text(self, s):
        """给「小鱼状态」口令看的文本卡片；同时作为工具返回的明细。"""
        now = time.time()
        sat = self._satiety_now(s)
        doing = s.get("doing") if isinstance(s.get("doing"), dict) else None
        play = s.get("play") if isinstance(s.get("play"), dict) else None
        wk = s.get("workout") if isinstance(s.get("workout"), dict) else None
        if doing and doing.get("what"):
            left = max(1, round((float(doing.get("until", now) or now) - now) / 60))
            act = f"正在做：{doing.get('what')}（还剩约 {left} 分钟）"
        elif play and play.get("toy"):
            act = f"正在玩：{play.get('toy')}"
        elif wk and wk.get("kind"):
            left = max(1, round((float(wk.get("until", now) or now) - now) / 60))
            act = f"正在运动：{wk.get('kind')}（还剩约 {left} 分钟）"
        else:
            act = "手头没有正在做的特别事"
        act = self._work_line(s, now) or act
        orders = []
        for o in s.get("orders") or []:
            if not isinstance(o, dict) or o.get("done"):
                continue
            food = str(o.get("food") or "").strip() or "东西"
            if o.get("for_cat"):
                orders.append(f"给米的{food}")
            elif o.get("eating"):
                orders.append(f"正在吃{food}")
            elif o.get("cooking"):
                orders.append(f"正在煮{food}")
            elif o.get("picked"):
                orders.append(f"已拿到{food}")
            elif o.get("arrived"):
                orders.append(f"{food}到了")
            else:
                orders.append(f"{food}在路上")
        order_txt = "、".join(orders) if orders else "无"
        quiz = self._quiz_today(s)
        paid = len([it for it in quiz if it.get("paid", True)])
        return (
            f"【小鱼状态】\n"
            f"{self._wallet_detail_text(s)}\n"
            f"饱腹：{sat}/100（{_satiety_feel(sat)}）\n"
            f"感觉：{_joy_feel(self._joy_now(s))}｜屋子：{_comfort_feel(self._comfort_now(s))}\n"
            f"此刻：{act}\n"
            f"外卖：{order_txt}\n"
            f"做题：今天已批 {len(quiz)} 道，发币 {paid}/{QUIZ_DAILY_MAX} 道"
        )

    # ---------- 工具 ----------
    @llm_tool(name="life_status")
    async def t_status(self, event: AstrMessageEvent):
        """查你现在有多少币、肚子多饱、有没有外卖在路上、是不是正在吃。"""
        s = self.state
        self._tick(s)
        self._persist_state()
        p = self._pending(s)
        if p:
            parts = []
            now = time.time()
            for o in p:
                who = self._payer_label(o)
                if o.get("for_cat"):
                    if o.get("picked"):
                        parts.append(f"给米买的：{o['food']}（已拿到，马上喂米）")
                    elif o.get("arrived"):
                        parts.append(f"给米买的：{o['food']}（到了，马上去拿）")
                    else:
                        left = max(1, round((o["eta"] - now) / 60))
                        parts.append(f"给米买的：{o['food']}（约 {left} 分钟到）")
                elif o.get("eating"):
                    left = max(1, round((float(o.get("eat_ready", now)) - now) / 60))
                    parts.append(f"正在吃：{o['food']}（还要约 {left} 分钟）")
                elif o.get("cooking"):
                    left = max(1, round((float(o.get("cook_ready", now)) - now) / 60))
                    parts.append(f"正在煮：{o['food']}（还要约 {left} 分钟）")
                elif o.get("picked") and o.get("raw") and not o.get("cooked"):
                    parts.append(f"拿到了生的：{o['food']}（{who}，要自己煮）")
                elif o.get("picked"):
                    parts.append(f"拿到了：{o['food']}（{who}，准备吃）")
                elif o.get("arrived"):
                    raw_note = "，生的要自己煮" if o.get("raw") else ""
                    parts.append(f"到了：{o['food']}（{who}{raw_note}，马上自己去拿）")
                else:
                    left = max(1, round((o["eta"] - now) / 60))
                    raw_note = "，生的" if o.get("raw") else ""
                    parts.append(f"在路上：{o['food']}（{who}{raw_note}，约 {left} 分钟）")
            tail = "；外卖：" + "、".join(parts)
        else:
            tail = "；外卖：无"
        extra = ""
        play = s.get("play")
        if play:
            extra = (f"；正在玩 {play.get('toy')}"
                     f"（{self._elapsed_text(play.get('since'), time.time())}）")
        _wish_txt = self._wish_summary(s, "wishes", "")
        _ref_txt = self._wish_summary(s, "refusals", "")
        if _wish_txt:
            extra += f"；想做的：{_wish_txt}"
        if _ref_txt:
            extra += f"；不想做的：{_ref_txt}"
        if self._work_busy(s):
            extra += '；' + self._work_line(s, time.time())
        return (
            f"{self._wallet_detail_text(s)}；{_money_feel(s['coins'])}；"
            f"{_satiety_feel(self._satiety_now(s))}；"
            f"{_joy_feel(self._joy_now(s))}；{_comfort_feel(self._comfort_now(s))}{extra}{tail}"
        )

    @filter.command("小鱼状态", alias={"鱼状态", "小鱼生活"})
    async def cmd_status(self, event: AstrMessageEvent):
        """口令卡片：查看小鱼现在怎么样。"""
        s = self.state
        self._tick(s)
        self._persist_state()
        yield event.plain_result(self._status_card_text(s))

    @staticmethod
    def _history_items(req):
        """尽力拿到这段对话的历史消息。"""
        for attr in ("contexts", "history", "messages"):
            ctx = getattr(req, attr, None)
            if isinstance(ctx, list) and ctx:
                return ctx
        conv = getattr(req, "conversation", None)
        if conv is not None:
            for attr in ("history", "messages", "contexts"):
                ctx = getattr(conv, attr, None)
                if isinstance(ctx, list) and ctx:
                    return ctx
        return []

    @staticmethod
    def _msg_field(m, key):
        if isinstance(m, dict):
            return m.get(key)
        return getattr(m, key, None)

    def _repeat_sentence(self, req, event=None):
        """最近 10 条助手消息里反复出现的同一句/片段，没有就返回空串。"""
        items = self._history_items(req)
        texts = []
        for m in reversed(items):
            if str(self._msg_field(m, "role") or "") != "assistant":
                continue
            c = self._msg_field(m, "content")
            if isinstance(c, list):
                c = "".join(str((x.get("text") if isinstance(x, dict) else getattr(x, "text", "")) or "")
                            for x in c)
            c = str(c or "")
            if c:
                texts.append(c)
            if len(texts) >= 10:
                break
        # 自己记着最近几条回复（AstrBot 上下文接口不一定带历史）。
        # 自己记的够用就优先用它，避免和上下文里的同一条重复计数；
        # 同一句原样出现两次也要算两条，不能去重。
        _state = getattr(self, "state", None) or {}
        own = None
        if event is not None:
            _scope = self._reply_scope(event)
            _by = _state.get("recent_by_chat")
            if _scope and isinstance(_by, dict):
                own = _by.get(_scope)
        if not isinstance(own, list):
            own = _state.get("recent_replies")
        if isinstance(own, list):
            own_texts = [str(c or "") for c in own[-10:] if str(c or "").strip()]
            if len(own_texts) >= 2:
                texts = own_texts
            elif not texts:
                texts = own_texts
        texts = texts[:10]
        if len(texts) < 2:
            return ""
        counts = {}
        for t in texts:
            seen = set()
            for sent in re.split(r"[。！？!?…\n]+", t):
                sent = sent.strip()
                if len(sent) < 6 or sent in seen:
                    continue
                seen.add(sent)
                counts[sent] = counts.get(sent, 0) + 1
        for sent, c in sorted(counts.items(), key=lambda kv: -kv[1]):
            if c >= 2:
                return sent[:40]
        # 整句不一样但反复用同一段话（「洗完说声晚安」「那就早点睡」这种），
        # 取 6～8 字的公共片段再认一次。
        segments = []
        for t in texts:
            segs = []
            for x in re.split(r"[。！？!?…\n，,、；;]+", t):
                c = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", x)
                if c:
                    segs.append(c)
            segments.append(segs)
        for n in range(8, 1, -1):
            cnt = {}
            for segs in segments:
                grams = set()
                for c in segs:
                    for i in range(max(0, len(c) - n + 1)):
                        g = c[i:i + n]
                        if len(set(g)) < (2 if n == 2 else 3):
                            continue
                        if n == 2 and (g in REPEAT_STOP2 or g[::-1] in REPEAT_STOP2):
                            continue
                        grams.add(g)
                for g in grams:
                    cnt[g] = cnt.get(g, 0) + 1
            best = sorted(
                ((g, k) for g, k in cnt.items() if k >= 2),
                key=lambda kv: (-kv[1], -len(kv[0])),
            )
            if best:
                return best[0][0][:40]
        return ""

    @on_llm_request()
    async def inject_order_hint(self, event=None, req=None):
        """把外卖的真实进度写进提示词：拿没拿、吃没吃、还要多久。

        这段每次请求都要重写：不能留着上一轮的旧提醒，否则她会以为
        外卖还在路上，或者反过来以为自己已经吃完了。
        """
        if req is None:
            return
        try:
            self._ensure_auto_life_task()
            s = self.state
            self._tick(s)
            lines = []
            now = time.time()
            # 主人说「给你红包 50」这种，钱直接到账，不用等模型再调 topup。
            if event is not None:
                try:
                    text = _message_text(event)
                    sid = await _sender_id(event)
                    if sid in self.owner_ids and text:
                        ok, amount = _explicit_gift(text)
                        key = f"{_today()}|{text.strip()[:60]}"
                        seen = s.get("gift_auto") or {}
                        if ok and amount and seen.get("key") != key:
                            done, why = self._gift(s, amount, "主人给的红包")
                            if done:
                                s["gift_auto"] = {"key": key, "amount": int(amount), "at": time.time()}
                except Exception:
                    pass
            _owner_private = False
            if event is not None:
                try:
                    _sid = await _sender_id(event)
                    _umo = str(getattr(event, "unified_msg_origin", "") or "")
                    _owner_private = _sid in self.owner_ids and "groupmessage" not in _umo.lower()
                except Exception:
                    _owner_private = False
            # 主人说自己不做卷子/作业时记住，以后别再问“你卷子/作业”
            if event is not None:
                try:
                    _mtext = _message_text(event)
                    _msid = await _sender_id(event)
                    if _msid in self.owner_ids and _mtext:
                        if re.search(
                            r"(?:我|本人)(?:又)?(?:不|没|没有)(?:做|写|干|弄)?[^，。！？]{0,4}(?:卷子|作业)|"
                            r"(?:我|本人)不是学生|别问我(?:的)?(?:卷子|作业)|(?:卷子|作业)不是我",
                            _mtext,
                        ):
                            s["owner_no_homework"] = True
                        elif re.search(
                            r"(?:我|本人)(?:也|今天|还要|还得|要|在)?(?:做|写|有|赶)[^，。！？]{0,4}(?:卷子|作业)",
                            _mtext,
                        ):
                            s["owner_no_homework"] = False
                except Exception:
                    pass
            if event is None or _owner_private:
                _coin_line = self._coin_notice_line(s)
                if _coin_line:
                    lines.append(_coin_line)

            # 主人说「算我请的 / 记账」时，直接把她已经付掉的那单改成主人付。
            if event is not None:
                try:
                    text = _message_text(event)
                    sid = await _sender_id(event)
                    if (sid in self.owner_ids
                            and any(w in text for w in _OWNER_REFUND_HINTS)
                            and self._has_recent_fish_paid(s)):
                        ok, price, _ = self._refund_latest_fish_paid(s)
                        if ok:
                            lines.append(f"刚才那单已经改记成主人请的了，退了她 {price} 币。")
                except Exception:
                    pass
            # 主人说「给你带了糖炒栗子」：不是点外卖，直接记成主人自己带的。
            if event is not None:
                try:
                    _text = _message_text(event)
                    _sid = await _sender_id(event)
                    if _sid in self.owner_ids and _text:
                        _food = _brought_food_from_text(_text) or _owner_gift_food_from_text(_text)
                        if _food:
                            _key = f"{_today()}|{_text.strip()[:60]}"
                            _seen = s.get("brought_auto") or {}
                            if _seen.get("key") != _key:
                                self._add_brought(s, _food, is_cat_food(_food))
                                s["brought_auto"] = {
                                    "key": _key, "food": _food, "at": time.time()
                                }
                except Exception:
                    pass

            order_lines = []
            for o in s.get("orders", []):
                if o.get("done"):
                    continue
                if o.get("for_cat"):
                    if o.get("picked"):
                        order_lines.append(
                            f"「{o.get('food')}」是给米的，她已经拿到了，马上喂米；别当成她的饭。"
                        )
                    elif o.get("arrived"):
                        order_lines.append(
                            f"「{o.get('food')}」是给米的，已经送到，她马上去拿，拿完喂米。"
                        )
                    else:
                        left = max(1, round((float(o.get("eta", now)) - now) / 60))
                        order_lines.append(
                            f"「{o.get('food')}」是给米的，还在路上，约 {left} 分钟后到；别当成她的饭。"
                        )
                    continue
                if o.get("eating"):
                    left = max(1, round((float(o.get("eat_ready", now)) - now) / 60))
                    elapsed = max(0, round((now - float(o.get("eat_started", now))) / 60))
                    order_lines.append(
                        f"「{o.get('food')}」正在吃（{self._payer_label(o)}），已经吃了约 {elapsed} 分钟，"
                        f"还要约 {left} 分钟，{_satiety_feel(self._satiety_now(s))}；"
                        f"没吃完就别说吃完了，也别再调 eat。"
                    )
                elif o.get("cooking"):
                    left = max(1, round((float(o.get("cook_ready", now)) - now) / 60))
                    order_lines.append(
                        f"生的「{o.get('food')}」正在煮，还要约 {left} 分钟，"
                        f"煮好才能吃；现在别调 eat。"
                    )
                elif o.get("picked") and o.get("raw") and not o.get("cooked"):
                    order_lines.append(
                        f"「{o.get('food')}」是生的（{self._payer_label(o)}），已经拿回来了，"
                        f"得自己煮（cook），不能直接吃。"
                    )
                elif o.get("brought") and o.get("picked"):
                    left = max(1, round((float(o.get("auto_eat_at", now)) - now) / 60))
                    order_lines.append(
                        f"「{o.get('food')}」是主人自己带来的，不是外卖，已经在她手上；"
                        f"约 {left} 分钟后她自己会吃，不用调 pickup。"
                    )
                elif o.get("picked"):
                    if o.get("raw") and o.get("cooked"):
                        order_lines.append(
                            f"「{o.get('food')}」已经煮好了（{self._payer_label(o)}），"
                            f"等会儿自己吃，不用再调 cook。"
                        )
                    else:
                        left = max(1, round((float(o.get("auto_eat_at", now)) - now) / 60))
                        order_lines.append(
                            f"「{o.get('food')}」（{self._payer_label(o)}）她已经自己拿回来了，"
                            f"约 {left} 分钟后自己开吃，不用调 pickup，也别说是主人拿的。"
                        )
                elif o.get("arrived"):
                    left = max(1, round((float(o.get("auto_pick_at", now)) - now) / 60))
                    raw_note = "送到的是生的，拿回来要自己煮。" if o.get("raw") else ""
                    order_lines.append(
                        f"「{o.get('food')}」（{self._payer_label(o)}）已经送到，"
                        f"约 {left} 分钟后她自己会去拿，不用调 pickup。{raw_note}"
                    )
                else:
                    left = max(0, round((float(o.get("eta", now)) - now) / 60))
                    if left <= 0:
                        order_lines.append(
                            f"「{o.get('food')}」马上就到，别再说还要十几分钟，也别现在去拿。"
                        )
                    else:
                        order_lines.append(
                            f"「{o.get('food')}」（{self._payer_label(o)}）还在路上，"
                            f"约 {left} 分钟后送到；没到不能去拿，也别自己编时间。"
                        )


            # 不管外卖走到哪一步，主人在下单时说过的话都带上；问「谁让我点的」不用靠猜。
            for o in s.get("orders", []):
                if (isinstance(o, dict) and not o.get("done") and o.get("ordered_after")):
                    order_lines.append(
                        f"「{o.get('food')}」下单时{self._owner_title()}说：「{o.get('ordered_after')}」"
                    )

            # 最近吃过的也要告诉她，不然订单消失后她靠聊天记忆会一直说「还正吃着」。
            if not order_lines:
                meals = [m for m in s.get("meals", []) if isinstance(m, dict)]
                for m in meals[-3:]:
                    try:
                        base_at = float(m.get("gift_at") or m.get("at") or 0)
                        age = now - base_at
                    except (TypeError, ValueError):
                        continue
                    if not (0 <= age <= 10800):
                        continue
                    _amin = max(0, int(age // 60))
                    if _amin < 1:
                        _age = "不到 1 分钟"
                    elif _amin < 60:
                        _age = f"约 {_amin} 分钟"
                    else:
                        _h, _m = divmod(_amin, 60)
                        _age = f"约 {_h} 小时" + (f" {_m} 分钟" if _m else "")
                    _after = str(m.get("ordered_after") or "").strip()
                    _after_txt = f"下单时{self._owner_title()}说「{_after}」。" if _after else ""
                    order_lines.append(
                        f"「{m.get('food', '外卖')}」{_age}前已经吃完了（{self._payer_label(m)}），"
                        f"现在不在吃；别再说正吃着/还差一口。{_after_txt}"
                    )


            # 外卖/吃饭状态只在「状态变了」或「主人刚好聊到吃」时才挂到提示词上，
            # 不然正在吃的那几十分钟里每句都带「还剩小半碗」，像复读机。
            order_sig = self._orders_sig(s)
            _txt = _message_text(event) if event is not None else ""
            food_words = ("吃", "喝", "饿", "饱", "外卖", "饭", "面", "汤", "煮", "到了", "拿", "好了没", "送来", "尝", "点", "请")
            wants_food = any(w in _txt for w in food_words) or any(
                (o.get("food") or "") and (o.get("food") or "") in _txt
                for o in s.get("orders", [])
            )
            if order_lines and (order_sig != s.get("order_hint_sig") or wants_food):
                lines.extend(order_lines)
            _food_fact = self._heart_food_text(s, now)
            if wants_food:
                lines.append(
                    "【吃饭事实】" + _food_fact
                    + " 吃没吃、正在吃什么以这行为准；没记录的食物别说是自己吃过了，"
                    "已经说过吃了的别紧接着又改口说没吃。"
                )
            else:
                # 就算这轮没聊到吃，也带一条最短事实，防止她聊别的事时顺口编“我吃了/我没吃”。
                lines.append(
                    "【吃饭事实】" + _food_fact
                    + " 吃没吃、正在吃什么以这行为准；没记录的食物别说是自己吃过了。"
                )
            _warn = s.get("order_claim_warn")
            if isinstance(_warn, dict) and now - float(_warn.get("at", 0) or 0) <= 30 * 60:
                lines.append(
                    "【下单核对】你刚才说已经点了/买了/外卖到了/拿到了，但记录里没有对应订单或送到记录；"
                    "别把它当成已经发生，照实际情况说（想吃就真点，等送到再说到了）。"
                )
                s["order_claim_warn"] = None
            s["order_hint_sig"] = order_sig

            # 她正在做的事（去洗澡/睡觉/出门这类）：每轮都给一条短状态，
            # 不只刚开始或问到时才提；不然聊两句她容易忘了还在洗/还在写，提前说做完。
            doing = self._doing_now(s)
            if doing and not active_job(s):
                left = max(1, round((float(doing.get("until", now)) - now) / 60))
                started = float(doing.get("started", now) or now)
                begin = time.strftime("%H:%M", time.localtime(started))
                min_until = float(doing.get("min_until", 0.0) or 0.0)
                extra = ""
                block_until = min_until - DOING_FINISH_GRACE_SEC
                if block_until > now:
                    need = max(1, int(round((block_until - now) / 60)))
                    extra = f"，至少还要约 {need} 分钟才算做完"
                if float(s.get("doing_early_ts", 0.0) or 0.0) >= started:
                    extra += "；刚才提前说做完不算数，现在仍在做"
                lines.append(
                    f"【状态】正在做：{doing.get('what', '忙')}（{begin} 开始，"
                    f"{self._elapsed_text(started, now)}，还剩约 {left} 分钟{extra}）；"
                    "只作背景，还在过程中，别提前说做完。"
                )
                s["doing_note_sig"] = f"{doing.get('what')}:{int(float(doing.get('until', now) or 0))}"
            play = s.get("play")
            if isinstance(play, dict) and play.get("toy"):
                psig = f"{play.get('toy')}:{int(float(play.get('since', now) or now))}"
                play_words = ("玩", "拼", "玩具", "多久", "钟头", "小时", "分钟", "刚", "开始", "完", "停")
                if psig != s.get("play_note_sig") or any(w in _txt for w in play_words):
                    since = float(play.get("since", now) or now)
                    begin = time.strftime("%H:%M", time.localtime(since))
                    lines.append(
                        f"【状态】正在玩：{play.get('toy')}（{begin} 开始，"
                        f"{self._elapsed_text(since, now)}，还没放下）"
                    )
                    s["play_note_sig"] = psig
            wk = s.get("workout")
            if isinstance(wk, dict):
                wsig = f"{wk.get('kind')}:{int(float(wk.get('until', now) or 0))}"
                exercise_words = ("运动", "跑", "跳", "游泳", "羽毛", "骑", "舞", "瑜伽", "散步", "走", "健身",
                                  "体重", "瘦", "多久", "钟头", "小时", "分钟", "刚", "开始", "做完", "完成")
                if wsig != s.get("workout_note_sig") or any(w in _txt for w in exercise_words):
                    left = max(1, round((float(wk.get("until", now)) - now) / 60))
                    started = float(wk.get("started", now) or now)
                    begin = time.strftime("%H:%M", time.localtime(started))
                    lines.append(
                        f"【状态】正在运动：{wk.get('kind', '运动')}（{begin} 开始，"
                        f"{self._elapsed_text(started, now)}，还剩约 {left} 分钟）"
                    )
                    s["workout_note_sig"] = wsig

            exercise_words3 = ("运动", "跑", "跳", "游泳", "羽毛", "骑", "舞", "瑜伽", "散步", "走", "健身", "平板", "篮球", "锻炼", "瘦", "体重")
            if not isinstance(wk, dict) and any(w in _txt for w in exercise_words3):
                lines.append(
                    "【运动】可以调 workout 去做，项目有：" + "、".join(EXERCISE_KINDS)
                    + "（慢跑、骑行、走路、健身、快走这些叫法也算），时长自己定。"
                )

            _unfinished = [x for x in (s.get("unfinished") or []) if isinstance(x, dict) and x.get("what")]
            if _unfinished:
                _issue_words = ("烦", "生气", "气死", "做不出", "不会做", "卡住", "题", "作业",
                                "没做完", "继续", "接着", "放弃", "不做了", "不想做", "拼图")
                _hit_unfinished = any(w in _txt for w in _issue_words) or any(
                    str(x.get("what") or "")[:4] and str(x.get("what") or "")[:4] in _txt for x in _unfinished
                )
                if _hit_unfinished:
                    _bits = []
                    for x in _unfinished[-5:]:
                        _f = self._frustration_now(x, now)
                        _lbl = self._frustration_label(_f)
                        _bits.append(
                            f"{x.get('what')}（试了 {int(x.get('attempts', 0) or 0)} 次"
                            + (f"，{_lbl}" if _lbl else "")
                            + "）"
                        )
                    lines.append(
                        "【没做完】之前放着的事：" + "、".join(_bits)
                        + "；要不要接着做、先放着还是彻底不做，她自己定。"
                    )

            _wish_txt = self._wish_summary(s, "wishes", "")
            _ref_txt = self._wish_summary(s, "refusals", "")
            if _wish_txt or _ref_txt:
                _bits = []
                if _wish_txt:
                    _bits.append(f"你想做：{_wish_txt}")
                if _ref_txt:
                    _bits.append(f"你不想做/拒绝过：{_ref_txt}")
                lines.append(
                    "【意愿】" + "；".join(_bits) + "。不想做可以拒绝，不必勉强。"
                )

            _al = s.get("auto_life") if isinstance(s.get("auto_life"), dict) else {}
            _last_act = str(_al.get("last_activity") or "").strip()
            if _last_act and any(w in _last_act for w in ("作业", "卷子", "复习", "数学", "英语", "基础题", "学习")):
                _tt = self._owner_title()
                lines.append(
                    f"【提醒】你最近自己在做：{_last_act}；这是你自己的任务，不是{_tt}的。"
                    f"不要问{_tt}「你卷子/作业赶得怎么样」，也不要把你的安排说成{_tt}的。"
                )
            if s.get("owner_no_homework"):
                _tt = self._owner_title()
                lines.append(
                    f"【提醒】{_tt}不做卷子/作业；卷子、作业是你自己的，别问{_tt}「你卷子/作业赶得怎么样」。"
                )

            done = s.get("doing_done")
            if isinstance(done, dict) and not doing:
                age = now - float(done.get("at", 0) or 0)
                if 0 <= age <= 600:
                    _mins = done.get("minutes")
                    _tail = f"（用了约 {int(_mins)} 分钟）" if _mins not in (None, "") else ""
                    lines.append(f"【状态】刚做完：{str(done.get('what') or '那件事')}{_tail}")
                    s["doing_done"] = None
                elif age > 600:
                    s["doing_done"] = None

            # 先看「上一次说话到现在过了多久」，再看这条消息——顺序反了就一直觉得刚聊过。
            idle = self._idle_now(s)
            s["idle_snapshot"] = idle
            spoke_now = False
            if event is not None:
                try:
                    _sid = await _sender_id(event)
                    _txt = _message_text(event)
                    if _sid in self.owner_ids and _txt:
                        self._touch_talk(s, _txt)
                        spoke_now = True
                except Exception:
                    pass
            noted_level = int(s.get("idle_noted_level", 0) or 0)
            noted_at = float(s.get("idle_noted_at", 0) or 0)
            # 只在主人真的发消息时才提「多久没说话」；主动发消息（event=None）时别提，
            # 不然每次主动说话都带同一句，她会一直重复「回来抱我一下」。
            if event is not None and idle["text"] and (idle["level"] > noted_level or now - noted_at >= 3600):
                # 只报「多久没说话」这个事实，怎么说她自己定，不替她写台词
                lines.append(idle["text"])
                if spoke_now:
                    s["idle_noted_level"] = 0
                    s["idle_noted_at"] = 0
                else:
                    s["idle_noted_level"] = idle["level"]
                    s["idle_noted_at"] = now

            # 节日当天只提醒一次（当天第一条消息），说完就不再念，别一天到晚挂嘴边；
            # 天气/家具坏了这些不塞，想查的话她自己调 weather_status / furniture_status。
            fest = festival_today()
            if fest and s.get("festival_remind") != _today():
                acts = "；".join(fest.get("acts") or [])
                tip = f"（{acts}）" if acts else ""
                lines.append(f"【节日】今天是{fest['name']}{tip}，记得跟主人提一句；提过就够，别一天到晚重复同一个节日。")
                s["festival_remind"] = _today()

            # 如果最近几条回复里同一句反复出现（不管是谁塞的），直接点出来让她换一句。
            _rep = self._repeat_sentence(req, event)
            if _rep:
                lines.append(
                    f"【别重复】你最近几轮反复提到「{_rep}」，这轮别再绕着这件事说，"
                    f"同义改写也算重复；换个话题，或者直接答主人刚说的。"
                )

            # 天气：平时不每轮塞（免得她翻来覆去提天气），但主人聊到天气/出门/上学/运动这些时，
            # 给一份今天的准确天气，免得她拿记忆里旧的「零下七度」来说。
            wx_words = ("天气", "气温", "温度", "冷", "热", "下雨", "下雪", "雨", "雪", "伞",
                        "刮风", "风", "雾", "出门", "路上", "上学", "放学", "回家", "上课", "下课",
                        "穿", "外套", "羽绒", "冻", "冰", "晴", "阴", "运动")
            if any(x in _txt for x in wx_words):
                await self._refresh_live_weather(s)
                _w = self._weather_now(s)
                _src = f"（实时：{_w.get('place') or '本地'}）" if _w.get("source") == "live" else ""
                lines.append(
                    f"【天气】今天{_src}{_w['kind']}，{_w['low']}～{_w['high']}℃，现在约 {_w['now']}℃；"
                    f"以这条为准，别用记忆里旧的温度。"
                )

            # 说到安排 / 在做什么 / 手札时，告诉她有这些自己的工具；平时不塞
            note_words = ("干嘛", "做什么", "计划", "打算", "日程", "安排", "手札", "日记",
                          "无聊", "闲", "写点", "记录", "没做完", "继续", "接着", "放下", "放弃",
                          "烦", "生气", "气死", "做不出", "不会做",
                          "想做", "想干", "喜欢", "不喜欢", "讨厌", "不想", "愿意", "拒绝", "答应",
                          "帮我", "让我", "要求", "强迫")
            if any(x in _txt for x in note_words):
                lines.append(
                    "【自己的事】可以用 plan_add 记打算、plan_status 看日程、plan_done 标记做完；"
                    "write_journal 写手札、read_journal 翻最近的手札；"
                    "resume_doing 可以接着做之前放到一半的事，drop_unfinished 可以彻底不做；"
                    "wish_add 记你想做的事，refuse_doing 可以拒绝不想做/不喜欢的事"
                    "（主人要求或日程安排也可以拒绝），allow_doing 可以改主意，wish_done 标做完。"
                )

            # 家具/舒服值不每轮塞进提示词——天天带着家具数说话，她会翻来覆去提家具；
            # 只有家具坏了这种事件才提一句，平时要问她可以调 furniture_status / life_status。
            # 称呼一直挂着，但只留一行；谁付钱这条只在有外卖/刚吃完时贴，
            # 免得跟外卖无关的聊天里也塞一大段、白占 token。
            _title = self._owner_title()
            if _title == "主人":
                legend = (
                    "【称呼/视角】提示词是写给你的：里面的「你」指小鱼你自己，"
                    "「主人」指用户；你说话时「我」指自己，「你」指用户。"
                )
            else:
                legend = (
                    f"【称呼/视角】提示词是写给你的：里面的「你」指小鱼你自己，「{_title}」指用户；"
                    f"你说话时「我」指自己，「你」指{_title}；称呼用户时一律叫「{_title}」，"
                    f"不要叫「主人」；提示词里写的「主人」也都是指{_title}。"
                )
            life_now = self._life_now_text(s, now)
            if not self._work_busy(s) and re.search(r'打工|兼职|上班|下班|工钱|工资|时薪|赚钱|赚币', _txt):
                lines.append('【打工】想不想做由你决定。用 life_work 查岗位、上下班，未开工不算工时，工资自动发，不另调 earn。'
                             if s.get('work_enabled', True) else '【打工】打工开关已关闭，没有新班次。')
            payer_rule = (
                "主人主动说「我请 / 我给你点 / 点份 / 点个 / 来份」，"
                "或应下「行，点份…」时，这单算主人请；"
                "主人说「你自己点 / 花你自己的钱 / 算你请」时，花小鱼自己的钱。"
            )
            say_rule = ("【说法】舒服、饱腹、开心、手头钱这些不用报数字，用你自己的话说就行；"
                        "工具里给的只是状态参考，怎么说你定。"
                        "【别编】吃没吃、谁点的以【外卖提醒】里的状态为准；没有正在吃的记录就别自己说还在吃，"
                        "已经吃完了就别说还差一口；谁点的一律照实说。"
                        "【别复读】吃/喝完了、正在做、刚做完、小约定、惊喜这些，主人没问就别主动报；"
                        "同一件事换个说法反复说也算重复。"
                        "【旧手札】手札里写的『等你回 / 你没回我』是当时；"
                        "现在主人已经在回你，就按现在算，别拿旧话当现在他没回。"
                        "【做题赚币】自己在做算式题时，可以用 submit_answer 把题和你算的答案交上来；"
                        "算式当场批，非算式题需要主人给标准答案(expected)。答对 +15 币，"
                        "每天最多 10 道发币，重复题不重复发；别编题/编答案。"
                        "【下单核对】有没有点外卖/买没买/到没到，以【外卖提醒】和真实订单为准；"
                        "没有订单别说已经点了/买了/到了。")
            # 谁付钱这条只在有外卖或主人提到点单时才贴，平时省 token
            _pay_hint = payer_rule if (
                s.get("orders") or wants_food or "点" in _txt or "请" in _txt
            ) else ""
            notes = "【外卖提醒】" + life_now + legend + self._home_scene() + self._self_task_rule() + _pay_hint + say_rule
            if lines:
                notes += " " + " ".join(lines)
            # 动态内容（时间、倒计时、本轮订单）作为临时内容部件挂在请求上，
            # 不写 system_prompt：改 system_prompt 每轮都变，会把提示词缓存打散。
            _push_temp_note(req, notes)
            # _tick 可能刚好把外卖结算完，这里必须落盘，不能提前 return。
            self._persist_state()
        except Exception:
            pass

    @llm_tool(name="order_food")
    async def t_order(self, event: AstrMessageEvent, food: str = "", ingredients: str = "",
                      payer: str = "", raw: bool = False):
        """用币点外卖。默认花她自己的钱；主人说「我请客」「我给你点」「我付」时，
        payer 填 owner，从主人钱包扣，别花她的钱。

        外卖有两种：默认是送做好的，拿到就能吃；raw=True 是生的，送到后要自己煮（cook）才能吃，
        价格按七折算。只有菜能点生的（饭、面、菜、肉、鱼、火锅、烤串……）；
        奶茶、饮料、零食、甜品只能点做好的。

        送到后她会自己拿、自己吃；pickup / eat 只用来手动催。

        称呼：主人=用户，小鱼=你。主人主动说「我给你点 / 我请 / 点份 / 点个 / 来份」，
        或应下「行行行点份」时，payer 填 owner；主人说「你自己点 / 花你自己的钱 / 算你请 /
        你请」时填 fish。

        点火锅或麻辣烫时，要自己挑食材，填进 ingredients：3-10 样，用「、」隔开。
        比如「肥牛、毛肚、虾滑、金针菇、生菜、宽粉」，价格按食材算；
        空的会按默认搭配。可选食材有肥牛、毛肚、黄喉、鸭肠、虾滑、酥肉、
        牛肉丸、鱼丸、蟹棒、鸭血、鹌鹑蛋、宽粉、方便面、年糕、金针菇、香菇、
        木耳、藕片、土豆、冬瓜、娃娃菜、生菜、豆皮、腐竹、番茄、玉米……

        如果提示买不起，就照实说买不起。

        想吃就点，不吃也行；几点吃她自己定，插件不卡饭点。

        Args:
            food(string): 想吃的，比如 炸鸡、牛肉面、麻辣烫、火锅
            ingredients(string): 火锅/麻辣烫的食材，用「、」隔开
            payer(string): 谁付钱。主人请客填 owner，她自己买填 fish
            raw(boolean): 要不要生的自己煮。true=生的，false=送做好的
        """
        s = self.state
        self._tick(s)
        name = (food or "").strip()
        if not name:
            self._persist_state()
            return ("要点什么？")
        for_cat = is_cat_food(name)
        sid = await _sender_id(event)
        text = _message_text(event)
        want_owner = str(payer or "").strip().lower() in ("owner", "主人", "我请", "我付", "请客")
        if sid in self.owner_ids:
            # 主人明说「你自己点 / 算你请 / 花你的钱」时，模型就算填了 owner 也不扣主人钱包。
            if any(w in text for w in _FISH_PAY_HINTS):
                want_owner = False
            elif _owner_wants_to_pay(text):
                want_owner = True
        if want_owner and sid not in self.owner_ids:
            self._persist_state()
            return ("这单得主人请才行，别人请不了。")
        base = next((b for b in CUSTOM_BASES if b in name), None)
        picked = []
        if base and (ingredients or "").strip():
            picked, price, gain = custom_lookup(base, ingredients)
            name = custom_name(base, picked)
        else:
            price, gain = lookup(name)
        # 奶茶、饮料、零食这些不用自己做：就算说要生的，也按做好的送。
        raw = bool(raw) and not for_cat and is_cookable(name)
        if raw:
            price = max(1, int(round(price * RAW_RATE)))
        if want_owner:
            if int(s.get("owner_coins", 0)) < price:
                self._persist_state()
                return (f"主人钱包只有 {s.get('owner_coins', 0)} 币，这单要 {price}。")
            s["owner_coins"] = int(s.get("owner_coins", 0)) - price
            self._ledger(s, "out", price, "主人", "主人请的", name)
            paid_by = "owner"
            spent = {"self": 0, "from_owner": 0}
        else:
            if s["coins"] < price:
                self._persist_state()
                return (f"买不起：{name} 要 {price} 币，{_money_feel(s['coins'])}。")
            _paid, spent = self._spend_fish(s, price, name)
            paid_by = "fish"
        order = {
            "id": f"o{time.time_ns()}",
            "food": name, "price": price, "gain": gain,
            "at": time.time(),
            "eta": time.time() + DELIVERY_MINUTES * 60, "done": False,
            "paid_by": paid_by,
            "spent": spent,
            "for_cat": for_cat,
            "ingredients": picked,
            "custom_base": base or "",
            "raw": raw,
            "ordered_after": str(text or "")[:100] if sid in self.owner_ids else "",
        }
        s["orders"].append(order)
        self._schedule_delivery(order)
        self._persist_state()
        who = "给米的" if for_cat else ("主人请的" if paid_by == "owner" else "你自己买的")
        balance = s["owner_coins"] if paid_by == "owner" else s["coins"]
        tail = "，是生的，到了要自己煮（cook）" if raw else ""
        return (
            f"已下单：{name}（{who}），{price} 币，{_money_feel(balance, 'owner' if paid_by == 'owner' else 'fish')}，"
            f"约 {DELIVERY_MINUTES} 分钟后送达{tail}"
        )

    @llm_tool(name="bring_food")
    async def t_bring(self, event: AstrMessageEvent, food: str = "", for_cat: bool = False):
        """主人自己带东西来给她/米，不是点外卖：不扣钱、不用等配送，标签写「主人带的」。

        主人说「给你带了糖炒栗子」「我带回来了烤红薯」「给米带了猫条」时调用；
        不认识的菜也能带，直接用 bring_food。主人只是说「我给你点/我请」不算带。

        Args:
            food(string): 带了什么，比如 糖炒栗子、烤红薯、猫条
            for_cat(boolean): 是不是给米带的
        """
        sid = await _sender_id(event)
        if sid not in self.owner_ids:
            return "只有主人能自己带东西来。"
        s = self.state
        self._tick(s)
        name = (food or "").strip()
        if not name:
            self._persist_state()
            return "带了什么？"
        # 自动识别刚记过一次的同一句话，模型再调 bring_food 时不要再记一遍
        _text = _message_text(event)
        _key = f"{_today()}|{_text.strip()[:60]}"
        _seen = s.get("brought_auto") or {}
        if _text and _seen.get("key") == _key and time.time() - float(_seen.get("at", 0) or 0) < 120:
            self._persist_state()
            return f"主人刚才自己带了{_seen.get('food') or name}来，已经记下了。"
        order = self._add_brought(s, name, bool(for_cat) or is_cat_food(name))
        self._persist_state()
        if order["for_cat"]:
            return f"主人自己带了{name}来，是给米的，不是外卖，不用等配送。"
        return f"主人自己带了{name}来，不是外卖，不用等；已经在她手上，{AUTO_EAT_MINUTES} 分钟后她自己会吃。"

    @llm_tool(name="owner_pay_back")
    async def t_owner_pay_back(self, event: AstrMessageEvent, food: str = ""):
        """主人说「这单算我请的」「记账」「补请」时调用：把最近一笔她自己付的外卖
        改成主人付，从主人钱包把饭钱退给她。

        如果只是下单前说「我给你点」，不要用这个，直接 order_food 的 payer=owner。

        Args:
            food(string): 哪一单；不填就找最近一笔她自己付的
        """
        sid = await _sender_id(event)
        if sid not in self.owner_ids:
            return ("补记账得主人点头才行。" if sid else "认不出你是谁，补不了。")
        s = self.state
        self._tick(s)
        ok, price, msg = self._refund_latest_fish_paid(s, food)
        self._persist_state()
        return msg

    @llm_tool(name="pickup")
    async def t_pickup(self, event: AstrMessageEvent):
        """外卖送到之后，去把外卖拿回来。只有「已送到」的才能拿；拿完再调 eat 吃。

        返回「拿到了」才算真拿到；主人问起时照实说拿没拿到。
        """
        s = self.state
        self._tick(s)
        for o in s["orders"]:
            if o.get("arrived") and not o.get("picked") and not o.get("done"):
                o["picked"] = True
                o["picked_at"] = time.time()
                if o.get("for_cat"):
                    o["auto_feed_at"] = time.time() + AUTO_EAT_MINUTES * 60
                    self._persist_state()
                    return f"拿到了给米的：{o['food']}。过一会儿喂米。"
                if o.get("raw") and not o.get("cooked"):
                    self._persist_state()
                    return (f"拿到了生的「{o['food']}」（{self._payer_label(o)}）。"
                            f"得自己煮，调 cook。")
                o["auto_eat_at"] = time.time() + AUTO_EAT_MINUTES * 60
                self._persist_state()
                return f"拿到了：{o['food']}（{self._payer_label(o)}）。过一会儿自己吃。"
        for o in s["orders"]:
            if o.get("eating") and not o.get("done"):
                left = max(1, round((float(o.get("eat_ready", 0)) - time.time()) / 60))
                self._persist_state()
                return f"「{o['food']}」正在吃，还要约 {left} 分钟。"
        for o in s["orders"]:
            if o.get("picked") and not o.get("done"):
                if o.get("for_cat"):
                    return f"已经拿到了给米的：{o['food']}，过一会儿喂米。"
                if o.get("cooking"):
                    left = max(1, round((float(o.get("cook_ready", 0)) - time.time()) / 60))
                    return f"「{o['food']}」正在煮，还要约 {left} 分钟。"
                if o.get("raw") and not o.get("cooked"):
                    return f"已经拿到了生的「{o['food']}」，得先煮（调用 cook）。"
                return f"已经拿到了：{o['food']}（{self._payer_label(o)}），吃吧（调用 eat）。"
        p = [o for o in s["orders"] if not o.get("arrived") and not o.get("done")]
        if p:
            left = max(1, round((p[0]["eta"] - time.time()) / 60))
            self._persist_state()
            return f"还没到，还有大约 {left} 分钟。到了再去拿。"
        self._persist_state()
        return "没有在路上的外卖，也没有待拿的。"

    @llm_tool(name="deliver")
    async def t_deliver(self, event: AstrMessageEvent):
        """旧名字，等同 pickup：去看看/去拿外卖，不会直接吃掉。拿到后要再调 eat。"""
        return await self.t_pickup(event)

    @llm_tool(name="cook")
    async def t_cook(self, event: AstrMessageEvent, food: str = ""):
        """把拿到手的生鲜外卖煮一下：煮好还要等一会儿才吃，煮的时间看食材。

        只有生鲜（raw）的单子需要这一步；已经做好的不用煮。
        """
        s = self.state
        self._tick(s)
        if food:
            for o in s["orders"]:
                if (o.get("cooking") and not o.get("done") and food in o.get("food", "")):
                    left = max(1, round((float(o.get("cook_ready", 0)) - time.time()) / 60))
                    self._persist_state()
                    return f"「{o['food']}」正在煮，大约还要 {left} 分钟。"
        target = None
        for o in s["orders"]:
            if (o.get("picked") and o.get("raw") and not o.get("cooked")
                    and not o.get("cooking") and not o.get("done")
                    and not o.get("for_cat")
                    and (not food or food in o.get("food", ""))):
                target = o
                break
        if target is None:
            for o in s["orders"]:
                if o.get("raw") and not o.get("done") and not o.get("picked"):
                    self._persist_state()
                    return "生鲜还没拿到手，送到后先去拿（pickup），拿到再煮。"
            for o in s["orders"]:
                if o.get("raw") and o.get("cooked") and not o.get("eating") and not o.get("done"):
                    self._persist_state()
                    return f"「{o['food']}」已经煮好了，直接调 eat 就行。"
            self._persist_state()
            return "手上没有需要煮的生鲜外卖。"
        mins = self._start_cooking(target)
        self._persist_state()
        return (f"开始煮「{target['food']}」，大约 {mins} 分钟；煮好会自己端来吃，"
                f"现在别急着调 eat。")

    @llm_tool(name="eat")
    async def t_eat(self, event: AstrMessageEvent):
        """开始吃已经拿到手的外卖。吃是要花时间的：正餐约 15 分钟、大菜 25 分钟、
        零食 3 分钟、饮料 2 分钟。饱腹会随着吃的过程一点点涨，吃到一半就加一半，
        吃完才补齐；没吃完不能重复调 eat。

        没拿到的不能吃，先调 pickup。
        """
        s = self.state
        self._sync_wallet()
        self._ensure_wallet(s)
        finished = self._advance_eating(s)
        if finished:
            o = finished[-1]
            self._persist_state()
            return (f"吃完了：{o['food']}（{self._payer_label(o)}），"
                    f"{_satiety_feel(s['satiety'])}")
        self._tick(s)
        for o in s["orders"]:
            if o.get("eating") and not o.get("done"):
                left = max(1, round((float(o.get("eat_ready", 0)) - time.time()) / 60))
                self._persist_state()
                return (f"还在吃「{o['food']}」，大约还要 {left} 分钟，"
                        f"{_satiety_feel(self._satiety_now(s))}。")
        for o in s["orders"]:
            if o.get("for_cat") and o.get("picked") and not o.get("done"):
                self._persist_state()
                return "这是给米的，不是给你吃的，过一会儿会喂米。"
        for o in s["orders"]:
            if o.get("cooking") and not o.get("done"):
                left = max(1, round((float(o.get("cook_ready", 0)) - time.time()) / 60))
                self._persist_state()
                return f"「{o['food']}」还在煮，大约还要 {left} 分钟，煮好才能吃。"
        for o in s["orders"]:
            if (o.get("picked") and o.get("raw") and not o.get("cooked")
                    and not o.get("done") and not o.get("for_cat")):
                self._persist_state()
                return f"「{o['food']}」还是生的，得先煮（调用 cook），不能直接吃。"
        target = None
        for o in s["orders"]:
            if o.get("picked") and not o.get("done") and not o.get("for_cat"):
                target = o
                break
        if target is None:
            for o in s["orders"]:
                if o.get("arrived") and not o.get("done") and not o.get("for_cat"):
                    self._persist_state()
                    return f"「{o['food']}」送到了，但还没拿。先调 pickup 去拿，再吃。"
            self._persist_state()
            return "手上没有拿到的外卖。"
        now = time.time()
        mins = self._start_eating(target, now)
        self._persist_state()
        return (f"开始吃「{target['food']}」（{self._payer_label(target)}），"
                f"大约 {mins} 分钟吃完，饱腹会边吃边涨；别急着说吃完了。")

    @llm_tool(name="topup")
    async def t_topup(self, event: AstrMessageEvent, amount: float = 0, note: str = ""):
        """主人给你转币。只有主人这句话里明确说「给你 X 币」「转你 X」才能调；
        他说「给你买」「想要什么」只是答应买，钱没到账，不要调，也不要自己加钱。

        Args:
            amount(number): 转多少
            note(string): 备注
        """
        sid = await _sender_id(event)
        if sid not in self.owner_ids:
            return ("币只能主人给。" if sid else "认不出你是谁，币给不了。")
        text = _message_text(event)
        allowed, said = _explicit_gift(text)
        key = f"{_today()}|{text.strip()[:60]}"
        auto = (self.state or {}).get("gift_auto") or {}
        if auto.get("key") == key:
            return f"主人这 {auto.get('amount', 0)} 币已经自动到账了，别再记一遍。"
        if not allowed:
            return ("主人这条消息没说要给你钱，不能自己拨。"
                    "他说「给你买」也不算发钱；等他说「给你 X 币」「转你 X」再调 topup。")
        s = self.state
        self._tick(s)
        # 主人话里写了金额就按他说的来，别自己改
        a = int(said) if said else int(max(1, min(99999, amount or 0)))
        ok, why = self._gift(s, a, note, notify=False)
        if not ok:
            self._persist_state()
            return why
        self._persist_state()
        return (f"到账 {a} 币，{_money_feel(s['coins'])}" + (f"，备注：{note}" if note else ""))

    @llm_tool(name="life_report")
    async def t_report(self, event: AstrMessageEvent):
        """报账：余额、今天花了多少、吃了什么、饱腹度。"""
        s = self.state
        self._tick(s)
        t = _today()
        todays = [m for m in s["meals"] if time.strftime("%Y-%m-%d", time.localtime(m["at"])) == t]
        # 「今天花」只算她自己掏的；主人请客的单独写，不然报账会把别人的钱记在自己头上。
        own = [m for m in todays if m.get("paid_by", "fish") == "fish"]
        spent = sum(m["price"] for m in own)
        treat = sum(m["price"] for m in todays) - spent
        earned = sum(e["amount"] for e in s["earn"] if time.strftime("%Y-%m-%d", time.localtime(e["at"])) == t)
        allowance_today = sum(x['amount'] for x in s.get('ledger', []) if x.get('note') == '每日零花'
                              and x.get('dir') == 'in' and time.strftime('%Y-%m-%d', time.localtime(x['at'])) == t)
        quiz = self._quiz_today(s)
        qn = len(quiz)
        pn = len([it for it in quiz if it.get("paid", True)])
        money_line = (
            f"{self._wallet_detail_text(s)}；今天工钱 {earned}（含计时打工 {self.work_status({})['today']}）+ 每日零花 {allowance_today}；"
            f"今天自己花 {spent}（{len(todays)} 顿）"
        )
        if treat:
            money_line += f"，主人请了 {treat}"
        lines = [
            money_line,
            ("今天吃了：" + "、".join(
                f"{m['food']}{m['price']}" + ("（主人请的）" if m.get("paid_by") == "owner" else "")
                for m in todays)) if todays else "今天还没吃",
            f"今天批了 {qn} 道，发币 {pn} 道，做题收入 {pn * QUIZ_REWARD}（发币上限 {QUIZ_DAILY_MAX} 道/天）",
            f"{_satiety_feel(self._satiety_now(s))}",
        ]
        self._persist_state()
        return ("\n".join(lines))

    @llm_tool(name="submit_answer")
    async def t_submit_answer(self, event: AstrMessageEvent, question: str = "",
                              answer: str = "", expected: str = ""):
        """把题和你的答案一起交上来，当场判对错。批题不限次，发币一天只发 10 道。

        对错照判，币另算：今天的币发完了，题还是照批，只是这道不发币。

        Args:
            question(string): 原题，比如 3+5、12×7-9
            answer(string): 你算出来的答案
            expected(string): 标准答案，只有主人给了答案才填
        """
        s = self.state
        self._tick(s)
        q = (question or "").strip()
        a = (answer or "").strip()
        if not q or not a:
            self._persist_state()
            return "题和答案都要给我，不然判不了。"

        today = self._quiz_today(s)
        paid = [it for it in today if it.get("paid", True)]

        def log(is_paid: bool):
            s["quiz"].append({"at": time.time(), "q": q[:60], "a": a[:40], "paid": is_paid})
            s["quiz"] = s["quiz"][-500:]
            self._persist_state()

        ok, truth = _judge(q, a, expected)
        if ok is None:
            self._persist_state()
            return ("这题不是算式，我自己算不出来。让主人把标准答案带过来（expected），"
                    "我照着判；要不换一道能算的。")
        if not ok:
            log(False)
            return f"不对。标准答案是 {_fmt(truth)}，你写的是 {a}。重新算一遍。"

        qkey = _norm_q(q)
        if any(_norm_q(it.get("q", "")) == qkey and it.get("paid", True) for it in today):
            log(False)
            return f"对了，{q} = {_fmt(truth)}。这道今天发过币了，只批不发。"
        if len(paid) >= QUIZ_DAILY_MAX:
            log(False)
            return (f"对了，{q} = {_fmt(truth)}。今天 {QUIZ_DAILY_MAX} 道的币发完了，"
                    "这道只批不发，明天接着算。")

        self._add_fish(s, QUIZ_REWARD, "self", "做题")
        log(True)
        return (f"对了，{q} = {_fmt(truth)}，+{QUIZ_REWARD} 币，{_money_feel(s['coins'])}；"
                f"今天发币 {len(paid) + 1}/{QUIZ_DAILY_MAX} 道")

    @llm_tool(name='life_work')
    async def t_work(self, event: AstrMessageEvent, action: str = 'status', place: str = '', minutes: int = 60):
        """查看岗位、自己选择打工或提前下班。到店才开始计时，按实际工时自动入账，不重复领工钱。可以拒绝或不去。

        Args:
            action(string): status 查班次和开放岗位，start 上班，stop 提前下班，cancel 取消在途预约。
            place(string): 上班地点：电影院、咖啡店、便利店、书店、花店、集市。
            minutes(number): 计划工作分钟数，10 到 240，默认 60。
        """
        s = self.state
        self._tick(s)
        if action == 'status':
            view = self.work_status()
            jobs = '、'.join(f"{x['place']} {x['rate']}币/小时（最多{x['max_minutes']}分钟）" for x in view['positions']
                            if x['open'] and x['max_minutes'] >= 10)
            return (self._work_line(s, time.time()) + f"今天计时打工已到账 {view['today']} 币。"
                    + (('可选：' + jobs if jobs else '目前没有可选岗位。') if view['enabled'] else '已关闭接班。'))
        ident = (s.get('work_pending') or {}).get('id') if action == 'cancel' else (active_job(s) or {}).get('activity_id')
        return self.work_action(action, place=place, minutes=minutes, ident=ident)['message']

    @llm_tool(name="earn")
    async def t_earn(self, event: AstrMessageEvent, amount: float = 0, reason: str = ""):
        """只用来领主人明确奖励的其他工钱，计时打工不能用这个工具。

        只有主人这句话里提到工钱/奖励（比如「干得好，给你 20」「赚点币」）才能加；
        他没提钱，就只是干活，别自己发工钱。

        Args:
            amount(number): 赚多少
            reason(string): 为什么赚，比如 发了一条B站评论
        """
        sid = await _sender_id(event)
        if sid not in self.owner_ids:
            return ("工钱得主人点头才算。" if sid else "认不出你是谁，工钱给不了。")
        text = _message_text(event)
        if (self._work_busy(self.state) or is_work_text(reason) or is_work_text(text) or job_key(reason)
                or re.search('下班|时薪|工时|每小时|兼职工资', text + reason)):
            return '门店打工按实际工时自动结算，请用 life_work 查询，不用再领。'
        if _explicit_gift(text)[0]:
            return '这笔是转赠，不重复记为工钱。'
        if not _explicit_pay(text):
            return ("主人这句话没提工钱，这次只算干活，不加币。"
                    "等他明确说「给你 X 币」「这是工钱」再调 earn。")
        s = self.state
        self._tick(s)
        a = int(max(1, min(100, amount or 0)))
        self._add_fish(s, a, "self", reason[:40] or "干活")
        s["earn"].append({"amount": a, "reason": reason[:60], "at": time.time()})
        s["earn"] = s["earn"][-500:]
        self._persist_state()
        return (f"收入 {a} 币（{reason}），{_money_feel(s['coins'])}")

    # ---------- 玩具 ----------
    @llm_tool(name="toy_box")
    async def t_toy_box(self, event: AstrMessageEvent):
        """看看自己有哪些玩具、还能玩几次、现在在玩什么、开心多少。"""
        s = self.state
        self._tick(s)
        owned = s.get("toys") or {}
        lines = [f"{_joy_feel(self._joy_now(s))}；{_money_feel(s['coins'])}"]
        play = s.get("play")
        if play:
            lines.append(f"现在手上玩着「{play.get('toy')}」")
        have = []
        for item in TOY_ITEMS:
            entry = owned.get(item["name"]) or {}
            if not entry:
                continue
            uses = int(entry.get("uses", 0) or 0)
            if uses > 0:
                have.append(f"{item['name']}（还能玩 {uses} 次）")
            else:
                have.append(f"{item['name']}（用完了，{item['price']} 币再买一个）")
        lines.append("玩具：" + ("、".join(have) if have else "一个都没有"))
        self._persist_state()
        return "；".join(lines)

    @llm_tool(name="buy_toy")
    async def t_buy_toy(self, event: AstrMessageEvent, toy: str = "", payer: str = ""):
        """在玩具店买一样玩具。默认花她自己的钱；主人说「我给你买 / 我请」时 payer 填 owner。

        玩具是给自己玩的，买了以后要 play_toy 才会开始玩。

        Args:
            toy(string): 玩具名，比如 手账本、拼图、毛绒小熊、跳绳
            payer(string): 谁付钱。主人买填 owner，她自己买填 fish
        """
        s = self.state
        self._tick(s)
        item = lookup_toy(toy)
        if not item:
            self._persist_state()
            return ("店里没有「" + str(toy) + "」这样玩具。能买的有：" +
                    "、".join(i["name"] for i in TOY_ITEMS[:12]) + "……")
        sid = await _sender_id(event)
        text = _message_text(event)
        want_owner = str(payer or "").strip().lower() in ("owner", "主人", "我请", "我付", "请客")
        if sid in self.owner_ids:
            if any(w in text for w in _FISH_PAY_HINTS):
                want_owner = False
            elif _owner_wants_to_pay(text):
                want_owner = True
        if want_owner and sid not in self.owner_ids:
            self._persist_state()
            return "这样玩具得主人买才行。"
        ok, why = self._buy_toy(s, item["name"], "owner" if want_owner else "fish")
        self._persist_state()
        if not ok:
            return why
        left = s["owner_coins"] if want_owner else s["coins"]
        who = "主人买的" if want_owner else "你自己买的"
        return (f"买到了「{item['name']}」（{who}），{item['price']} 币，{_money_feel(left, 'owner' if want_owner else 'fish')}；"
                f"玩起来能让她开心一阵，想玩多久自己定。")

    @llm_tool(name="play_toy")
    async def t_play_toy(self, event: AstrMessageEvent, toy: str = ""):
        """想玩就玩：拿起一样玩具，开心立刻涨。没有时长限制，想玩多久、玩到什么时候停都她自己说了算。

        想换一样、或者玩腻了就调 stop_play 放下，别一直挂着「正在玩」。

        Args:
            toy(string): 玩哪样；不填就挑一个还能玩的
        """
        s = self.state
        self._tick(s)
        item = lookup_toy(toy) if toy else None
        if toy and not item:
            self._persist_state()
            return f"没有「{toy}」这样玩具。"
        if item and self._toy_left(s, item["name"]) <= 0:
            self._persist_state()
            return f"「{item['name']}」用完了，得再买一个（{item['price']} 币）。"
        if not item:
            for cand in TOY_ITEMS:
                if self._toy_left(s, cand["name"]) > 0:
                    item = cand
                    break
        if not item:
            self._persist_state()
            return "手上没有能玩的玩具，去玩具店买一个吧。"
        res = self._start_play(s, item["name"])
        self._persist_state()
        if not res:
            return "这会儿玩不了。"
        left = res[0]
        begin = time.strftime("%H:%M")
        return (f"从 {begin} 刚拿起「{item['name']}」，还没玩多久，{_joy_feel(self._joy_now(s))}。"
                f"还能玩 {left} 次。")

    @llm_tool(name="stop_play")
    async def t_stop_play(self, event: AstrMessageEvent):
        """把手上的玩具放下。玩够了自己决定停，不用等谁。"""
        s = self.state
        self._tick(s)
        was = s.get("play")
        name = self._stop_play(s)
        self._persist_state()
        if not name:
            return "现在没在玩。"
        if isinstance(was, dict) and was.get("since"):
            begin = time.strftime("%H:%M", time.localtime(float(was.get("since"))))
            return (f"把「{name}」收起来了（{begin} 到 {time.strftime('%H:%M')}，"
                    f"{self._elapsed_text(was.get('since'), time.time(), '玩了')}），{_joy_feel(self._joy_now(s))}。")
        return f"把「{name}」收起来了，{_joy_feel(self._joy_now(s))}。"

    # ---------- 节日 ----------
    @llm_tool(name="festival_status")
    async def t_festival_status(self, event: AstrMessageEvent):
        """今天是什么节日、该干什么、有什么节日限定能吃能买。"""
        s = self.state
        self._tick(s)
        f = festival_today()
        self._persist_state()
        if not f:
            return f"今天不是节日，就是普通的一天（{time.strftime('%m月%d日')}）。"
        acts = "、".join(f.get("acts") or [])
        foods = "、".join(f"{x[0]} {lookup(x[0])[0]}币" for x in _festival_goods("food"))
        furns = "、".join(f"{x[0]} {x[1]}币" for x in _festival_goods("furniture"))
        toys = "、".join(f"{x[0]} {x[1]}币" for x in _festival_goods("toys"))
        parts = [f"今天是{f['name']}。该做的：{acts}。"]
        if foods:
            parts.append(f"能吃：{foods}。")
        if furns:
            parts.append(f"能摆：{furns}。")
        if toys:
            parts.append(f"能玩：{toys}。")
        if "春节" in f["name"]:
            parts.append("可以给主人拜年说吉祥话，也可以大大方方讨个红包。")
        return "".join(parts)

    @llm_tool(name="time_sense")
    async def t_time_sense(self, event: AstrMessageEvent):
        """主人多久没说话了。"""
        s = self.state
        self._tick(s)
        idle = s.get("idle_snapshot") or self._idle_now(s)
        self._persist_state()
        if not idle["text"]:
            return "主人刚才还在说话。"
        return idle["text"]

    @llm_tool(name="time_now")
    async def t_time_now(self, event: AstrMessageEvent):
        """现在几点、星期几。"""
        s = self.state
        self._tick(s)
        self._persist_state()
        return self._clock_text()

    @llm_tool(name="weather_status")
    async def t_weather_status(self, event: AstrMessageEvent):
        """今天几号、什么季节、什么天气、现在多少度。

        下雨下雪天出门不方便，可以自己提一句；要不要带伞、穿厚点都由她自己说。
        """
        s = self.state
        self._tick(s)
        await self._refresh_live_weather(s)
        w = self._weather_now(s)
        self._persist_state()
        return (f"今天是{w['month']}月{w['day']}日，{w['season']}天。"
                f"{w['icon']}{w['kind']}，{w['low']}～{w['high']}℃，现在约 {w['now']}℃。")

    # ---------- 家具 ----------
    @llm_tool(name="furniture_status")
    async def t_furniture_status(self, event: AstrMessageEvent):
        """看看房间：舒服值多少、有哪些家具、还缺什么。"""
        s = self.state
        self._tick(s)
        room = s.get("furniture") or {}
        pieces = s.get("furniture_pieces") or []
        have = []
        for n, c in room.items():
            if int(c or 0) <= 0:
                continue
            lefts = [float(p.get("left", 0) or 0) for p in pieces if p.get("name") == n]
            left_days = round((sum(lefts) / len(lefts)) / 24.0, 1) if lefts else 0
            have.append(f"{n}×{c}（还剩约 {left_days} 天）")
        self._persist_state()
        spot = s.get("placement") or {}
        named = [f"{n}（{spot[n]}）" for n, _ in room.items() if spot.get(n)]
        extra = ("；她自己说过放哪：" + "、".join(named)) if named else ""
        grouped = []
        for where in ("客厅", "卧室", "厨房", "浴室", "装饰", "娱乐"):
            line = "、".join(
                f"{f['name']}{f['price']}"
                for f in FURNITURE
                if f.get("room") == where and int(room.get(f["name"], 0) or 0) == 0
            )
            grouped.append(f"{where}：{line if line else '都买过了'}")
        shop = "\n".join(grouped)
        return (f"{_comfort_feel(self._comfort_now(s))}；{_money_feel(s.get('coins', 0))}；手上有：" +
                ("、".join(have) if have else "还没有") +
                (f"；没买过的（价格）：\n{shop}" if shop else "；全都买过了") + extra)

    @llm_tool(name="buy_furniture")
    async def t_buy_furniture(self, event: AstrMessageEvent, furniture: str = "",
                              where: str = ""):
        """自己买一件家具，钱从她自己的币里扣，舒服值立刻涨。

        买完放哪儿、怎么摆都由她自己定，插件不规定；想说自己摆在哪就填 where，
        不想说就留空，不用解释、也不用先问主人。

        Args:
            furniture(string): 家具名，比如 懒人沙发、台灯、小地毯、书架、投影仪
            where(string): 她自己说的摆放位置，可空，比如「窗边」「床头」
        """
        s = self.state
        self._tick(s)
        item = lookup_furniture(furniture)
        if not item:
            self._persist_state()
            return ("没有这件家具。店里有的：" +
                    "、".join(f"{f['name']}（{f['price']} 币）" for f in FURNITURE))
        ok, msg, item = self._buy_furniture(s, item["name"], where)
        self._persist_state()
        return msg

    @llm_tool(name="sell_furniture")
    async def t_sell_furniture(self, event: AstrMessageEvent, furniture: str = ""):
        """不喜欢这件了就卖掉，按原价六折退钱，舒服值跟着减。

        Args:
            furniture(string): 家具名
        """
        s = self.state
        self._tick(s)
        item = lookup_furniture(furniture)
        if not item:
            self._persist_state()
            return "没有这件家具。"
        ok, msg, _ = self._sell_furniture(s, item["name"])
        self._persist_state()
        return msg

    @llm_tool(name="swap_furniture")
    async def t_swap_furniture(self, event: AstrMessageEvent, old: str = "", new: str = ""):
        """置换：把不喜欢的家具折给店里，补差价换一件新的。

        Args:
            old(string): 想换掉的家具
            new(string): 想换来的家具
        """
        s = self.state
        self._tick(s)
        a = lookup_furniture(old)
        b = lookup_furniture(new)
        if not a or not b:
            self._persist_state()
            return "这两件里有店里没有的。"
        ok, msg, _ = self._swap_furniture(s, a["name"], b["name"])
        self._persist_state()
        return msg

    # ---------- 花 ----------
    @llm_tool(name="flower_status")
    async def t_flower_status(self, event: AstrMessageEvent):
        """看看窗口那盆花：什么花、长到哪一步、今天浇没浇、还差几次开。"""
        s = self.state
        self._tick(s)
        info = self._flower_now(s)
        self._persist_state()
        if not info:
            return ("窗台还没种花。花种不贵，想种就自己去挑一盆："
                    + "、".join(f"{f['name']}{f['price']} 币" for f in FLOWERS) + "。")
        if info["bloomed"]:
            return f"{info['type']}已经开了，很好看；不用再浇了，想换一盆自己再种。"
        today = "今天浇过了" if info["watered_today"] else "今天还没浇"
        return (f"{info['type']}现在{info['stage_name']}（{info['waters']}/{info['need']}），"
                f"{today}；还差 {info['days_left']} 次水就开花。")

    @llm_tool(name="water_flower")
    async def t_water_flower(self, event: AstrMessageEvent):
        """给窗台的花浇一次水。她自己想浇就浇，一天只算一次；开花了就不用浇了。"""
        s = self.state
        self._tick(s)
        ok, msg, info = self._water_flower(s)
        self._persist_state()
        return msg

    @llm_tool(name="plant_flower")
    async def t_plant_flower(self, event: AstrMessageEvent, flower: str = ""):
        """自己买一盆花种上，花种从她自己的币里扣，不用问主人。

        窗台空着、或者想把开了的花换一盆时调用。

        Args:
            flower(string): 种哪种，比如 小雏菊、月季、向日葵、绣球、郁金香；不填挑最便宜的
        """
        s = self.state
        self._tick(s)
        spec = lookup_flower(flower) if flower else None
        if flower and not spec:
            self._persist_state()
            return ("没有这种花。能种的有："
                    + "、".join(f"{f['name']}（{f['price']} 币）" for f in FLOWERS))
        if not spec:
            spec = min(FLOWERS, key=lambda f: f["price"])
        ok, msg, spec = self._plant_flower(s, spec["name"])
        self._persist_state()
        if not ok:
            return msg
        return msg + f" 现在是{self._flower_now(s)['stage_name']}。"

    # ---------- 正在做的事 ----------
    @llm_tool(name="start_doing")
    async def t_start_doing(self, event: AstrMessageEvent, what: str = "", minutes: int = 20):
        """记下自己正在做的、要离开一会儿的事（洗澡、睡觉、出门、做饭这类）。

        Args:
            what(string): 做什么，比如 洗澡、睡觉、出门
            minutes(number): 大约要做多久，默认 20 分钟
        """
        s = self.state
        self._tick(s)
        if self._work_busy(s):
            return self._work_line(s, time.time())
        if is_work_text(what):
            return self.work_action('start', place=what, minutes=minutes)['message']
        doing = s.get("doing")
        if isinstance(doing, dict) and float(doing.get("until", 0) or 0) > time.time():
            left = max(1, round((float(doing.get("until", 0) or 0) - time.time()) / 60))
            self._persist_state()
            return f"现在正在{doing.get('what') or '忙'}，约还剩 {left} 分钟，先做完再换。"
        workout = s.get("workout")
        if isinstance(workout, dict) and float(workout.get("until", 0) or 0) > time.time():
            left = max(1, round((float(workout.get("until", 0) or 0) - time.time()) / 60))
            self._persist_state()
            return f"现在正在运动（{workout.get('kind') or '运动'}），约还剩 {left} 分钟，先运动完再说。"
        ref = self._find_desire(s.get("refusals"), what)
        if ref is not None:
            self._persist_state()
            return f"「{ref.get('what')}」你之前记成不想做了；不想做可以拒绝，真要做先用 allow_doing 清掉。"
        if self._looks_like_eating_activity(what):
            self._persist_state()
            return (
                "吃东西/喝东西不算普通的“正在做”：现在正在吃就用 eat 看进度，"
                "已经拿到手的用 eat 开始吃，还没拿到的先按真实流程拿/煮；"
                "没有吃饭记录不能说自己吃了。只是打算以后吃就用 plan_add / wish_add，"
                "别用 start_doing 记成正在吃，免得跟吃饭记录对不上。"
            )
        mins = self._start_doing(s, what, minutes)
        self._persist_state()
        return f"记下了：正在{str(what or '忙').strip()[:20]}，约 {mins} 分钟。"

    @llm_tool(name="end_doing")
    async def t_end_doing(self, event: AstrMessageEvent, finished: bool = True):
        """手里正在做的事：做完了，或者突然不想继续了，都可以结束「正在做」。

        做事有过程：还没到最短用时就调 finished=true 会不算完成，仍然算正在做；
        真的不想继续了可以随时 finished=false 停下。
        finished=false 表示半途不想做了：不会写手札、不会把日程标完成。
        不用等时间到，随时可以停。

        Args:
            finished(boolean): 默认 true=做完了；false=不想做了，半途停下
        """
        s = self.state
        self._tick(s)
        if active_job(s):
            return self.work_action('stop', ident=s['doing']['activity_id'])['message']
        if s.get('work_pending'):
            return '还在去打工的路上，要取消请用 life_work(action="cancel")。'
        doing = s.get("doing")
        if isinstance(doing, dict) and doing.get('movie'):
            return '电影还没散场，有急事请用 world_do 停止并说明原因。'
        what = str((doing or {}).get("what") or "")
        if finished and isinstance(doing, dict):
            now = time.time()
            min_until = float(doing.get("min_until", 0.0) or 0.0)
            block_until = min_until - DOING_FINISH_GRACE_SEC
            if block_until > now:
                need = max(1, int(round((block_until - now) / 60)))
                s["doing_early_ts"] = now
                s["doing_note_sig"] = ""
                self._persist_state()
                return (
                    f"「{what}」才刚开始，还在过程中（至少还要约 {need} 分钟才算做完）；"
                    "真不想继续了可以用 end_doing(finished=false) 停下。"
                )
        self._end_doing(s, finished=bool(finished))
        self._persist_state()
        if not what:
            return "现在没有正在做的事。"
        return (f"{what}做完了。" if finished else f"停下了，先把「{what}」放到一边，之后想继续再接着做。")

    @llm_tool(name="resume_doing")
    async def t_resume_doing(self, event: AstrMessageEvent, what: str = "", minutes: float = 20):
        """想起之前没做完、放在一边的事，回来接着做。

        what 填事情名字或编号；不填就列出没做完的事。

        Args:
            what(string): 要接着做哪件（编号或名字）
            minutes(number): 接着做多久，默认 20 分钟
        """
        s = self.state
        self._tick(s)
        if self._work_busy(s):
            return self._work_line(s, time.time())
        rows = [x for x in (s.get("unfinished") or []) if isinstance(x, dict) and str(x.get("what") or "").strip()]
        if not rows:
            self._persist_state()
            return "没有放到一半的事。"
        key = str(what or "").strip()
        if not key:
            self._persist_state()
            return "没做完的事有：" + "；".join(
                f"[{x.get('id')}] {x.get('what')}（试了 {int(x.get('attempts', 0) or 0)} 次，"
                f"之前约 {int(x.get('minutes') or 0)} 分钟，{self._frustration_label(self._frustration_now(x)) or '气消了'}）"
                for x in rows[-10:]
            )
        hit = None
        for x in reversed(rows):
            if str(x.get("id") or "") == key or key in str(x.get("what") or ""):
                hit = x
                break
        if hit is None:
            self._persist_state()
            return "没找到那件没做完的事。"
        ref = self._find_desire(s.get("refusals"), str(hit.get("what") or ""))
        if ref is not None:
            self._persist_state()
            return f"「{ref.get('what')}」你之前记成不想做了；不想做可以拒绝，真要做先用 allow_doing 清掉。"
        if self._looks_like_eating_activity(hit.get("what")):
            self._persist_state()
            return (
                "吃东西/喝东西不算没做完的普通事；真正吃没吃以吃饭记录为准，"
                "拿到食物后用 eat 开始吃，别把它当“正在做”接上。"
            )
        doing = s.get("doing")
        if isinstance(doing, dict) and float(doing.get("until", 0) or 0) > time.time():
            left = max(1, round((float(doing.get("until", 0) or 0) - time.time()) / 60))
            self._persist_state()
            return f"现在正在{doing.get('what') or '忙'}，约还剩 {left} 分钟；先把手头做完，或者先 end_doing(finished=false) 放一边。"
        workout = s.get("workout")
        if isinstance(workout, dict) and float(workout.get("until", 0) or 0) > time.time():
            left = max(1, round((float(workout.get("until", 0) or 0) - time.time()) / 60))
            self._persist_state()
            return f"现在正在运动（{workout.get('kind') or '运动'}），约还剩 {left} 分钟，先别换。"
        play = s.get("play")
        if isinstance(play, dict) and play.get("toy"):
            self._persist_state()
            return f"现在正在玩「{play.get('toy')}」，先 stop_play 放下，再接着做别的。"
        name = str(hit.get("what") or "")
        if is_work_text(name):
            return '打工不能重复恢复旧班次，请用 life_work 开新班。'
        try:
            mins = max(1, min(120, int(float(minutes or 20))))
        except (TypeError, ValueError):
            mins = 20
        s["unfinished"] = [x for x in rows if x is not hit]
        self._start_doing(s, name, mins)
        if hit.get("plan_id"):
            s["doing"]["plan_id"] = str(hit.get("plan_id"))
        s["doing"]["attempts"] = int(hit.get("attempts", 0) or 0)
        s["doing"]["frustration"] = self._frustration_now(hit)
        self._persist_state()
        return (f"接着做「{name}」，之前做了约 {int(hit.get('minutes') or 0)} 分钟、"
                f"已经试了 {int(hit.get('attempts', 0) or 0)} 次；先从 {mins} 分钟开始，不想做了随时停。")

    @llm_tool(name="drop_unfinished")
    async def t_drop_unfinished(self, event: AstrMessageEvent, what: str = ""):
        """决定彻底不做之前放到一半的事了：把它从「没做完」里拿掉。

        what 填编号或名字；不填会列出有哪些。
        """
        s = self.state
        self._tick(s)
        rows = [x for x in (s.get("unfinished") or []) if isinstance(x, dict)]
        if not rows:
            self._persist_state()
            return "没有放到一半的事。"
        key = str(what or "").strip()
        if not key:
            self._persist_state()
            return "没做完的事有：" + "；".join(f"[{x.get('id')}] {x.get('what')}" for x in rows)
        hit = None
        for x in reversed(rows):
            if str(x.get("id") or "") == key or key in str(x.get("what") or ""):
                hit = x
                break
        if hit is None:
            self._persist_state()
            return "没找到那件没做完的事。"
        s["unfinished"] = [x for x in rows if x is not hit]
        self._persist_state()
        return f"「{hit.get('what')}」不做了，从没做完里拿掉了。"

    @llm_tool(name="wish_add")
    async def t_wish_add(self, event: AstrMessageEvent, what: str = "", minutes: int = 20):
        """记下一件你自己真想做的事（是想做，不是别人安排）。

        手头空着时会马上开始做；正忙、正玩或正运动就先记着。
        不想做的时候就别勉强，可以用 refuse_doing 拒绝。

        Args:
            what(string): 想做什么
            minutes(number): 打算做多久，默认 20 分钟
        """
        s = self.state
        self._tick(s)
        what = str(what or "").strip()[:40]
        if not what:
            self._persist_state()
            return "想做什么呢？"
        ref = self._find_desire(s.get("refusals"), what)
        if ref is not None:
            self._persist_state()
            return f"「{ref.get('what')}」之前记成不想做了；真改主意要做，先用 allow_doing 清掉。"
        try:
            mins = max(1, min(120, int(float(minutes or 20))))
        except (TypeError, ValueError):
            mins = 20
        mins = max(mins, self._doing_min_minutes(what, mins))
        wishes = [x for x in (s.get("wishes") or []) if isinstance(x, dict)]
        hit = self._find_desire(wishes, what)
        if hit is not None:
            hit["minutes"] = mins
            hit["at"] = time.time()
        else:
            wishes.append({"id": f"w{time.time_ns()}", "what": what, "minutes": mins, "at": time.time()})
        s["wishes"] = wishes[-20:]
        busy = False
        try:
            busy = self._auto_life_busy(s)
        except Exception:
            busy = False
        started = False
        food_like = self._looks_like_eating_activity(what)
        if not busy and not food_like and not is_work_text(what):
            self._start_doing(s, what, mins)
            started = True
        self._persist_state()
        if food_like:
            return (
                f"记下想做的事：{what}。吃东西/喝东西不能只记成愿望就当吃过了；"
                "真正吃要用吃饭记录，拿到手后调 eat。"
            )
        if started:
            return f"记下并开始做：{what}，约 {mins} 分钟。"
        return f"记下想做的事：{what}；手头忙完再去做。"

    @llm_tool(name="wish_done")
    async def t_wish_done(self, event: AstrMessageEvent, what: str = ""):
        """把想做的事标成做完了，或从「想做的事」里拿掉。

        Args:
            what(string): 想做列表里的名字或编号；不填会列出有哪些。
        """
        s = self.state
        self._tick(s)
        rows = [x for x in (s.get("wishes") or []) if isinstance(x, dict)]
        if not rows:
            self._persist_state()
            return "现在没有记着想做但还没做的事。"
        key = str(what or "").strip()
        if not key:
            self._persist_state()
            return "你想做的事有：" + "；".join(f"[{x.get('id')}] {x.get('what')}" for x in rows[-10:])
        hit = None
        for x in reversed(rows):
            if str(x.get("id") or "") == key or self._find_desire([x], key) is not None:
                hit = x
                break
        if hit is None:
            self._persist_state()
            return "没找到这件想做的事。"
        s["wishes"] = [x for x in rows if x is not hit]
        self._persist_state()
        return f"「{hit.get('what')}」从想做的事里拿掉了。"

    @llm_tool(name="refuse_doing")
    async def t_refuse_doing(self, event: AstrMessageEvent, what: str = "", reason: str = ""):
        """拒绝做一件你不想做/不喜欢的事（主人让你做、日程安排、别人要求都可以拒绝）。

        记进「不想做」清单，不会开始做；之后想通改了主意，可以用 allow_doing 清掉。
        不喜欢做的事你有权拒绝，不用硬答应。
        主人叫你回屋/进屋/回家时，你不想回也可以把「回屋」记进来拒绝。

        Args:
            what(string): 不想做的事
            reason(string): 为什么不想做，可空
        """
        s = self.state
        self._tick(s)
        what = str(what or "").strip()[:40]
        if not what:
            self._persist_state()
            return "不想做什么呢？"
        reason = str(reason or "").strip()[:60]
        if re.fullmatch(r'(?:现在|马上|立刻)?(?:回屋|进屋|回家|回去|回房间?|进房间?)', what):
            if self._where_kind(s) != '外面':
                return '当前没有需要回屋的行程，不改位置。'
            s['home_refusal'] = {'at': time.time(), 'quote': '暂时不想' + what + ('：' + reason if reason else '')}
            self._persist_state()
            return '已记下暂时不想回屋，当前活动继续；随时可以改主意。'
        # 既然拒绝了，就从「想做的事」里拿掉同名项，免得两边打架。
        wishes = [x for x in (s.get("wishes") or []) if isinstance(x, dict)]
        hit_w = self._find_desire(wishes, what)
        if hit_w is not None:
            s["wishes"] = [x for x in wishes if x is not hit_w]
        rows = [x for x in (s.get("refusals") or []) if isinstance(x, dict)]
        hit = self._find_desire(rows, what)
        if hit is not None:
            hit["what"] = what
            hit["reason"] = reason
            hit["at"] = time.time()
        else:
            rows.append({"id": f"r{time.time_ns()}", "what": what, "reason": reason, "at": time.time()})
        s["refusals"] = rows[-20:]
        stopped = ""
        doing = s.get("doing")
        ticket = s.get('work_pending')
        if ticket and self._work_refused(s, ticket['place_id']):
            stopped = self.work_action('cancel', ident=ticket['id'])['message']
        elif active_job(s) and self._work_refused(s, doing['job_id']):
            stopped = self.work_action('stop', ident=doing['activity_id'])['message']
        elif isinstance(doing, dict) and not doing.get('movie') and self._find_desire([doing], what) is not None:
            stopped = f"「{doing.get('what')}」先停下了；"
            self._end_doing(s, finished=False)
        self._persist_state()
        extra = f"（{reason}）" if reason else ""
        return f"{stopped}记下了：你不想做「{what}」{extra}；不想做可以拒绝，不用勉强。"

    @llm_tool(name="allow_doing")
    async def t_allow_doing(self, event: AstrMessageEvent, what: str = ""):
        """把之前拒绝/不想做的事从清单拿掉（改主意愿意做了）。

        Args:
            what(string): 之前不想做的事；不填会列出有哪些。
        """
        s = self.state
        self._tick(s)
        if s.get('home_refusal') and re.fullmatch(r'(?:回屋|进屋|回家|回去|回房间?|进房间?)', what.strip()):
            self._clear_home_refusal(s)
            self._persist_state()
            return '可以随时回屋，尚未改变位置。'
        rows = [x for x in (s.get("refusals") or []) if isinstance(x, dict)]
        if not rows:
            self._persist_state()
            return "现在没有记着不想做的事。"
        key = str(what or "").strip()
        if not key:
            self._persist_state()
            return "你不想做的事有：" + "；".join(f"[{x.get('id')}] {x.get('what')}" for x in rows[-10:])
        hit = None
        for x in reversed(rows):
            if str(x.get("id") or "") == key or self._find_desire([x], key) is not None:
                hit = x
                break
        if hit is None:
            self._persist_state()
            return "没找到这件不想做的事。"
        s["refusals"] = [x for x in rows if x is not hit]
        self._persist_state()
        return f"「{hit.get('what')}」不再算不想做了，愿意做的时候可以做。"

    # ---------- 运动 / 体重 ----------
    @llm_tool(name="workout")
    async def t_workout(self, event: AstrMessageEvent, kind: str = "跑步", minutes: float = 20):
        """去运动一下（跑步、跳绳、游泳、羽毛球、骑车、跳舞、瑜伽、散步…）。

        运动要花时间，到点自己结束，体重会掉一点点；正在运动时别重复调。

        Args:
            kind(string): 运动项目：跑步、跳绳、游泳、羽毛球、骑车、跳舞、瑜伽、散步、健身操、平板支撑、篮球、乒乓球、排球、足球、网球、爬山、徒步、滑板、轮滑、踢毽子、呼啦圈、拉伸、俯卧撑、仰卧起坐、街舞、拉丁舞、普拉提、跆拳道、飞盘、爬楼梯（慢跑、骑行、走路、健身、快走也算）
            minutes(number): 做多久，默认 20 分钟
        """
        s = self.state
        self._tick(s)
        if self._work_busy(s):
            return self._work_line(s, time.time())
        if s.get("workout"):
            left = max(1, round((float((s.get("workout") or {}).get("until", time.time())) - time.time()) / 60))
            self._persist_state()
            return f"还在运动，大约还要 {left} 分钟。"
        doing = s.get("doing")
        if isinstance(doing, dict) and float(doing.get("until", 0) or 0) > time.time():
            left = max(1, round((float(doing.get("until", 0) or 0) - time.time()) / 60))
            self._persist_state()
            return f"现在正在{doing.get('what') or '忙'}，约还剩 {left} 分钟，先做完再运动。"
        ref = self._find_desire(s.get("refusals"), kind)
        if ref is not None:
            self._persist_state()
            return f"「{ref.get('what')}」你之前记成不想做了；不想做可以拒绝，真要做先用 allow_doing 清掉。"
        w = self._start_workout(s, kind, minutes)
        self._persist_state()
        return f"从 {time.strftime('%H:%M')} 开始{kind}，大约 {w['minutes']} 分钟；到点会自己记下来。"

    @llm_tool(name="weight_status")
    async def t_weight_status(self, event: AstrMessageEvent):
        """看看体重多少、今天运动了多少。"""
        s = self.state
        self._tick(s)
        today = [
            x for x in (s.get("workouts") or [])
            if isinstance(x, dict) and time.strftime("%Y-%m-%d", time.localtime(x.get("at", 0) or 0)) == _today()
        ]
        mins = sum(int(x.get("minutes", 0) or 0) for x in today)
        self._persist_state()
        wk = s.get("workout")
        now_txt = (f"正在{wk.get('kind')}，还剩约 "
                   f"{max(1, round((float(wk.get('until', time.time())) - time.time()) / 60))} 分钟"
                   if isinstance(wk, dict) else "现在没在运动")
        gain_txt = ""
        if self._weight_gain_per_day() > 0:
            last_wk = 0.0
            for x in (s.get("workouts") or []):
                if isinstance(x, dict):
                    last_wk = max(last_wk, float(x.get("at", 0) or 0))
            if isinstance(wk, dict):
                last_wk = max(last_wk, float(wk.get("started", 0) or 0))
            if last_wk > 0:
                gap_days = int(max(0.0, time.time() - last_wk) // 86400)
                if gap_days >= 1:
                    gain_txt = f"；已经约 {gap_days} 天没运动了，不运动会慢慢长胖"
            else:
                gain_txt = "；不运动的话体重会慢慢长胖"
        return (f"体重 {self._weight_now(s):.1f} 公斤；今天运动 {mins} 分钟；{now_txt}{gain_txt}。")

    # ---------- 生活手札 / 日程 ----------
    def _plan_window(self, plan):
        """从日程的时间字段或文字推断 (开始分钟, 结束分钟)；推不出来返回 (None, None)。"""
        if not isinstance(plan, dict):
            return None, None
        def _hm(s):
            m = re.match(r"^\s*(\d{1,2})[:：](\d{2})\s*$", str(s or ""))
            if not m:
                return None
            hh, mm = int(m.group(1)), int(m.group(2))
            if hh > 23 or mm > 59:
                return None
            return hh * 60 + mm
        st = _hm(plan.get("start"))
        en = _hm(plan.get("end"))
        if st is not None and en is not None and en > st:
            return st, en
        text = str(plan.get("text") or "")
        # 文字里写了「12点」「7点半」「08:30」
        m = re.search(r"(?<!\d)(\d{1,2})\s*(?:点|时)(?:\s*(半|\d{1,2})\s*分?)?", text)
        if m:
            hh = int(m.group(1))
            if 0 <= hh <= 23:
                mm = 30 if m.group(2) == "半" else int(m.group(2)) if m.group(2) and m.group(2).isdigit() else 0
                if 0 <= mm <= 59:
                    st = hh * 60 + mm
                    return st, min(1440, st + 120)
        m2 = re.search(r"(?<!\d)(\d{1,2}):(\d{2})(?!\d)", text)
        if m2:
            hh, mm = int(m2.group(1)), int(m2.group(2))
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                st = hh * 60 + mm
                return st, min(1440, st + 120)
        for word, a, b in (
            ("早饭", 5, 11), ("早餐", 5, 11), ("早点", 5, 11), ("早上", 5, 11),
            ("早晨", 5, 11), ("清晨", 5, 11), ("起床", 5, 11), ("上午", 8, 12),
            ("午饭", 11, 15), ("午餐", 11, 15), ("中饭", 11, 15), ("中午", 11, 15),
            ("下午", 13, 18), ("傍晚", 17, 21), ("晚饭", 17, 23), ("晚餐", 17, 23),
            ("晚上", 17, 24), ("夜里", 21, 25), ("深夜", 21, 25), ("睡前", 21, 25),
            ("晚安", 21, 25), ("睡觉", 21, 25),
        ):
            if word in text:
                return a * 60, min(1440, b * 60)
        return None, None

    def _plan_start_ts(self, plan):
        start, _end = self._plan_window(plan)
        if start is None:
            return None
        try:
            d = str(plan.get("date") or "")
            base = time.mktime(time.strptime(d, "%Y-%m-%d")) if d else time.time()
        except (ValueError, TypeError):
            return None
        return base + start * 60

    def _plan_eligible_now(self, plan, now=None):
        """还没做完、已经到时间且还没过结束时间的今天日程。"""
        if not isinstance(plan, dict) or plan.get("done"):
            return False
        if str(plan.get("date") or "") != _today():
            return False
        now = time.time() if now is None else now
        start, end = self._plan_window(plan)
        lt = time.localtime(now)
        cur = lt.tm_hour * 60 + lt.tm_min
        if start is not None and cur < start:
            return False
        if end is not None and cur >= end + PLAN_GRACE_MIN:
            return False
        return True

    def _plan_missed(self, plan, now=None):
        """今天还没做、但结束时间已经过了的日程：只用于页面标“过了时间”，不会被补做。"""
        if not isinstance(plan, dict) or plan.get("done"):
            return False
        if str(plan.get("date") or "") != _today():
            return False
        now = time.time() if now is None else now
        _start, end = self._plan_window(plan)
        if end is None:
            return False
        lt = time.localtime(now)
        return (lt.tm_hour * 60 + lt.tm_min) >= end + PLAN_GRACE_MIN

    def _meal_plan_keywords(self, hour):
        if 5 <= hour < 11:
            return ("早饭", "早餐")
        if 11 <= hour < 15:
            return ("午饭", "午餐", "中饭")
        if 17 <= hour < 23:
            return ("晚饭", "晚餐")
        return ()

    def _meal_time_in_window(self, plan, mt):
        """吃饭时间是否落在这条日程的饭点附近；没写时间的日程不卡。"""
        start, end = self._plan_window(plan)
        if start is None:
            return True
        try:
            lt = time.localtime(float(mt))
            hm = lt.tm_hour * 60 + lt.tm_min
        except (TypeError, ValueError, OSError):
            return True
        return (start - 60) <= hm <= (end + 60)

    def _reconcile_plan_status(self, s, now=None):
        """修正日程状态：没到时间却标完成的撤回；今天吃过饭就补完成对应的吃饭日程。"""
        now = time.time() if now is None else now
        plans = [p for p in (s.get("plans") or []) if isinstance(p, dict)]
        changed = False
        # 1) 没到时间却标完成的撤回；meal 标完成也要核对是不是在这条日程的饭点（防「早点睡」被早餐误标）
        for p in plans:
            if not p.get("done"):
                continue
            _date = str(p.get("date") or "")
            if p.get("done_by") == "meal":
                done_at = float(p.get("done_at", 0) or 0)
                if _date > _today():
                    p["done"] = False
                    p.pop("done_at", None)
                    p.pop("done_by", None)
                    changed = True
                    continue
                if done_at:
                    try:
                        _done_day = time.strftime("%Y-%m-%d", time.localtime(done_at))
                    except (TypeError, ValueError, OSError):
                        _done_day = ""
                    if _done_day != _date or not self._meal_time_in_window(p, done_at):
                        p["done"] = False
                        p.pop("done_at", None)
                        p.pop("done_by", None)
                        changed = True
                continue
            if _date > _today():
                p["done"] = False
                p.pop("done_at", None)
                p.pop("done_by", None)
                changed = True
                continue
            start_ts = self._plan_start_ts(p)
            if start_ts is None:
                continue
            done_at = float(p.get("done_at", 0) or 0)
            if now < start_ts or (done_at and done_at < start_ts):
                p["done"] = False
                p.pop("done_at", None)
                p.pop("done_by", None)
                changed = True
        # 2) 吃过饭了：把对应的饭点日程标完成（只有没完成的）
        meals = [m for m in (s.get("meals") or []) if isinstance(m, dict)]
        for m in meals:
            try:
                mt = float(m.get("at", 0) or 0)
                d = time.strftime("%Y-%m-%d", time.localtime(mt))
                hour = time.localtime(mt).tm_hour
            except (TypeError, ValueError, OSError):
                continue
            words = self._meal_plan_keywords(hour)
            food = str(m.get("food") or "")
            for p in plans:
                if p.get("done") or str(p.get("date") or "") != d:
                    continue
                text = str(p.get("text") or "")
                if not self._meal_time_in_window(p, mt):
                    continue
                if (words and any(w in text for w in words)) or (len(food) >= 2 and food in text):
                    p["done"] = True
                    p["done_at"] = mt
                    p["done_by"] = "meal"
                    changed = True
        # 3) 她独处/写手札做过的活动，如果正好对上某条日程，也补完成
        for j in (s.get("journal") or []):
            if not isinstance(j, dict):
                continue
            activity = str(j.get("activity") or "").strip()
            if not activity:
                continue
            try:
                jt = float(j.get("at", 0) or 0)
                jd = time.strftime("%Y-%m-%d", time.localtime(jt))
            except (TypeError, ValueError, OSError):
                continue
            for p in plans:
                if p.get("done") or str(p.get("date") or "") != jd:
                    continue
                text = str(p.get("text") or "")
                if not (activity == text or activity in text or text in activity):
                    continue
                start_ts = self._plan_start_ts(p)
                if start_ts is not None and jt < start_ts:
                    continue
                p["done"] = True
                p["done_at"] = jt
                p["done_by"] = "journal"
                changed = True
        return changed

    def _plan_date(self, raw=""):
        d = str(raw or "").strip()
        if not d or d in ("今天", "今日", "today"):
            return _today()
        if d in ("明天", "明日"):
            return _shift(_today(), 1)
        if d in ("后天",):
            return _shift(_today(), 2)
        try:
            return time.strftime("%Y-%m-%d", time.strptime(d.replace("/", "-").replace(".", "-"), "%Y-%m-%d"))
        except (TypeError, ValueError):
            return _today()

    @llm_tool(name="write_journal")
    async def t_write_journal(self, event: AstrMessageEvent, text: str = "", mood: str = ""):
        """写一条生活手札：自己今天做了什么、想了什么，用她自己的话记下来。

        可以写得具体一点，2～4 句，不要只写一句空话。
        写到吃了什么时，只能是今天实际吃过的（看外卖/吃饭记录），不要编。

        Args:
            text(string): 手札内容
            mood(string): 当时心情，可留空
        """
        s = self.state
        self._tick(s)
        text = str(text or "").strip()[:800]
        if not text:
            self._persist_state()
            return "想写点什么？"
        _bad_food = self._journal_food_claim_invalid(s, text)
        if _bad_food:
            self._persist_state()
            return f"今天实际没吃过「{_bad_food}」，这条手札先不记；想吃就等真的吃了再写。"
        self._append_journal(s, {
            "at": time.time(), "text": text, "mood": str(mood or "").strip()[:16],
        })
        self._persist_state()
        return "写进手札了。"

    @llm_tool(name="read_journal")
    async def t_read_journal(self, event: AstrMessageEvent, count: float = 3):
        """翻看自己最近写的手札。"""
        s = self.state
        self._tick(s)
        n = max(1, min(10, int(count or 3)))
        rows = [x for x in (s.get("journal") or []) if isinstance(x, dict)][-n:]
        self._persist_state()
        if not rows:
            return "手札还是空的。"
        now_txt = time.strftime("%Y年%m月%d日 %H:%M", time.localtime())
        head = (
            f"现在 {now_txt}。下面每条开头是写的时候；"
            "『想你 / 等你回 / 盼你回 / 你没回我』只代表当时的心情，不是现在；"
            "如果他现在正在回你，就别拿旧手札说他现在没回你。\n"
        )
        return head + "；".join(
            f"{time.strftime('%m月%d日 %H:%M', time.localtime(x.get('at', 0) or 0))}"
            f"{('（' + str(x.get('mood')) + '）') if x.get('mood') else ''}：{x.get('text', '')}"
            for x in rows
        )

    @llm_tool(name="plan_add")
    async def t_plan_add(self, event: AstrMessageEvent, text: str = "", date: str = ""):
        """给自己记一条日程 / 打算；写具体一点，做什么、想怎么做。

        Args:
            text(string): 要做什么
            date(string): 哪天，留空=今天；可写 今天/明天/后天/2026-12-26
        """
        s = self.state
        self._tick(s)
        text = str(text or "").strip()[:200]
        if not text:
            self._persist_state()
            return "想安排什么？"
        ref = self._find_desire(s.get("refusals"), text)
        if ref is not None:
            self._persist_state()
            return f"「{ref.get('what')}」你之前记成不想做了；不想做可以拒绝，真要做先用 allow_doing 清掉。"
        plans = s.setdefault("plans", [])
        pid = f"p{time.time_ns()}"
        plans.append({
            "id": pid, "date": self._plan_date(date), "text": text,
            "start": "", "end": "", "done": False, "at": time.time(),
        })
        s["plans"] = plans[-200:]
        self._persist_state()
        return f"记下了：{self._plan_date(date)} {text}"

    @llm_tool(name="plan_status")
    async def t_plan_status(self, event: AstrMessageEvent, date: str = ""):
        """看某天的日程（默认今天）。"""
        s = self.state
        self._tick(s)
        d = self._plan_date(date)
        rows = [x for x in (s.get("plans") or [])
                if isinstance(x, dict) and str(x.get("date") or "") == d]
        self._persist_state()
        if not rows:
            return f"{d} 没有安排。"
        return "；".join(
            f"[{'✓' if x.get('done') else ' '}] "
            + (f"{x.get('start')}–{x.get('end')} " if x.get("start") or x.get("end") else "")
            + f"{x.get('text', '')}" for x in rows
        )

    @llm_tool(name="plan_done")
    async def t_plan_done(self, event: AstrMessageEvent, plan_id: str = ""):
        """把一条日程标记完成；plan_id 可以填 plan_status 里的编号，或者一段文字。"""
        s = self.state
        self._tick(s)
        key = str(plan_id or "").strip()
        hit = None
        for x in reversed(s.get("plans") or []):
            if not isinstance(x, dict):
                continue
            if key and (x.get("id") == key or key in str(x.get("text") or "")):
                hit = x
                break
        if hit is None:
            self._persist_state()
            return "没找到那条日程。"
        if str(hit.get("date") or "") > _today():
            self._persist_state()
            return "那条是之后日子的安排，还没到，先不能标完成。"
        start_ts = self._plan_start_ts(hit)
        if start_ts is not None and time.time() < start_ts:
            self._persist_state()
            return f"还没到这条日程的时间（{hit.get('start') or '安排的时间'}），先不能标完成。"
        hit["done"] = True
        hit["done_at"] = time.time()
        hit["done_by"] = "manual"
        self._persist_state()
        return f"做完了：{hit.get('text', '')}"

    # ---------- 可视化页面 ----------
    def _page_payload(self) -> dict:
        s = self.state
        self._tick(s)
        self._persist_state()
        now = time.time()
        ledger = [x for x in s.get("ledger", []) if isinstance(x, dict)]
        today = _today()

        meals_today = [
            m for m in s.get("meals", [])
            if time.strftime("%Y-%m-%d", time.localtime(m.get("at", 0))) == today
        ]
        spent_today = sum(
            int(x.get("amount", 0))
            for x in ledger
            if x.get("dir") == "out"
            and x.get("source") in ("小鱼花的", "主人请的")
            and time.strftime("%Y-%m-%d", time.localtime(x.get("at", 0))) == today
        )
        def _kind_of(note: str, src: str) -> str:
            if note.startswith("家具："):
                return "家具"
            if note.startswith("玩具："):
                return "玩具"
            if note.startswith("花种："):
                return "花"
            if src in ("小鱼花的", "主人请的"):
                return "吃的"
            return ""

        today_bought = []
        for x in ledger:
            if x.get("dir") != "out":
                continue
            if time.strftime("%Y-%m-%d", time.localtime(x.get("at", 0))) != today:
                continue
            note = str(x.get("note") or "")
            kind = _kind_of(note, str(x.get("source") or ""))
            if not kind:
                continue
            name = note.split("：", 1)[-1] if "：" in note else note
            if kind == "吃的":
                continue
            today_bought.append({
                "at": float(x.get("at", 0)),
                "name": name,
                "amount": int(x.get("amount", 0)),
                "kind": kind,
                "who": str(x.get("who") or ""),
            })

        earned_today = sum(
            int(x.get("amount", 0))
            for x in ledger
            if x.get("dir") == "in"
            and x.get("source") == "自己赚的"
            and time.strftime("%Y-%m-%d", time.localtime(x.get("at", 0))) == today
        )
        gifted_today = sum(
            int(x.get("amount", 0))
            for x in ledger
            if x.get("dir") == "in"
            and x.get("source") == "我给的"
            and time.strftime("%Y-%m-%d", time.localtime(x.get("at", 0))) == today
        )

        lt = time.localtime()
        midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
        activity = []
        for i in range(6, -1, -1):
            start = midnight - i * 86400
            end = start + 86400
            activity.append({
                "label": time.strftime("%m-%d", time.localtime(start)),
                "spent": sum(
                    int(x.get("amount", 0))
                    for x in ledger
                    if x.get("dir") == "out"
                    and x.get("source") in ("小鱼花的", "主人请的")
                    and start <= float(x.get("at", 0)) < end
                ),
                "earned": sum(
                    int(x.get("amount", 0))
                    for x in ledger
                    if x.get("dir") == "in"
                    and x.get("source") in ("自己赚的", "我给的")
                    and start <= float(x.get("at", 0)) < end
                ),
            })

        pending = []
        for o in s.get("orders", []):
            if o.get("done"):
                continue
            eta = float(o.get("eta", now))
            placed = float(o.get("at") or (eta - DELIVERY_MINUTES * 60))
            total = max(1.0, eta - placed)
            progress = max(0.0, min(1.0, (now - placed) / total))
            left = max(0, int(round(eta - now)))
            arrived = bool(o.get("arrived")) or left <= 0
            picked = bool(o.get("picked"))
            eating = bool(o.get("eating"))
            for_cat = bool(o.get("for_cat"))
            eat_started = float(o.get("eat_started") or now)
            eat_ready = float(o.get("eat_ready") or now)
            eat_min = int(o.get("eat_minutes") or eat_minutes(o.get("food", "")))
            left_min = max(0, round((eta - now) / 60))
            if for_cat:
                if picked:
                    status = "给米的 · 拿到准备喂"
                elif arrived:
                    status = "给米的 · 等小鱼拿"
                elif left <= 0:
                    status = "给米的 · 马上到"
                else:
                    status = "给米的 · 配送中"
                eating = False
            elif eating:
                total_eat = max(1.0, eat_ready - eat_started)
                progress = max(0.0, min(1.0, (now - eat_started) / total_eat))
                left = max(0, int(round(eat_ready - now)))
                left_min = max(0, round(left / 60))
                status = "正在吃"
                arrived = True
                picked = True
            elif o.get("cooking"):
                total_cook = max(1.0, float(o.get("cook_ready") or now) - float(o.get("cook_started") or now))
                left = max(0, int(round(float(o.get("cook_ready") or now) - now)))
                left_min = max(0, round(left / 60))
                progress = max(0.0, min(1.0, (now - float(o.get("cook_started") or now)) / total_cook))
                status = "正在煮"
                arrived = True
                picked = True
            elif picked:
                if o.get("raw") and not o.get("cooked"):
                    status = "拿到了生的 · 等自己煮"
                elif o.get("raw") and o.get("cooked"):
                    status = "煮好了 · 等吃"
                else:
                    status = "拿到了 · 等吃"
                progress = 1.0
                left = 0
            elif arrived:
                status = "已送到 · 生鲜" if o.get("raw") else "已送到 · 等小鱼拿"
                progress = 1.0
                left = 0
            elif progress < 0.15:
                status = "已下单"
            elif progress < 0.5:
                status = "商家接单"
            elif progress < 0.9:
                status = "配送中"
            else:
                status = "快到了"
            pending.append({
                "id": o.get("id", ""),
                "food": o.get("food", ""),
                "price": int(o.get("price", 0)),
                "gain": int(o.get("gain", 0)),
                "paid_by": o.get("paid_by", "fish"),
                "brought": bool(o.get("brought")),
                "for_cat": for_cat,
                "left_min": left_min,
                "left_seconds": left,
                "progress": round(progress * 100),
                "status": status,
                "raw": bool(o.get("raw")),
                "cooking": bool(o.get("cooking")),
                "cooked": bool(o.get("cooked")),
                "arrived": arrived,
                "picked": picked,
                "eating": eating,
                "eat_minutes": eat_min,
                "eat_started": eat_started if eating else 0,
                "eat_ready": eat_ready if eating else 0,
                "ordered_at": placed,
                "eta": eta,
            })

        menu = []
        seen = set()
        for name, _aliases, price, gain in ITEMS:
            if name in seen:
                continue
            seen.add(name)
            menu.append({
                "name": name,
                "price": int(price),
                "gain": int(gain),
                "eat_min": eat_minutes(name),
                "for_cat": is_cat_food(name),
                "cookable": is_cookable(name),
            })

        fest_names = {x[0] for x in _festival_goods("food")}
        for row in menu:
            if row["name"] in fest_names:
                row["festival"] = True
        for item in festival_foods():
            if item["name"] in seen:
                continue
            seen.add(item["name"])
            menu.append({
                "name": item["name"],
                "price": int(item["price"]),
                "gain": int(item["gain"]),
                "eat_min": eat_minutes(item["name"]),
                "for_cat": False,
                "festival": True,
                "cookable": is_cookable(item["name"]),
            })

        orders_now = [x for x in pending if not x.get("eating") and not x.get("brought")]
        eating_now = [x for x in pending if x.get("eating")]

        play = s.get("play")
        playing_now = None
        if play:
            playing_now = {
                "toy": play.get("toy", ""),
                "since": float(play.get("since", now)),
                "gain": int(play.get("gain", 0)),
            }

        owned = s.get("toys") or {}
        toybox = []
        for item in TOY_ITEMS:
            entry = owned.get(item["name"]) or {}
            uses = int(entry.get("uses", 0) or 0)
            if not entry:
                continue
            toybox.append({
                "name": item["name"],
                "uses": uses,
                "max": int(entry.get("max", uses) or uses),
                "joy": int(item["joy"]),
                "price": int(item["price"]),
            })
        _fest_toy_names = {x["name"] for x in festival_toys()}
        toy_menu = [
            {
                "name": item["name"],
                "price": int(item["price"]),
                "joy": int(item["joy"]),
                "uses": int(item["uses"]),
                "owned": int((owned.get(item["name"]) or {}).get("uses", 0) or 0),
                "festival": item["name"] in _fest_toy_names,
            }
            for item in list(TOY_ITEMS) + festival_toys()
        ]

        # 节日限定单独一份：只在节日当天有；页面单独一块「节日限定」显示
        _fest = festival_today()
        festival_payload = None
        if _fest:
            _f_foods = []
            _seen_food = set()
            for n, _pr, _g in _festival_goods("food"):
                if n in _seen_food:
                    continue
                _seen_food.add(n)
                _p, _gain = lookup(n)
                _f_foods.append({
                    "name": n, "price": int(_p), "gain": int(_gain),
                    "eat_min": eat_minutes(n), "festival": True,
                    "cookable": is_cookable(n),
                })
            _f_furn = [
                {
                    "name": x["name"], "price": int(x["price"]),
                    "comfort": int(x["comfort"]), "room": x.get("room", ""),
                    "note": x.get("note", ""), "festival": True,
                }
                for x in festival_furniture()
            ]
            _f_toys = [
                {
                    "name": x["name"], "price": int(x["price"]),
                    "joy": int(x["joy"]), "uses": int(x["uses"]),
                    "owned": int((owned.get(x["name"]) or {}).get("uses", 0) or 0),
                    "festival": True,
                }
                for x in festival_toys()
            ]
            festival_payload = {
                "name": _fest["name"], "acts": _fest.get("acts", []),
                "foods": _f_foods, "furniture": _f_furn, "toys": _f_toys,
            }

        return {
            "coins": int(s.get("coins", 0)),
            "world_ad": s.get("world_ad") if isinstance(s.get("world_ad"), dict) else {},
            "fish_self": int(s.get("fish_self", 0)),
            "fish_from_owner": int(s.get("fish_from_owner", 0)),
            "owner_coins": int(s.get("owner_coins", 0)),
            "satiety": self._satiety_now(s),
            "joy": self._joy_now(s),
            "joy_per_hour": JOY_PER_HOUR,
            "flower": self._flower_now(s),
            "avatar": self._avatar_now(s),
            "comfort": self._comfort_now(s),
            "weight": round(self._weight_now(s), 1),
            "doing": (
                {
                    "what": str((s.get("doing") or {}).get("what") or ""),
                    "left_min": max(1, round((float((s.get("doing") or {}).get("until", now) or now) - now) / 60)),
                }
                if isinstance(s.get("doing"), dict) else None
            ),
            "journal": [
                {"at": float(x.get("at", 0) or 0), "text": str(x.get("text") or ""),
                 "mood": str(x.get("mood") or ""), "activity": str(x.get("activity") or "")}
                for x in (s.get("journal") or []) if isinstance(x, dict)
            ][-30:],
            "journal_total": len([x for x in (s.get("journal") or []) if isinstance(x, dict)]),
            "unfinished": [
                {"id": str(x.get("id") or ""), "kind": str(x.get("kind") or ""),
                 "what": str(x.get("what") or ""), "paused_at": float(x.get("paused_at", 0) or 0),
                 "minutes": int(x.get("minutes", 0) or 0),
                 "attempts": int(x.get("attempts", 0) or 0),
                 "frustration": self._frustration_now(x),
                 "frustration_label": self._frustration_label(self._frustration_now(x))}
                for x in (s.get("unfinished") or []) if isinstance(x, dict)
            ][-20:],
            "wishes": [
                {"id": str(x.get("id") or ""), "what": str(x.get("what") or ""),
                 "minutes": int(x.get("minutes", 0) or 0), "at": float(x.get("at", 0) or 0)}
                for x in (s.get("wishes") or []) if isinstance(x, dict)
            ][-20:],
            "refusals": [
                {"id": str(x.get("id") or ""), "what": str(x.get("what") or ""),
                 "reason": str(x.get("reason") or ""), "at": float(x.get("at", 0) or 0)}
                for x in (s.get("refusals") or []) if isinstance(x, dict)
            ][-20:],
            "auto_life": {
                "enabled": self._auto_life_enabled(),
                "count_today": int((s.get("auto_life") or {}).get("count", 0) or 0)
                if str((s.get("auto_life") or {}).get("day") or "") == _today() else 0,
                "last_at": float((s.get("auto_life") or {}).get("last_at", 0) or 0),
                "last_activity": str((s.get("auto_life") or {}).get("last_activity") or ""),
            },
            "plans": [
                {"id": str(x.get("id") or ""), "date": str(x.get("date") or ""),
                 "text": str(x.get("text") or ""), "done": bool(x.get("done")),
                 "start": str(x.get("start") or ""), "end": str(x.get("end") or ""),
                 "missed": self._plan_missed(x, now),
                 "at": float(x.get("at", 0) or 0)}
                for x in (s.get("plans") or []) if isinstance(x, dict)
            ][-60:],
            "weight_log": [
                {"at": float(x.get("at", 0) or 0),
                 "weight": round(float(x.get("weight", 0) or 0), 1),
                 "gain": round(float(x.get("gain", 0) or 0), 2)}
                for x in (s.get("weight_log") or []) if isinstance(x, dict)
            ][-10:],
            "workout": (
                {
                    "kind": str((s.get("workout") or {}).get("kind") or ""),
                    "minutes": int((s.get("workout") or {}).get("minutes", 0) or 0),
                    "burn": int((s.get("workout") or {}).get("burn", 0) or 0),
                    "left_min": max(1, round((float((s.get("workout") or {}).get("until", now) or now) - now) / 60)),
                }
                if isinstance(s.get("workout"), dict) else None
            ),
            "workouts_today": [
                {"kind": x.get("kind", ""), "minutes": int(x.get("minutes", 0) or 0),
                 "burn": int(x.get("burn", 0) or 0), "at": float(x.get("at", 0) or 0)}
                for x in (s.get("workouts") or [])
                if isinstance(x, dict)
                and time.strftime("%Y-%m-%d", time.localtime(x.get("at", 0) or 0)) == _today()
            ][-20:],
            "furniture": [
                {
                    "name": item["name"],
                    "price": int(item["price"]),
                    "comfort": int(item["comfort"]),
                    "resale": resale_price(item["name"]),
                    "count": int((s.get("furniture") or {}).get(item["name"], 0) or 0),
                    "where": str((s.get("placement") or {}).get(item["name"], "") or ""),
                    "room": str(item.get("room", "")),
                    "note": str(item.get("note", "")),
                    "festival": str(item.get("note", "")) == "节日限定",
                    "life_days": round(self._furniture_life_hours(item["name"]) / 24.0, 1),
                    "left_days": round(max(
                        [float(p.get("left", 0) or 0) / 24.0
                         for p in (s.get("furniture_pieces") or [])
                         if p.get("name") == item["name"]] or [0.0]
                    ), 1),
                }
                for item in list(FURNITURE) + festival_furniture()
            ],
            "weather": self._weather_now(s),
            "festival": festival_payload,
            "playing": playing_now,
            "toybox": toybox,
            "toy_menu": toy_menu,
            "mood": self._mood(s)[0],
            "orders": orders_now,
            "eating": eating_now,
            "palette": s.get("ui_palette", "teal"),
            "eat_speed": s.get("eat_speed", "auto"),
            "menu": menu,
            "ledger": list(reversed(ledger[-60:])),
            "activity": activity,
            "today": {
                "date": today,
                "bought": today_bought,
                "food_pending": [
                    {
                        "food": o.get("food", ""),
                        "price": int(o.get("price", 0) or 0),
                        "paid_by": o.get("paid_by", "fish"),
                        "brought": bool(o.get("brought")),
                        "status": ("正在吃" if o.get("eating") else
                                   "主人带的" if o.get("brought") else
                                   "拿到了" if o.get("picked") else
                                   "到了" if o.get("arrived") else "在路上"),
                        "at": float(o.get("at", 0) or 0),
                    }
                    for o in s.get("orders", [])
                    if not o.get("done") and not o.get("for_cat")
                ],
                "spent": spent_today,
                "earned": earned_today,
                "gifted": gifted_today,
                "meals": len(meals_today),
                "meals_list": [
                    {
                        "food": m.get("food", ""),
                        "price": int(m.get("price", 0)),
                        "at": m.get("at", 0),
                        "paid_by": m.get("paid_by", "fish"),
                        "brought": bool(m.get("brought")),
                    }
                    for m in reversed(meals_today[-30:])
                ],
            },
            "work": self.work_status(),
            "config": {
                "delivery_minutes": DELIVERY_MINUTES,
                "daily_allowance": self._daily_allowance(),
                "hunger_per_hour": HUNGER_PER_HOUR,
            },
        }

    def _register_web_apis(self) -> None:
        if request is None or not hasattr(self.context, "register_web_api"):
            logger.warning(
                "[fishlife] 当前 AstrBot 没有插件页面 Web API，生活页面将不可用"
            )
            return
        try:
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/overview",
                self.api_overview,
                ["GET"],
                "小鱼生活：概览",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/work", self.api_work, ["POST"], "小鱼生活：打工开关与上下班",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/journal_all",
                self.api_journal_all,
                ["GET"],
                "小鱼生活：全部手札",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/weather_refresh",
                self.api_weather_refresh,
                ["POST"],
                "小鱼生活：刷新实时天气",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/owner_wallet",
                self.api_owner_wallet,
                ["POST"],
                "小鱼生活：设置主人钱包",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/gift",
                self.api_gift,
                ["POST"],
                "小鱼生活：给小鱼钱",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/order",
                self.api_order,
                ["POST"],
                "小鱼生活：给小鱼点东西",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/deliver",
                self.api_deliver,
                ["POST"],
                "小鱼生活：结算外卖",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/theme",
                self.api_theme,
                ["POST"],
                "小鱼生活：页面配色",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/refund",
                self.api_refund,
                ["POST"],
                "小鱼生活：改主人请（退款）",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/plant_flower",
                self.api_plant_flower,
                ["POST"],
                "小鱼生活：种花",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/water_flower",
                self.api_water_flower,
                ["POST"],
                "小鱼生活：浇水",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/world_ad",
                self.api_world_ad,
                ["POST"],
                "小鱼生活：小鱼世界公告已读",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/buy_furniture",
                self.api_buy_furniture,
                ["POST"],
                "小鱼生活：买家具",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/sell_furniture",
                self.api_sell_furniture,
                ["POST"],
                "小鱼生活：卖家具",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/avatar",
                self.api_avatar,
                ["GET", "POST"],
                "小鱼生活：捏脸",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/buy_toy",
                self.api_buy_toy,
                ["POST"],
                "小鱼生活：买玩具",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/play_toy",
                self.api_play_toy,
                ["POST"],
                "小鱼生活：玩玩具",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/stop_play",
                self.api_stop_play,
                ["POST"],
                "小鱼生活：不玩了",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/background",
                self.api_background,
                ["GET", "POST"],
                "小鱼生活：自定义背景",
            )
        except Exception as exc:
            logger.warning(f"[fishlife] 注册生活页面接口失败: {exc!r}")

    async def api_overview(self):
        if request is None:
            return error_response("页面接口不可用")
        self._ensure_auto_life_task()
        self._tick(self.state)
        await self._refresh_live_weather(self.state)
        return json_response({"ok": True, "state": self._page_payload()})

    async def api_work(self):
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response('请求格式不对。', status_code=400)
        res = self.work_action(str(payload.get('action', '')), place=payload.get('place'),
                               minutes=payload.get('minutes', 60), ident=payload.get('id'),
                               settings=payload, source='page')
        return json_response({**res, 'state': self._page_payload()})

    async def api_journal_all(self):
        if request is None:
            return error_response("页面接口不可用")
        s = self.state
        self._tick(s)
        rows = [
            {"at": float(x.get("at", 0) or 0), "text": str(x.get("text") or ""),
             "mood": str(x.get("mood") or ""), "activity": str(x.get("activity") or "")}
            for x in (s.get("journal") or []) if isinstance(x, dict)
        ]
        self._persist_state()
        return json_response({"ok": True, "journal": rows, "count": len(rows)})

    async def api_weather_refresh(self):
        if request is None:
            return error_response("页面接口不可用")
        s = self.state
        self._tick(s)
        city, lat_s, lon_s = self._weather_live_cfg()
        if not self._weather_live_enabled() or not (city or (lat_s and lon_s)):
            self._persist_state()
            return json_response({"ok": True, "message": "实时天气还没打开，或者没填城市/经纬度", "state": self._page_payload()})
        res = await self._refresh_live_weather(s, force=True)
        self._persist_state()
        msg = "天气已刷新" if res else "实时天气没取到，先显示现有的"
        return json_response({"ok": True, "message": msg, "state": self._page_payload()})

    async def api_owner_wallet(self):
        if request is None:
            return error_response("页面接口不可用")
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求格式不对。", status_code=400)
        try:
            amount = int(float(payload.get("amount", 0)))
        except (TypeError, ValueError):
            return error_response("金额不对。", status_code=400)
        if amount < 0:
            return error_response("金额不能是负数。", status_code=400)
        s = self.state
        self._tick(s)
        self._set_owner_wallet(s, amount)
        self._persist_state()
        return json_response({"ok": True, "state": self._page_payload()})

    async def api_gift(self):
        if request is None:
            return error_response("页面接口不可用")
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求格式不对。", status_code=400)
        try:
            amount = int(float(payload.get("amount", 0)))
        except (TypeError, ValueError):
            return error_response("金额不对。", status_code=400)
        if amount <= 0:
            return error_response("金额要大于 0。", status_code=400)
        note = str(payload.get("note") or "")[:60]
        s = self.state
        self._tick(s)
        ok, why = self._gift(s, amount, note)
        if not ok:
            self._persist_state()
            return error_response(why, status_code=400)
        self._persist_state()
        return json_response({"ok": True, "state": self._page_payload()})

    async def api_order(self):
        if request is None:
            return error_response("页面接口不可用")
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求格式不对。", status_code=400)
        food = str(payload.get("food") or "").strip()
        if not food:
            return error_response("要点什么？", status_code=400)
        for_cat = is_cat_food(food)
        ing = payload.get("ingredients")
        if isinstance(ing, (list, tuple)):
            ing = "、".join(str(x) for x in ing)
        else:
            ing = str(ing or "")
        payer = "fish" if str(payload.get("payer") or "").lower() == "fish" else "owner"
        # 奶茶、饮料这些不用自己做：选着生的也按做好的送。
        raw = bool(payload.get("raw")) and not for_cat and is_cookable(food)
        base = next((b for b in CUSTOM_BASES if b in food), None)
        picked = []
        if base and ing.strip():
            picked, price, gain = custom_lookup(base, ing)
            food = custom_name(base, picked)
        else:
            price, gain = lookup(food)
        price = max(1, int(price))
        if raw:
            price = max(1, int(round(price * RAW_RATE)))
        s = self.state
        self._tick(s)

        if payer == "owner":
            if int(s.get("owner_coins", 0)) < price:
                self._persist_state()
                return error_response(
                    f"主人钱包只有 {s.get('owner_coins', 0)} 币，这单要 {price}。",
                    status_code=400,
                )
            s["owner_coins"] = int(s.get("owner_coins", 0)) - price
            self._ledger(s, "out", price, "主人", "主人请的", food)
            spent = {"self": 0, "from_owner": 0}
        else:
            if int(s.get("coins", 0)) < price:
                self._persist_state()
                return error_response(
                    f"小鱼只有 {s.get('coins', 0)} 币，这单要 {price}。",
                    status_code=400,
                )
            _paid, spent = self._spend_fish(s, price, food)

        order = {
            "id": f"o{time.time_ns()}",
            "food": food,
            "price": price,
            "gain": gain,
            "at": time.time(),
            "eta": time.time() + DELIVERY_MINUTES * 60,
            "done": False,
            "paid_by": payer,
            "spent": spent,
            "for_cat": for_cat,
            "ingredients": picked,
            "custom_base": base or "",
            "raw": raw,
        }
        s.setdefault("orders", []).append(order)
        self._schedule_delivery(order)
        self._persist_state()
        return json_response({"ok": True, "state": self._page_payload()})

    async def api_theme(self):
        if request is None:
            return error_response("页面接口不可用")
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求格式不对。", status_code=400)
        palette = str(payload.get("palette") or "").strip().lower()
        if palette not in PALETTES:
            return error_response("没有这个配色。", status_code=400)
        s = self.state
        self._tick(s)
        s["ui_palette"] = palette
        self._persist_state()
        return json_response({"ok": True, "state": self._page_payload()})

    async def api_refund(self):
        if request is None:
            return error_response("页面接口不可用")
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求格式不对。", status_code=400)
        food = str(payload.get("food") or "")
        order_id = str(payload.get("order_id") or "")
        s = self.state
        self._tick(s)
        ok, _price, msg = self._refund_latest_fish_paid(s, food, order_id)
        self._persist_state()
        if not ok:
            return error_response(msg, status_code=400)
        return json_response({"ok": True, "state": self._page_payload(), "message": msg})

    async def api_background(self):
        if request is None:
            return error_response("页面接口不可用")
        s = self.state

        def _bg_int(key, default):
            try:
                return int(s.get(key, default))
            except (TypeError, ValueError):
                return default

        if str(request.method).upper() == "GET":
            return json_response({
                "ok": True,
                "image": str(s.get("ui_background", "") or ""),
                "x": _bg_int("ui_bg_x", 50),
                "y": _bg_int("ui_bg_y", 50),
                "scale": _bg_int("ui_bg_scale", 100),
                "scheme": str(s.get("ui_scheme", "auto") or "auto"),
                "glass": str(s.get("ui_glass", "normal") or "normal"),
                "transparency": _bg_int("ui_glass_transparency", 42),
            })
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求格式不对。", status_code=400)
        scheme = str(payload.get("scheme") or "").strip().lower()
        if scheme in ("auto", "light", "dark"):
            s["ui_scheme"] = scheme
        glass = str(payload.get("glass") or "").strip().lower()
        if glass in ("normal", "liquid"):
            s["ui_glass"] = glass
        if "transparency" in payload:
            try:
                t = int(float(payload.get("transparency")))
            except (TypeError, ValueError):
                t = int(s.get("ui_glass_transparency", 42))
            s["ui_glass_transparency"] = max(0, min(95, t))
        if payload.get("reset"):
            s["ui_background"] = ""
            s["ui_bg_x"] = 50
            s["ui_bg_y"] = 50
            s["ui_bg_scale"] = 100
            self._persist_state()
            return json_response({
                "ok": True, "image": "", "x": 50, "y": 50, "scale": 100,
                "scheme": str(s.get("ui_scheme", "auto") or "auto"),
                "glass": str(s.get("ui_glass", "normal") or "normal"),
                "transparency": _bg_int("ui_glass_transparency", 42),
            })

        image = str(payload.get("image") or "")
        if image:
            allowed = (
                "data:image/png;base64,",
                "data:image/jpeg;base64,",
                "data:image/jpg;base64,",
                "data:image/webp;base64,",
            )
            if not image.startswith(allowed):
                return error_response("请上传 JPG / PNG / WebP 图片。", status_code=400)
            if len(image) > 3_000_000:
                return error_response("图片太大了，请换一张小一点的。", status_code=400)
            s["ui_background"] = image

        def _num(key, default, low, high):
            try:
                v = int(float(payload.get(key, s.get(key, default))))
            except (TypeError, ValueError):
                v = default
            return max(low, min(high, v))

        s["ui_bg_x"] = _num("x", 50, 0, 100)
        s["ui_bg_y"] = _num("y", 50, 0, 100)
        s["ui_bg_scale"] = _num("scale", 100, 100, 250)
        self._persist_state()
        return json_response({
            "ok": True,
            "image": str(s.get("ui_background", "") or ""),
            "x": int(s["ui_bg_x"]),
            "y": int(s["ui_bg_y"]),
            "scale": int(s["ui_bg_scale"]),
            "scheme": str(s.get("ui_scheme", "auto") or "auto"),
            "glass": str(s.get("ui_glass", "normal") or "normal"),
            "transparency": _bg_int("ui_glass_transparency", 42),
        })

    async def api_buy_toy(self):
        if request is None:
            return error_response("页面接口不可用")
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求格式不对。", status_code=400)
        item = lookup_toy(str(payload.get("toy") or ""))
        if not item:
            return error_response("店里没有这样玩具。", status_code=400)
        payer = "owner" if str(payload.get("payer") or "").lower() in ("owner", "主人") else "fish"
        s = self.state
        self._tick(s)
        ok, why = self._buy_toy(s, item["name"], payer)
        self._persist_state()
        if not ok:
            return error_response(why, status_code=400)
        return json_response({"ok": True, "state": self._page_payload(),
                              "message": f"买到「{item['name']}」了"})

    async def api_play_toy(self):
        if request is None:
            return error_response("页面接口不可用")
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求格式不对。", status_code=400)
        item = lookup_toy(str(payload.get("toy") or ""))
        if not item:
            return error_response("店里没有这样玩具。", status_code=400)
        s = self.state
        self._tick(s)
        if self._toy_left(s, item["name"]) <= 0:
            return error_response(f"「{item['name']}」用完了，得再买一个。", status_code=400)
        res = self._start_play(s, item["name"])
        self._persist_state()
        if not res:
            return error_response("这会儿玩不了。", status_code=400)
        return json_response({"ok": True, "state": self._page_payload(),
                              "message": f"玩起「{item['name']}」来了，开心 +{res[1]}"})

    async def api_stop_play(self):
        if request is None:
            return error_response("页面接口不可用")
        s = self.state
        self._tick(s)
        name = self._stop_play(s)
        self._persist_state()
        return json_response({"ok": True, "state": self._page_payload(),
                              "message": f"把「{name}」收起来了" if name else "本来就没在玩"})

    async def api_plant_flower(self):
        if request is None:
            return error_response("页面接口不可用")
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求格式不对。", status_code=400)
        spec = lookup_flower(str(payload.get("type") or "")) or FLOWERS[0]
        s = self.state
        self._tick(s)
        ok, msg, spec = self._plant_flower(s, spec["name"])
        self._persist_state()
        if not ok:
            return error_response(msg, status_code=400)
        return json_response({"ok": True, "state": self._page_payload(), "message": msg})

    async def api_world_ad(self):
        """记录可视化页面里「小鱼世界」公告的关闭方式。

        mode=never 永久不弹；mode=today 今天一天不弹（按服务器日期算）。
        """
        if request is None:
            return error_response("页面接口不可用")
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求格式不对。", status_code=400)
        mode = str(payload.get("mode") or "").strip().lower()
        s = self.state
        self._tick(s)
        if mode == "never":
            s["world_ad"] = {"mode": "never"}
        elif mode == "today":
            s["world_ad"] = {"mode": "today", "date": _today()}
        elif mode in ("reset", "show"):
            s["world_ad"] = {}
        else:
            return error_response("没有这种关闭方式。", status_code=400)
        self._persist_state()
        return json_response({"ok": True, "state": self._page_payload()})

    async def api_water_flower(self):
        if request is None:
            return error_response("页面接口不可用")
        s = self.state
        self._tick(s)
        ok, msg, info = self._water_flower(s)
        self._persist_state()
        if not ok:
            return error_response(msg, status_code=400)
        return json_response({"ok": True, "state": self._page_payload(), "message": msg})

    async def api_avatar(self):
        if request is None:
            return error_response("页面接口不可用")
        s = self.state
        if str(request.method).upper() == "GET":
            return json_response({"ok": True, "avatar": self._avatar_now(s)})
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求格式不对。", status_code=400)
        s["avatar"] = self._avatar_now({"avatar": payload})
        self._persist_state()
        return json_response({"ok": True, "avatar": self._avatar_now(s),
                              "state": self._page_payload(), "message": "头像保存好了"})

    async def api_buy_furniture(self):
        if request is None:
            return error_response("页面接口不可用")
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求格式不对。", status_code=400)
        item = lookup_furniture(str(payload.get("furniture") or ""))
        if not item:
            return error_response("店里没有这件家具。", status_code=400)
        s = self.state
        self._tick(s)
        ok, msg, item = self._buy_furniture(s, item["name"])
        self._persist_state()
        if not ok:
            return error_response(msg, status_code=400)
        return json_response({"ok": True, "state": self._page_payload(), "message": msg})

    async def api_sell_furniture(self):
        if request is None:
            return error_response("页面接口不可用")
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return error_response("请求格式不对。", status_code=400)
        item = lookup_furniture(str(payload.get("furniture") or ""))
        if not item:
            return error_response("没有这件家具。", status_code=400)
        s = self.state
        self._tick(s)
        ok, msg, _ = self._sell_furniture(s, item["name"])
        self._persist_state()
        if not ok:
            return error_response(msg, status_code=400)
        return json_response({"ok": True, "state": self._page_payload(), "message": msg})

    async def api_deliver(self):
        if request is None:
            return error_response("页面接口不可用")
        s = self.state
        self._tick(s)
        self._persist_state()
        return json_response({"ok": True, "state": self._page_payload()})

    # ---------- 给「鱼的心」主动说话看的近况（只读） ----------
    async def fish_heart_recent_activities(self, *, since_ts: float = 0.0, limit: int = 8,
                                           umo: str = "", is_group: bool = False,
                                           now_ts: float = 0.0) -> list:
        """鱼之心的外部活动协议：返回小鱼生活里最近发生的事，只读，不改状态。

        它用来让主动说话时能顺口提到她刚吃了什么、买了什么、在玩什么。
        """
        s = self.state if isinstance(getattr(self, "state", None), dict) else {}
        now = float(now_ts or time.time())
        since = float(since_ts or 0) or (now - 12 * 3600)
        items = []

        def add(ts, kind, title, summary="", ongoing=False, key=""):
            try:
                ts = float(ts or 0)
            except (TypeError, ValueError):
                return
            if ts <= 0 or ts < since or ts > now + 300:
                return
            title = str(title or "").strip()[:56]
            summary = str(summary or "").strip()[:96]
            if not title and not summary:
                return
            items.append({
                "id": f"fishlife:{key or title}:{int(ts // 300)}",
                "source": "小鱼生活",
                "kind": "activity",
                "title": title,
                "summary": summary,
                "ts": ts,
                "ongoing": bool(ongoing),
            })

        for shift in s.get('work_history', [])[-10:]:
            add(shift['at'], 'activity', f"{shift['name']}下班，工资到账 {shift['amount']} 币",
                f"工作 {shift['minutes']} 分钟", key=shift['id'])
        # 吃过的饭
        for m in s.get("meals") or []:
            if not isinstance(m, dict):
                continue
            add(m.get("at"), "activity", f"吃了{m.get('food', '东西')}",
                "自己买的" if m.get("paid_by", "fish") == "fish" else "主人请的",
                key=f"meal:{m.get('food', '')}")
        # 还在路上的 / 正在吃的外卖
        for o in s.get("orders") or []:
            if not isinstance(o, dict) or o.get("done") or o.get("for_cat"):
                continue
            if o.get("eating"):
                state = "正在吃"
            elif o.get("cooking"):
                state = "正在煮"
            elif o.get("picked"):
                state = "拿到了，等会儿吃"
            elif o.get("arrived"):
                state = "送到了，还没拿"
            else:
                state = "还在路上"
            add(o.get("at"), "activity", f"点了{o.get('food', '外卖')}", state,
                ongoing=True, key=f"order:{o.get('food', '')}")
        # 最近买的家具/玩具/花种
        for x in reversed((s.get("ledger") or [])[-150:]):
            if not isinstance(x, dict) or x.get("dir") != "out":
                continue
            note = str(x.get("note") or "")
            for prefix, word in (("家具：", "买了家具"), ("玩具：", "买了玩具"), ("花种：", "买了种子")):
                if note.startswith(prefix):
                    add(x.get("at"), "activity", f"{word}{note[len(prefix):]}",
                        key=f"buy:{note}")
                    break
        # 正在玩的玩具
        play = s.get("play")
        if isinstance(play, dict) and play.get("toy"):
            add(play.get("since"), "activity", f"在玩{play.get('toy')}", ongoing=True,
                key=f"play:{play.get('toy')}")
        # 花开了
        fl = s.get("flower")
        if isinstance(fl, dict):
            if fl.get("bloomed_at"):
                add(fl.get("bloomed_at"), "activity", f"{fl.get('type', '花')}开了",
                    key=f"flower:{fl.get('type', '')}")
            else:
                add(fl.get("planted_at"), "activity", f"种了一盆{fl.get('type', '花')}",
                    key=f"plant:{fl.get('type', '')}")
        # 家具坏了
        for b in s.get("broken_furniture") or []:
            if isinstance(b, dict):
                add(b.get("at"), "activity", f"{b.get('name', '家具')}用坏了",
                    key=f"broken:{b.get('name', '')}")

        items.sort(key=lambda x: x["ts"], reverse=True)
        out = []
        seen = set()
        for it in items:
            k = (it.get("id"), it.get("title"))
            if k in seen:
                continue
            seen.add(k)
            out.append(it)
            if len(out) >= max(1, int(limit or 8)):
                break
        return out

    def fish_heart_life_snapshot(
        self, *, umo: str = "", now_ts: float = 0.0
    ) -> dict:
        """给鱼之心的只读快照：现在几点、她在哪、正在做什么、吃没吃东西。不写状态。"""
        s = self.state if isinstance(getattr(self, "state", None), dict) else {}
        now = float(now_ts or time.time())
        lt = time.localtime(now)
        where = self._where_kind(s)
        doing = s.get("doing")
        doing_what = ""
        left_min = 0
        min_left = 0
        if isinstance(doing, dict) and doing.get("what"):
            until = float(doing.get("until", now) or now)
            if until > now:
                doing_what = str(doing.get("what") or "")[:40]
                left_min = max(1, round((until - now) / 60))
                min_until = float(doing.get("min_until", 0.0) or 0.0)
                block_until = min_until - DOING_FINISH_GRACE_SEC
                if block_until > now:
                    min_left = max(1, round((block_until - now) / 60))
        play = s.get("play")
        play_toy = str(play.get("toy") or "") if isinstance(play, dict) else ""
        wk = s.get("workout")
        work_kind = str(wk.get("kind") or "") if isinstance(wk, dict) else ""
        _hr = s.get("home_refusal")
        _hr_out = None
        if (
            where == '外面' and isinstance(_hr, dict)
            and 0 <= now - float(_hr.get("at", 0.0) or 0.0) <= 2 * 3600
        ):
            _hr_out = {
                "at": float(_hr.get("at", 0.0) or 0.0),
                "quote": str(_hr.get("quote") or "")[:80],
            }
        food_text = self._heart_food_text(s, now)
        food_facts = self._heart_food_facts(s, now)
        return {
            "ok": True,
            "source": "小鱼生活",
            "at": now,
            "location_at": float(
                (s.get("self_location") or {}).get("at", 0.0)
                if isinstance(s.get("self_location"), dict) else 0.0
            ),
            "date": time.strftime("%Y-%m-%d", lt),
            "weekday": "星期" + "一二三四五六日"[lt.tm_wday],
            "time": time.strftime("%H:%M", lt),
            "daypart": self._day_part(lt.tm_hour),
            "where": '路上' if s.get('work_pending') else where,
            "work_text": self._work_line(s, now),
            "home_refusal": _hr_out,
            "doing": doing_what,
            "doing_left_min": left_min,
            "doing_min_left": min_left,
            # 世界里的活动会带这些：鱼之心据此在旁边看电影时暂停主动消息。
            # 只算还没散场的那场，别让过期的 doing 一直把主动消息压着。
            "doing_movie": (
                str(doing.get("movie") or "")
                if isinstance(doing, dict) and float(doing.get("until", 0) or 0) > now else ""
            ),
            "doing_title": (
                str(doing.get("title") or "")
                if isinstance(doing, dict) and float(doing.get("until", 0) or 0) > now else ""
            ),
            "food_text": food_text,
            "eaten_today": food_facts["eaten_today"],
            "eating_now": food_facts["eating_now"],
            "food_pending": food_facts["food_pending"],
            "play": play_toy,
            "workout": work_kind,
            "snapshot_text": self._work_line(s, now) or (
                f"你所在：{where}；"
                + (f"正在做：{doing_what}"
                   + (f"（还剩约 {left_min} 分钟"
                      + (f"，至少还要约 {min_left} 分钟才算做完" if min_left else "")
                      + "）" if left_min else "")
                   if doing_what else
                   (f"正在玩：{play_toy}" if play_toy else
                    (f"正在运动：{work_kind}" if work_kind else "手头没有正在做的特别事")))
            ),
        }

    # ---------- 她自己的时间（独处） ----------
    def _auto_life_enabled(self):
        v = self._conf("auto_life_enabled", True)
        if isinstance(v, str):
            return v.strip().lower() not in ("0", "false", "no", "off", "关", "停")
        return bool(v)

    def _auto_life_hours(self):
        try:
            raw = str(self._conf("auto_life_hours", "0-24") or "0-24")
            m = re.match(r"^\s*(\d{1,2})\s*[-~到]\s*(\d{1,2})\s*$", raw)
            if not m:
                return 8, 23
            return int(m.group(1)) % 24, int(m.group(2)) % 24
        except Exception:
            return 8, 23

    def _auto_life_hours_ok(self):
        start, end = self._auto_life_hours()
        if start == end:
            return True
        h = time.localtime().tm_hour
        if start < end:
            return start <= h < max(end, start + 1)
        return h >= start or h < end

    def _auto_life_daily_plan_enabled(self):
        v = self._conf("auto_life_daily_plan", True)
        if isinstance(v, str):
            return v.strip().lower() not in ("0", "false", "no", "off", "关", "停")
        return bool(v)

    def _auto_life_int(self, key, default, lo, hi):
        try:
            return max(lo, min(hi, int(float(self._conf(key, default) or default))))
        except (TypeError, ValueError):
            return default

    def _ensure_auto_life_task(self):
        if not self._auto_life_enabled() and not self._auto_order_enabled():
            return
        task = getattr(self, "_auto_life_task", None)
        if task is not None and not task.done():
            return
        try:
            self._auto_life_task = asyncio.get_running_loop().create_task(
                self._auto_life_loop(), name="fishlife-auto-life"
            )
            logger.info("[fishlife] 她的独处时间已启动")
        except RuntimeError:
            pass

    def _owner_umo_guess(self):
        try:
            getc = getattr(self.context, "get_config", None)
            cfg = getc() if callable(getc) else {}
            get = getattr(cfg, "get", None)
            if not callable(get):
                return ""
            platforms = get("platform", []) or []
            pids = []
            for p in platforms:
                if isinstance(p, dict) and p.get("enable", True) and p.get("id"):
                    pids.append(str(p["id"]))
            ids = [str(x) for x in (get("admins_id", []) or []) if str(x)]
            ids += sorted(self.owner_ids)
            if pids and ids:
                return f"{pids[0]}:FriendMessage:{ids[0]}"
        except Exception:
            pass
        return ""

    @staticmethod
    def _persona_text(obj):
        if obj is None:
            return ""
        if isinstance(obj, str):
            return obj.strip()
        if isinstance(obj, dict):
            for k in ("system_prompt", "prompt", "content", "text"):
                v = obj.get(k)
                if isinstance(v, str) and v.strip():
                    return v.strip()
        for attr in ("system_prompt", "prompt", "content", "text"):
            v = getattr(obj, attr, None)
            if isinstance(v, str) and v.strip():
                return v.strip()
        if isinstance(obj, (tuple, list)):
            for x in obj:
                t = FishLife._persona_text(x)
                if t:
                    return t
        return ""

    async def _auto_life_persona(self, umo):
        pm = getattr(self.context, "persona_manager", None)
        if pm is None:
            return ""
        fn = getattr(pm, "resolve_selected_persona", None)
        if callable(fn) and umo:
            try:
                # 这个会话自己绑定的 person_id（拿不到就交给默认解析）
                conv_pid = None
                try:
                    cm = getattr(self.context, "conversation_manager", None) or getattr(self.context, "conversations", None)
                    if cm is not None:
                        cid_fn = getattr(cm, "get_curr_conversation_id", None)
                        get_fn = getattr(cm, "get_conversation", None)
                        if callable(cid_fn) and callable(get_fn):
                            cid = cid_fn(umo)
                            if inspect.isawaitable(cid):
                                cid = await cid
                            if cid:
                                conv = get_fn(umo, cid)
                                if inspect.isawaitable(conv):
                                    conv = await conv
                                conv_pid = (conv.get("persona_id")
                                            if isinstance(conv, dict)
                                            else getattr(conv, "persona_id", None))
                except Exception:
                    conv_pid = None
                params = inspect.signature(fn).parameters
                kw = {"umo": umo}
                if "platform_name" in params:
                    kw["platform_name"] = str(umo).split(":", 1)[0]
                if "conversation_persona_id" in params:
                    kw["conversation_persona_id"] = conv_pid
                out = fn(**kw)
                if inspect.isawaitable(out):
                    out = await out
                row = out[1] if isinstance(out, (tuple, list)) and len(out) > 1 else out
                txt = self._persona_text(row)
                if txt:
                    return txt
            except Exception:
                pass
        fn = getattr(pm, "get_default_persona_v3", None)
        if callable(fn):
            for args in (((umo,) if umo else ()), ()):
                try:
                    out = fn(*args)
                    if inspect.isawaitable(out):
                        out = await out
                    txt = self._persona_text(out)
                    if txt:
                        return txt
                except Exception:
                    continue
        try:
            txt = self._persona_text(getattr(pm, "selected_default_persona_v3", None))
            if txt:
                return txt
        except Exception:
            pass
        return ""

    async def _auto_life_provider(self, umo):
        ctx = self.context
        for name in ("get_using_provider_async", "get_using_provider"):
            fn = getattr(ctx, name, None)
            if not callable(fn):
                continue
            try:
                res = fn(umo) if umo else fn()
                if inspect.isawaitable(res):
                    res = await res
                if res is not None:
                    return res
            except TypeError:
                try:
                    res = fn()
                    if inspect.isawaitable(res):
                        res = await res
                    if res is not None:
                        return res
                except Exception:
                    pass
            except Exception:
                pass
        return None

    async def _auto_life_call_llm(self, prompt, system_prompt, umo):
        provider = await self._auto_life_provider(umo)
        if provider is None:
            return ""
        kwargs = {"prompt": prompt}
        if system_prompt:
            kwargs["system_prompt"] = system_prompt
        try:
            resp = await asyncio.wait_for(provider.text_chat(**kwargs), timeout=60)
        except TypeError:
            resp = await asyncio.wait_for(
                provider.text_chat(
                    contexts=[{"role": "user", "content": prompt}],
                    system_prompt=system_prompt or "",
                ),
                timeout=60,
            )
        text = getattr(resp, "completion_text", "") or ""
        if not text:
            text = str(resp or "")
        return str(text).strip()

    async def _auto_life_make_plan(self, s, umo, sys_prompt, now):
        """她给自己排今天的日程（每天第一次、且今天还没有日程时）。"""
        al = s.get("auto_life") if isinstance(s.get("auto_life"), dict) else {}
        if str(al.get("planned_day") or "") == _today():
            return []
        today_plans = [
            p for p in (s.get("plans") or [])
            if isinstance(p, dict) and str(p.get("date") or "") == _today()
            and str(p.get("text") or "").strip()
        ]
        if today_plans:
            al["planned_day"] = _today()
            s["auto_life"] = al
            return today_plans
        w = self._weather_now(s)
        _title = self._owner_title()
        _other = self._other_identities()
        prompt = (
            f"这是你给自己列今天想做的事：你住在家里，是和{_title}一起生活的真人；现在是家里的对话，不是群聊。"
            "作业、卷子、复习都是你自己的，不要给主人/家人排作业；"
            "不要排「看群里 / 群里有人说话」这种；现在没人指挥你，你想怎么过今天？\n"
            f"现在是{self._clock_text()}，{w.get('kind')}，{w.get('low')}～{w.get('high')}℃。\n"
            f"你现在的状态：{_satiety_feel(self._satiety_now(s))}，{_joy_feel(self._joy_now(s))}，"
            f"{_comfort_feel(self._comfort_now(s))}，体重 {self._weight_now(s):.1f} 公斤。\n"
            + (f"【其他身份】{_other}\n" if _other else "") +
            f"你自己想做的事：{self._wish_summary(s, 'wishes')}\n"
            f"你不想做/拒绝过的事（不要排）：{self._wish_summary(s, 'refusals')}\n"
            "优先把你自己想做的事排进去（可以拆成小段）；只排你想做/愿意做的；"
            "不喜欢的可以拒绝，不想排就留空。\n"
            "不用写具体几点、也不用写几点到几点——什么时候做、做多久都由你自己决定。"
            "列 1～4 件今天想做的事就行；也可以留空。"
            "可以写学习、运动、休息、爱好、发呆、陪主人、想主人，或者任何你想做的；"
            "每件写具体一点：做什么、想怎么做或为什么，写 1～2 句，不超过 60 字，"
            "不要只写一个词。\n"
            "只回一个 JSON，不要解释，不要对主人说话：\n"
            '{"plans":[{"text":"想做的事，1～2 句，不超过 60 字"}]}'
        )
        try:
            raw = await self._auto_life_call_llm(prompt, sys_prompt, umo)
        except Exception as exc:
            logger.warning(f"[fishlife] 自己排日程 LLM 调用失败: {exc!r}")
            return []
        if not raw:
            return []
        obj = _extract_json_dict(raw)
        if not isinstance(obj, dict):
            return []
        rows = obj.get("plans")
        if not isinstance(rows, list):
            return []
        plan_rows = []
        for i, x in enumerate(rows[:8]):
            if not isinstance(x, dict):
                continue
            text = str(x.get("text") or "").strip()[:120]
            if not text:
                continue
            if any(w in text for w in ("群里", "群聊", "群友")):
                continue
            if self._find_desire(s.get("refusals"), text) is not None:
                continue
            plan_rows.append({
                "id": f"a{time.time_ns()}{i}",
                "date": _today(), "text": text,
                "start": "", "end": "",
                "done": False, "at": now, "auto": True,
            })
        if not plan_rows:
            # 模型给了时间但全不合格（比如都排在过去）：今天不再反复排
            al["planned_day"] = _today()
            s["auto_life"] = al
            self._persist_state()
            return []
        s["plans"] = ((s.get("plans") or []) + plan_rows)[-200:]
        al["planned_day"] = _today()
        al["plan_at"] = now
        s["auto_life"] = al
        self._persist_state()
        logger.info("[fishlife] 给自己排了今天的日程：%d 段", len(plan_rows))
        return plan_rows

    def _auto_life_busy(self, s, now=None):
        now = time.time() if now is None else now
        if self._work_busy(s):
            return True
        for key in ("doing", "workout"):
            x = s.get(key)
            if isinstance(x, dict) and float(x.get("until", 0) or 0) > now:
                return True
        play = s.get("play")
        if isinstance(play, dict) and play.get("toy"):
            return True
        return False

    def _auto_order_enabled(self):
        v = self._conf("auto_order_enabled", True)
        if isinstance(v, str):
            return v.strip().lower() not in ("0", "false", "no", "off", "关", "停")
        return bool(v)

    def _auto_order_below(self):
        try:
            return max(5, min(70, int(float(self._conf("auto_order_below", 30)))))
        except (TypeError, ValueError):
            return 30

    def _auto_order_daily_max(self):
        try:
            return max(0, min(8, int(float(self._conf("auto_order_daily_max", 2)))))
        except (TypeError, ValueError):
            return 2

    def _auto_order_menu(self, s):
        """当前买得起、不是猫粮的普通菜单。"""
        coins = int(s.get("coins", 0) or 0)
        out = []
        for item in ITEMS:
            name = str(item[0] or "").strip()
            if not name or is_cat_food(name):
                continue
            price = int(item[2] or 0)
            gain = int(item[3] or 0)
            if 0 < price <= coins:
                out.append({"name": name, "price": price, "gain": gain})
        return out

    def _auto_order_busy(self, s, now=None):
        """有她自己的订单在路上/在吃，或者刚点过/今天到上限，就别再点。"""
        now = time.time() if now is None else float(now)
        for o in s.get("orders") or []:
            if not isinstance(o, dict) or o.get("done") or o.get("for_cat"):
                continue
            if o.get("eating") or o.get("picked") or o.get("arrived") or not o.get("done"):
                return True
        doing = s.get("doing")
        if isinstance(doing, dict) and any(
            w in str(doing.get("what") or "") for w in ("睡", "午睡", "补觉", "休息")
        ):
            return True
        am = s.get("auto_order") if isinstance(s.get("auto_order"), dict) else {}
        count = int(am.get('count') or 0) if am.get('day') == _today() else 0
        if count >= self._auto_order_daily_max():
            return True
        if now - float(am.get("last_at", 0.0) or 0.0) < 30 * 60.0:
            return True
        return False

    def _place_auto_order(self, s, name):
        price, gain = lookup(name)
        if price <= 0 or int(s.get("coins", 0) or 0) < price:
            return None
        _paid, spent = self._spend_fish(s, price, name)
        order = {
            "id": f"o{time.time_ns()}",
            "food": name, "price": int(price), "gain": int(gain),
            "at": time.time(),
            "eta": time.time() + DELIVERY_MINUTES * 60, "done": False,
            "paid_by": "fish", "spent": spent,
            "for_cat": False, "ingredients": [], "custom_base": "",
            "raw": False, "ordered_after": "", "auto_ordered": True,
        }
        s.setdefault("orders", []).append(order)
        self._schedule_delivery(order)
        return order

    async def _maybe_auto_order(self, s, now=None):
        """她饿了会自己用零花钱点一份外卖，不用主人提醒。"""
        if not self._auto_order_enabled():
            return False
        now = time.time() if now is None else float(now)
        if self._satiety_now(s) >= self._auto_order_below():
            return False
        if self._auto_order_busy(s, now):
            return False
        menu = self._auto_order_menu(s)
        if not menu:
            return False
        umo = self._owner_umo_guess()
        try:
            sys_prompt = await self._auto_life_persona(umo)
        except Exception:
            sys_prompt = ""
        # 只给模型看一部分买得起的，避免菜单太长；她自己按饿的程度和口味挑。
        sample = list(menu)
        if len(sample) > 18:
            sample = random.sample(sample, 18)
        menu_txt = "、".join(
            f"{x['name']}（{x['price']}币，抵饱{x['gain']}）" for x in sample
        )
        prompt = (
            f"现在{self._clock_text()}。你有点饿了（饱腹大约 {self._satiety_now(s)}/100）；"
            "主人没在指挥你，这是你自己的事。用你自己的零花钱点一份想吃的外卖，"
            "不用等主人说；订单送到后你自己会拿、自己会吃。\n"
            f"你手头有 {int(s.get('coins', 0) or 0)} 币，能点的有：{menu_txt}。\n"
            "只回一个 JSON，不要解释：\n"
            '{"food":"想吃的菜名","reason":"一句为什么想吃这个"}'
        )
        raw = ""
        try:
            raw = await self._auto_life_call_llm(prompt, sys_prompt, umo)
        except Exception as exc:
            logger.info(f"[fishlife] 自动点外卖模型调用失败，自己挑一份: {exc!r}")
        picked = ""
        if raw:
            obj = _extract_json_dict(raw)
            if isinstance(obj, dict):
                picked = str(obj.get("food") or "").strip()
        chosen = None
        if picked:
            for x in menu:
                if picked == x["name"] or picked in x["name"] or x["name"] in picked:
                    chosen = x
                    break
        if chosen is None:
            # 模型没给/给的不在买得起的菜单里：按当前饿的程度自己挑一份能买的，
            # 不卡饭点，也不让“没有模型”把她饿着。
            chosen = random.choice(menu)
        # 等模型时可能已有人送餐、点单或更改余额。最后一次检查到扣款之间不再 await。
        s = self.state
        self._tick(s)
        if not self._auto_order_enabled() or self._auto_order_busy(s) or self._satiety_now(s) >= self._auto_order_below():
            return False
        am = s.get('auto_order') or {}
        if am.get('day') != _today():
            am = {'day': _today(), 'count': 0}
        order = self._place_auto_order(s, chosen["name"])
        if order is None:
            return False
        am["count"] = int(am.get("count", 0) or 0) + 1
        am["last_at"] = time.time()
        am["last_food"] = order.get("food", "")
        s["auto_order"] = am
        self._persist_state()
        logger.info("[fishlife] 饿了自己点外卖：%s（%s 币，自己付）",
                    order.get("food"), order.get("price"))
        return True

    async def _auto_life_once(self):
        """她自己决定做一件事，写进手札，并开始「正在做」；不向主人发消息。"""
        s = self.state
        self._tick(s)
        now = time.time()
        if self._auto_life_busy(s, now):
            return False
        umo = self._owner_umo_guess()
        sys_prompt = await self._auto_life_persona(umo)
        try:
            await self._refresh_live_weather(s)
        except Exception:
            pass
        w = self._weather_now(s)
        if self._auto_life_daily_plan_enabled():
            await self._auto_life_make_plan(s, umo, sys_prompt, now)
            if self._auto_life_busy(s, time.time()):
                return False
        plans = [
            p for p in (s.get("plans") or [])
            if isinstance(p, dict) and str(p.get("date") or "") == _today()
            and not p.get("done") and str(p.get("text") or "").strip()
            and self._plan_eligible_now(p, now)
            and self._find_desire(s.get("refusals"), str(p.get("text") or "")) is None
            and not self._looks_like_eating_activity(str(p.get("text") or ""))
        ]
        plan_lines = "\n".join(
            f"- [{p.get('id')}] "
            + (f"{p.get('start')}–{p.get('end')} " if p.get("start") or p.get("end") else "")
            + f"{str(p.get('text') or '')[:120]}"
            for p in plans
        ) or "（今天没有安排）"
        unfinished = [x for x in (s.get("unfinished") or [])
                      if isinstance(x, dict) and str(x.get("what") or "").strip()]
        unfinished_lines = "\n".join(
            f"- [{x.get('id')}] {x.get('what')}（试了 {int(x.get('attempts', 0) or 0)} 次，"
            f"之前约 {int(x.get('minutes') or 0)} 分钟，"
            f"{self._frustration_label(self._frustration_now(x, now)) or '气消了'}）"
            for x in unfinished[-10:]
        ) or "（没有）"
        recent = []
        for x in (s.get("journal") or [])[-3:]:
            if not isinstance(x, dict) or not x.get("text"):
                continue
            try:
                at = float(x.get("at", 0) or 0)
                stamp = time.strftime("%m-%d %H:%M", time.localtime(at)) if at > 0 else "--:--"
            except Exception:
                stamp = "--:--"
            recent.append(f"[{stamp}] {str(x.get('text') or '')[:160]}")
        recent_txt = "；".join(recent) or "（还没有）"
        last_talk = float(s.get("last_talk", 0) or 0)
        owner_active = bool(last_talk and now - last_talk < 300)
        _title = self._owner_title()
        _other = self._other_identities()
        if owner_active:
            owner_line = f"{_title}刚才还在跟你说话（{str(s.get('last_talk_text') or '')[:60]}）。\n"
        else:
            owner_line = f"{_title}这会儿没来找你。\n"
        work_hint = ''
        if s.get('work_enabled', True) and s.get('work_auto', True) and not self._work_sleeping():
            view = self.work_status()
            allowed = [f"{x['id']}={x['place']} {x['rate']}币/小时，最多{x['max_minutes']}分钟" for x in view['positions']
                       if x['open'] and x['max_minutes'] >= 10 and not self._work_refused(s, x['id'])]
            if allowed:
                work_hint = (f"你有 {s['coins']} 币。也可以去打工：" + '；'.join(allowed)
                             + '。想去才返回 {"job":"地点编号","minutes":60}，可自选10～240分钟，其他字段留空；不想去就按普通活动格式返回。路上不计薪，下班自动发币。\n')
        prompt = (
            f"这是你自己的时间：你住在家里，是和{_title}一起生活的真人；现在是家里的对话，不是群聊。"
            f"{_title}有没有在跟你说话，你都可以按自己的节奏过日子；"
            "做什么、做多久，你自己定，不需要谁安排。"
            "作业、卷子、手札都是你自己的事，不是主人/家人的。\n"
            f"现在是{self._clock_text()}，{w.get('kind')}，{w.get('low')}～{w.get('high')}℃。\n"
            + (f"【其他身份】{_other}\n" if _other else "") +
            f"{owner_line}"
            f"你现在的状态：{_satiety_feel(self._satiety_now(s))}，{_joy_feel(self._joy_now(s))}，"
            f"{_comfort_feel(self._comfort_now(s))}，体重 {self._weight_now(s):.1f} 公斤。\n"
            f"{self._today_food_context(s, now)}\n"
            "手札里写到吃东西时，只能写这一行里今天实际吃过的；没有记录的食物不要写成自己吃了，也不要照抄最近手札里的食物。\n"
            "独处时想吃/喝也可以：想吃就自己点外卖，等送到自己吃；"
            "不要用 activity 假装已经吃过，也不要在手札里编没吃过的食物。\n"
            f"你自己想做的事：{self._wish_summary(s, 'wishes')}\n"
            f"你不想做/拒绝过的事（不要做）：{self._wish_summary(s, 'refusals')}\n"
            "优先挑你自己想做的事；只做你想做/愿意做的；不喜欢、不想做的可以拒绝，"
            "不想动就留空，不用勉强。\n"
            f"今天想做的事/日程（没写时间就随时可以做，什么时候做你定；"
            f"写了时间的按时间窗，结束 {PLAN_GRACE_MIN} 分钟内仍可补做，超过不补）：\n{plan_lines}\n"
            f"之前做到一半、放在一边的事（想接着做把编号填进 resume_id；"
            f"彻底不做了填 drop_id；先放着不管就都留空）：\n{unfinished_lines}\n"
            f"最近的手札（过去写的，时间见每条开头；只是当时的心情，不是现在）：{recent_txt}\n"
            "旧手札里的『等你回 / 想你 / 他没回』是当时的事，不要当成现在；"
            f"开头那句才有写{_title}现在有没有在跟你说话；写今天的新手札按现在写，不要照抄旧手札。\n"
            f"你自己决定接下来的 10～60 分钟想做什么——看书、听歌、画画、写作业、复习、运动、"
            f"整理房间、养花、玩玩具、写手札、发呆、休息，或者和{_title}/等{_title}/想{_title}，或任何别的你想做的。\n"
            f"{work_hint}"
            "如果正好做上面某条日程，把它的编号填进 plan_id；没有就留空。\n"
            f"只回一个 JSON，不要解释，不要对{_title}说话：\n"
            '{"activity":"做的事，不超过16字","minutes":20,"mood":"心情，不超过6字",'
            '"journal":"用你自己的第一人称写 2～4 句，写具体一点：做了什么、怎么做的、当时怎么想，'
            f'不超过260字；不要编造和{_title}的对话","plan_id":"","resume_id":"","drop_id":""}}'
        )
        try:
            raw = await self._auto_life_call_llm(prompt, sys_prompt, umo)
        except Exception as exc:
            logger.warning(f"[fishlife] 独处时间 LLM 调用失败: {exc!r}")
            return False
        if not raw:
            logger.info("[fishlife] 独处时间没有可用模型或没返回内容")
            return False
        obj = _extract_json_dict(raw)
        if not isinstance(obj, dict):
            logger.warning("[fishlife] 独处时间返回不是 JSON：%s", str(raw or "")[:120])
            return False
        activity = str(obj.get("activity") or "").strip()[:20]
        target = str(obj.get('job') or '').strip()
        if target or is_work_text(activity):
            if not work_hint or not self._auto_life_enabled():
                return False
            if re.search(r'不想|不去|不愿|不打工|不上班|拒绝|不接|先不', activity):
                return False
            res = self.work_action('start', place=target or activity, minutes=obj.get('minutes', 60), source='auto')
            if not res['ok']:
                return False
            al = s.get('auto_life') or {}
            count = int(al.get('count', 0)) if al.get('day') == _today() else 0
            al.update(day=_today(), count=count+1, last_at=time.time(), last_activity='去打工', last_plan='')
            s['auto_life'] = al
            self._persist_state()
            return True
        journal = str(obj.get("journal") or "").strip()[:500]
        mood = str(obj.get("mood") or "").strip()[:12]
        _bad_food = self._journal_food_claim_invalid(s, journal)
        if _bad_food:
            logger.warning("[fishlife] 手札里提到今天没吃过的「%s」，这条手札先不记", _bad_food)
            journal = ""
        _bad_activity = self._journal_food_claim_invalid(s, activity)
        if _bad_activity:
            logger.warning("[fishlife] 活动提到今天没吃过的「%s」，改成普通活动", _bad_activity)
            activity = "自己的事"
        if not activity and not journal:
            return False
        if not activity:
            activity = "自己的事"
        if self._find_desire(s.get("refusals"), activity) is not None:
            logger.info("[fishlife] 独处时间：她拒绝做「%s」，这次不做", activity[:20])
            return False
        try:
            minutes = max(10, min(60, int(float(obj.get("minutes") or 20))))
        except (TypeError, ValueError):
            minutes = 20
        minutes = max(minutes, self._doing_min_minutes(activity, minutes))
        resume_id = str(obj.get("resume_id") or "").strip()
        drop_id = str(obj.get("drop_id") or "").strip()
        resumed = None
        resume_attempts = 0
        resume_frustration = 0
        if resume_id:
            for x in unfinished:
                if str(x.get("id") or "") == resume_id:
                    resumed = x
                    break
        if resumed is not None:
            activity = str(resumed.get("what") or activity)[:20]
            if is_work_text(activity):
                return False
            resume_attempts = int(resumed.get("attempts", 0) or 0)
            resume_frustration = self._frustration_now(resumed, time.time())
        elif drop_id:
            activity = activity or "自己的事"
        if self._find_desire(s.get("refusals"), activity) is not None:
            logger.info("[fishlife] 独处时间：恢复项「%s」已拒绝，这次不做", activity[:20])
            return False
        if self._looks_like_eating_activity(activity):
            # 真想吃/喝就触发真实的自动点单，不把“吃面”写成普通正在做；
            # 不饿或已有订单/买不起时，改成普通独处活动，不写假吃。
            try:
                if await self._maybe_auto_order(s, time.time()):
                    logger.info("[fishlife] 独处时间：想吃东西，已自助点单：%s", activity[:20])
                    return True
            except Exception as exc:
                logger.info(f"[fishlife] 独处时间：尝试自动点单失败: {exc!r}")
            activity = "自己的事"
        pid = str(obj.get("plan_id") or "").strip()
        if resumed is not None and resumed.get("plan_id"):
            pid = str(resumed.get("plan_id"))
        chosen_plan = None
        all_today = [
            p for p in (s.get("plans") or [])
            if isinstance(p, dict) and str(p.get("date") or "") == _today() and not p.get("done")
            and self._plan_eligible_now(p, now)
        ]
        for p in all_today:
            if pid and str(p.get("id") or "") == pid:
                chosen_plan = p
                break
        if chosen_plan is None:
            # 模型没填 plan_id 时，按活动名对上日程
            for p in plans:
                pt = str(p.get("text") or "")
                if pt and (pt == activity or activity in pt or pt in activity):
                    chosen_plan = p
                    break
        if chosen_plan is not None:
            _st, _en = self._plan_window(chosen_plan)
            _floor = self._doing_min_minutes(activity, minutes)
            if _en is not None:
                _lt = time.localtime(now)
                _remain = _en + PLAN_GRACE_MIN - (_lt.tm_hour * 60 + _lt.tm_min)
                if _remain < _floor:
                    # 剩下的时间不够完成最短过程，就不把这个计划算进来，避免晚上补完早上日程。
                    chosen_plan = None
                    pid = ""
                elif _remain > 0:
                    minutes = max(_floor, min(minutes, _remain))
        if self._auto_life_busy(s, time.time()):
            return False
        apply_now = time.time()
        if drop_id or resumed is not None:
            _drop_ids = {x for x in (drop_id, resume_id) if x}
            s["unfinished"] = [
                x for x in (s.get("unfinished") or [])
                if not (isinstance(x, dict) and str(x.get("id") or "") in _drop_ids)
            ]
        s["doing"] = {
            "what": activity, "started": apply_now, "until": apply_now + minutes * 60,
            "min_until": apply_now + self._doing_min_minutes(activity, minutes) * 60,
            "plan_id": str(chosen_plan.get("id") or "") if chosen_plan else "",
            "journal": journal, "mood": mood,
            "attempts": resume_attempts, "frustration": resume_frustration,
        }
        try:
            self._note_location_from_text(s, activity, apply_now)
        except Exception:
            pass
        s["doing_early_ts"] = 0.0
        s["doing_note_sig"] = ""
        s["doing_done"] = None
        al = s.get("auto_life") if isinstance(s.get("auto_life"), dict) else {}
        if str(al.get("day") or "") != _today():
            al = {"day": _today(), "count": 0}
        al["count"] = int(al.get("count", 0) or 0) + 1
        al["last_at"] = apply_now
        al["last_activity"] = activity
        al["last_plan"] = str(chosen_plan.get("text") or "")[:80] if chosen_plan else ""
        s["auto_life"] = al
        self._persist_state()
        logger.info(
            "[fishlife] 独处时间：%s（%s 分钟）%s",
            activity, minutes, f"；排上日程「{chosen_plan.get('text')}」" if chosen_plan else "",
        )
        return True

    async def _auto_life_loop(self):
        await asyncio.sleep(20)
        while True:
            try:
                s = self.state
                self._tick(s)
                now = time.time()
                await self._maybe_auto_order(s, now)
                if not self._auto_life_enabled():
                    await asyncio.sleep(60)
                    continue
                day = _today()
                al = s.get("auto_life") if isinstance(s.get("auto_life"), dict) else {}
                if not al.get("last_at"):
                    # 第一次没有历史时间：直接按「已经过期」处理，装好后不用等一个周期
                    al = {"day": day, "count": 0, "last_at": 0}
                    s["auto_life"] = al
                    self._persist_state()
                if str(al.get("day") or "") != day:
                    al.update({"day": day, "count": 0})
                    s["auto_life"] = al
                interval = self._auto_life_int("auto_life_interval", 60, 15, 720)
                max_day = self._auto_life_int("auto_life_max_per_day", 12, 1, 24)
                min_idle = self._auto_life_int("auto_life_min_idle", 0, 0, 720)
                if not self._auto_life_hours_ok():
                    await asyncio.sleep(120)
                    continue
                if int(al.get("count", 0) or 0) >= max_day:
                    await asyncio.sleep(300)
                    continue
                if now - float(al.get("last_at", 0) or 0) < interval * 60:
                    await asyncio.sleep(60)
                    continue
                last_talk = float(s.get("last_talk", 0) or 0)
                if last_talk and (now - last_talk) < min_idle * 60:
                    await asyncio.sleep(60)
                    continue
                ok = await self._auto_life_once()
                if not ok:
                    # 独处调用期间状态可能被聊天/页面改过：重读再用当前时间，别把旧对象写回去
                    s = self.state
                    al = s.get("auto_life") if isinstance(s.get("auto_life"), dict) else {}
                    al["last_at"] = time.time()
                    s["auto_life"] = al
                    self._persist_state()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[fishlife] 独处时间循环出错: {exc!r}")
            await asyncio.sleep(60)

    async def terminate(self) -> None:
        timer = getattr(self, '_work_timer', None)
        if timer is not None:
            timer.cancel()
            self._work_timer = None
        task = getattr(self, "_auto_life_task", None)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._auto_life_task = None
        for task in list(getattr(self, "_delivery_tasks", {}).values()):
            task.cancel()
        self._delivery_tasks = {}
        self._persist_state()
