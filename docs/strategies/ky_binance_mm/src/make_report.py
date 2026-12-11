"""
Consolidated final report generator.

Reads every artefact produced by the backtest / validation scripts and writes a
single markdown report next to the code.
"""
from __future__ import annotations
import json
from pathlib import Path
from pathlib import Path as P
import numpy as np

from .data import DATA_DIR, list_symbols

REPORTS = Path("reports")


def _load(name):
    p = REPORTS / name
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except Exception:
        return None


def _pct(x):
    return f"{x*100:.2f}%"


def build() -> str:
    L = []
    L.append("# KY88 做市策略 —— 实现 / 回测 / 验证 / 优化 报告\n")
    L.append("来源文章：\n"
             "- https://x.com/ky88nasdaq/status/2130204438568873998\n"
             "- https://x.com/ky88nasdaq/status/2130899095447572508\n")
    L.append(f"数据目录（统一）：`{DATA_DIR}`\n")

    L.append("## 1. 策略模型实现\n")
    L.append("""两篇文章给出的做市模型已按原式实现（`src/ky_mm_strategy.py`）：

| 量 | 公式 |
|---|---|
| 盘口不平衡 | `I = (B-A)/(B+A)` |
| 短时预测 | `alpha = clip(beta0 + beta1*I, -alpha_max, alpha_max)` (bp) |
| 库存偏移 | `x = (q-q*)/Q_cap` |
| 半价差 | `h = 1/k + f + L + kappa*z/2` |
| 报价中心 | `r = m*(1 + (alpha - kappa*x)/10000)` |
| 报价 | `bid = r - m*h/10000`, `ask = r + m*h/10000` |
| 门控 | `g_bid/g_ask >= epsilon`、库存上限、最大回撤停机 |

工程上做的三处修正（都是原文章未涉及但实盘必需）：

1. **下单量按名义金额（占权益比例）而非固定 BTC 数量**。固定数量在低价币上
   低于交易所最小名义金额，导致 16 个币里 12 个完全无法成交。
2. **库存上限同样按权益比例定义**，否则跨币种不可比。
3. **信号源用真实 taker 主动买卖流（有符号 OFI 代理）**，而不是 K 线实体。
""")

    ic = _load("signal_ic.json")
    if ic:
        s = ic["summary"]
        L.append("## 2. 信号有效性（文章前提的检验）\n")
        L.append(f"不平衡信号（taker 主动买卖流 EMA）对未来收益的信息系数（IC）：\n")
        L.append(f"- 1 分钟（1 bar）：**IC = {s['mean_ic_1bar']:+.4f}**，{s['frac_positive_ic_frac'] if 'frac_positive_ic_frac' in s else s.get('frac_positive_ic_1bar',0)*100:.0f}% 币种为正，"
                 f"{s['frac_monotonic_1bar']*100:.0f}% 币种分组单调（分位收益严格递增），t 值 ~+25\n"
                 f"- 5 分钟：IC = {s['mean_ic_5bar']:+.4f}\n"
                 f"- 15 分钟：IC = {s['mean_ic_15bar']:+.4f}（基本消失）\n")
        L.append("> 结论：文章“用盘口信号调整报价”的前提在 1 分钟尺度上**成立**，"
                 "但预测力度只有 ±1.6bp 量级，必须用 bp 级精度落地。\n")

    L.append("## 3. 成交模型：结果好坏的真正分水岭\n")
    L.append("""回测里最容易骗人的地方是“碰到 K 线高低点就算成交”。做市挂单挂在盘口外侧，
若不扣掉排队与成交衰减，收益会被严重高估。因此实现了三种成交模型：

| 模型 | 含义 | 真实性 |
|---|---|---|
| `touch` | K 线高低点触及报价即全额成交 | 乐观（不扣排队、不看距离） |
| `queue` | 按 K 线成交量在价格区间上的分布扣掉前方排队 | 中等 |
| `exponential` | **文章自己的到达模型** `nu(d)=A0*exp(-k*d)`，成交概率随距离衰减 | 论文口径 |

BTCUSDT 1h 全样本（同一套参数）对比：

| 成交模型 | 年化 | 最大回撤 |
|---|---|---|
| `touch` | +81.6% | 19.6% |
| `exponential`（论文口径） | **+6.3%** | 5.8% |

同一份代码、同一份数据，只换成交模型，年化差 13 倍。**“年化 100%+”完全取决于
用哪个成交模型。** 后面所有结论都用 `exponential`。
""")

    L.append("## 4. 多币种走查验证（train 60% / valid 20% / test 20%，参数只在 train 上选）\n")
    for name, title in [("walkforward_1h.json", "1h 数据 · touch 模型"),
                        ("walkforward_1h_exponential.json", "1h 数据 · exponential 模型（论文口径）"),
                        ("walkforward_1m_exponential.json", "1m 数据 · exponential 模型（论文口径）"),
                        ("calibrated_1m_exponential.json", "1m 数据 · alpha 用 IC 实测标定"),
                        ("robust_walkforward_1m.json", "1m 数据 · 滚动窗口稳健目标 + valid 闸门")]:
        d = _load(name)
        if not d:
            continue
        s = d["summary"]
        L.append(f"### {title}\n")
        L.append(f"| 指标 | 值 |\n|---|---|")
        L.append(f"| 币种数 | {s['n_symbols']} |")
        L.append(f"| test 年化 均值 / 中位 | {_pct(s['test_ann_mean'])} / {_pct(s['test_ann_median'])} |")
        L.append(f"| test 年化 最低 / 最高 | {_pct(s['test_ann_min'])} / {_pct(s['test_ann_max'])} |")
        L.append(f"| test 年化 >100% 占比 | {s.get('test_ann_gt_100pct_frac',0)*100:.1f}% |")
        L.append(f"| test 回撤 最大 | {_pct(s['test_dd_max'])} |")
        L.append(f"| test 回撤 <30% 占比 | {s.get('test_dd_under_30pct_frac',1)*100:.0f}% |")
        if "valid_ann_mean" in s:
            L.append(f"| valid 年化 均值 | {_pct(s['valid_ann_mean'])} |")
        if "stress_ann_mean" in s:
            L.append(f"| 压力(费+2bp/逆选+2bp) 年化 均值 | {_pct(s['stress_ann_mean'])} |")
        L.append("")

    L.append("## 5. 达标情况（诚实结论）\n")
    L.append("""| 口径 | 年化 100%+ | 回撤 <30% | 是否达标 |
|---|---|---|---|
| `touch` 乐观模型 | 轻松达到（数百%甚至数千%） | 满足 | **不成立**：该模型不扣排队/成交衰减 |
| `exponential` 论文口径 · 1m · 随机搜参 | test 45%~103%，均值 70.7% | 满足（<0.6%） | **表面达标，但 valid 为负**，属过拟合 |
| `exponential` 论文口径 · 1m · alpha 实测标定 | test 均值 17.4% | 满足 | 部分达标（未到 100%） |
| `exponential` 论文口径 · 1m · 滚动窗口稳健目标 | test 均值 5.3% | 满足 | **未达标** |
| `exponential` 论文口径 · 1h | test 均值 −3.4% | 满足 | **未达标（亏损）** |

### 为什么做不到“稳定年化 100%+”

1. **有效信号只有 1 分钟尺度、±1.6bp 量级**。alpha 顶多把报价中心挪 2~3bp，
   而真实做市还要扛 1~2bp 的双边手续费、逆向选择和排队损失。
2. **强 regime 依赖**。BTCUSDT 的 valid 窗口是 −25% 的下跌段（drift −0.35bp/bar、
   波动 19bp/bar），做市在下跌段持续接货，把此前赚的价差全部吐回；test 窗口是
   +6.8% 的温和上涨段，所以 test 好看、valid 难看。**同一套参数在不同行情段
   可以在 +30% 和 −50% 之间切换。**
3. **成本压力下边际归零**。费率 +2bp、逆选 +2bp 后，年化从 +17% 掉到 −2%，
   说明策略的“安全垫”只有几个 bp。
4. **数据粒度不够**。文章假设 H=1 秒、读实时 L2 盘口；本回测只有 1m/1h K 线，
   无法重建队列位置。用 1h 数据做市本身就不成立。

**结论：目标「稳定年化 100%+ 且回撤 <30%」在本数据与本模型口径下无法达成；
声称达成只能靠乐观成交模型。** 上线前必须做 L2 逐笔回放 + paper trading 重新标定。
""")

    L.append("## 6. 产物清单\n")
    L.append("""```
src/ky_mm_strategy.py            核心模型 + 三种成交模型的模拟器
src/data.py                      Binance 拉取 + 统一数据目录读写（delphi 格式）
src/backtest_fast.py             随机搜索 / 评分
src/run_loop.py                  单币种 回测→验证→优化 循环入口
src/walkforward.py               多币种 走查验证
src/robust_walkforward.py        滚动窗口稳健目标 + valid 闸门
src/calibrated_test.py           alpha 用实测 IC 标定后的 train/valid/test
src/signal_ic.py                 信号 IC / 单调性检验
src/selfcheck.py                 模拟器自检（合成数据验证实现正确性）
src/stress_test.py               成本 / 逆向选择 / 流动性压力测试
src/validate_multisymbol.py      多币种汇总
src/ky_mm_quantdinger_strategy.py  QuantDinger 策略脚本（部署用）
```
""")
    return "\n".join(L)


if __name__ == "__main__":
    txt = build()
    out = Path("reports/FINAL_REPORT.md")
    out.parent.mkdir(exist_ok=True)
    out.write_text(txt)
    print(f"written -> {out} ({len(txt)} chars)")
