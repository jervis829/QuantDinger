# KY88 Binance Spot Market-Making — 实现 / 回测 / 验证 / 优化

来源文章：
- https://x.com/ky88nasdaq/status/2130204438568873998
- https://x.com/ky88nasdaq/status/2130899095447572508

## 数据统一目录
所有 K 线数据统一放在：`docs/strategies/delphi/data/`
- 已有：`{SYMBOL}_1h.csv`（19 个币，2019-2026）
- 新增：`{SYMBOL}_1m.csv`（BTC/ETH/BNB/SOL/XRP/DOGE，各 40000 根，含 taker 主动买卖流）
- 格式：`timestamp(秒) , open, high, low, close, volume[, taker_base, taker_quote, trades]` + 同名 `.meta.json`

## 目录
- `src/` 策略与回测框架（见 `src/make_report.py` 中的产物清单）
- `reports/` 全部回测/验证结果 JSON
- `FINAL_REPORT.md` **最终结论报告（务必先读这个）**

## 结论摘要（诚实版）
| 口径 | 年化 | 回撤 | 达标 |
|---|---|---|---|
| touch 乐观成交模型 | 数百%~数千% | <30% | 不成立（不扣排队/成交衰减） |
| exponential 论文口径·1m·alpha 实测标定 | test 均值 17.4% | <1% | 部分（未到 100%） |
| exponential 论文口径·1m·稳健滚动目标 | test 均值 5.3% | <1% | 未达标 |
| exponential 论文口径·1h | test 均值 −3.4% | <20% | 未达标（亏损） |

**“稳定年化 100%+”无法在本数据与本模型口径下达标**：唯一能轻松达标的成交模型
（`touch`）不扣排队与成交衰减，与文章自己的 `nu(d)=A0*exp(-k*d)` 到达模型矛盾。
另外该策略强 regime 依赖：下跌段（如 BTCUSDT valid 窗口 −25%）做市持续接货，
收益可从 +30% 翻到 −50%。上线前必须做 L2 逐笔回放 + paper trading。

## 复现
```bash
python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
python -m src.signal_ic            # 信号 IC 检验
python -m src.selfcheck            # 模拟器自检（合成数据）
python -m src.walkforward --interval 1m --fill-model exponential
python -m src.calibrated_test --interval 1m --fill-model exponential
python -m src.robust_walkforward --interval 1m --fill-model exponential
python -m src.make_report          # 生成 FINAL_REPORT.md
```
