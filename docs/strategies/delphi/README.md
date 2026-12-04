# Delphi II：修复版 / 消融实验 / 波动率目标重构版

这套文件针对的是**另一个仓库** `jervis829/QuantPlatform` 里的策略
`scripts/seed_delphi_strategies.DELPHI_STRATEGY_CODE`（Delphi II v5.0，
支撑阻力 + 缠论分型）。这里放三个可直接用的产物 + 一套测试，用来回答
「v5.0 的数字里，哪些来自设计、哪些来自 bug、哪些只是拟合」。

| 文件 | 作用 | 怎么用 |
| --- | --- | --- |
| `delphi_v5_1_fixed.py` | v5.0 的逻辑 + 8 项修复，每项一个开关（默认=已修复） | 作为 `code` 上传，参数沿用 v5.0 payload |
| `delphi_v6_vol_target.py` | 重构版：删掉走廊参数，换成波动率目标 + 组合热预算 | 同上，参数用 v6 的默认值 |
| `run_ablation.py` | 15 个变体 × 3 标的，跑消融 + 随机入场对照，出 CSV/Markdown | `python3 run_ablation.py --dry-run` 先看计划 |
| `../../backend_api_python/tests/test_delphi_v5_1_logic.py` | 29 个测试，用桩 SDK 直接驱动 `on_bar` | `pytest tests/test_delphi_v5_1_logic.py` |

> 这些文件放在 QuantDinger 仓库里只是**归档 + 测试**：策略跑在 QuantPlatform，
> 所以两个模块都是自包含的单个代码块，不 import 本仓库任何东西。

---

## 1. `delphi_v5_1_fixed.py` —— 只修错，不改策略

入场/离场逻辑逐行保留。8 项改动都能单独关掉，关掉就退回 v5.0 的行为，
因此 A/B 时差异只来自修复本身。

| 编号 | 问题 | 修法 | 关掉的开关 |
| --- | --- | --- | --- |
| F1 | 日线每 24 根 K 线滚动，缺一根 1H 就永久错位 | 按 `open_time_ms // 86400000` 的 UTC 日界结算；不足 `min_day_bars` 的天丢弃 | `utc_day_roll=False` |
| F2 | 结构止损被 `min/max` 静默夹进 [3.5, 6] ATR，止损落进结构内部 | 超界直接**放弃这笔交易**，止损永远在结构外侧 | `sr_stop_mode="clamp"` |
| F3 | 激活阈值用入场 ATR，止损距离用 `max(入场, 当前)` ATR | 全程 `entry_atr`，一个 ATR 定义 | `lock_entry_atr=False` |
| F4 | 止损后下一根就能再进，震荡里连环止损 | `cooldown_bars=24` | `cooldown_bars=0` |
| F5 | `one_pb_per_impulse` 每次破新高都重置，等于没有 | 脉冲带身份：入场标记 used，失效或超 `impulse_rearm_bars` 才算新脉冲 | `impulse_dedupe=False` |
| F6 | 90% 名义上限几乎总是生效，`risk_pct=4.5%` 是摆设 | 上限提为参数 `max_notional_frac`，并记录 `_diag` 里谁真正约束了仓位 | `max_notional_frac="3.0"` |
| F7 | `BaseModel` 默认值还是 v4.x 的（`max_dist 6.0`、`short_trail 5.0`、突破引擎开、分型关…） | 默认值对齐 v5.0 实际下发的 payload | — |
| F8 | 无法检验「入场信号有没有信息」 | `entry_mode="random"`：同趋势门、同止损、同仓位，只随机入场时点（确定性 LCG） | — |

关于 F6 的定量结论（`test_notional_cap_binds_and_realised_risk_is_below_risk_pct`）：

```
risk_usdt = eq × 4.5%
denom     = max(stop_dist, 5×ATR_1H)
raw_qty   = risk_usdt / denom
max_qty   = eq × 0.90 / price

raw_qty > max_qty  ⟺  5×ATR_1H < 5% × price  ⟺  ATR_1H < 1% × price
```

BTC/ETH 的 1H ATR 常年是价格的 0.3%–0.6%，所以上限**永远**生效：单笔实际风险
≈ `0.90 × 5×ATR/price` ≈ **1.4%–2.7%**，空头再乘 0.5 → 0.7%–1.3%。
`risk_pct` 放进参数空间去扫，结果不会动 —— 现在这件事有测试钉住了。

新增的参数（12 个）**不是新的自由度**，是审计开关：默认值就是修复后的行为，
`run_ablation.py` 用它们逐个回退。不要去网格搜索它们。

---

## 2. `delphi_v6_vol_target.py` —— 用波动率目标替代走廊缩放

删掉 `soft_dist_atr_d`、`short_max_dist_atr_d`、`extended_size_mult`、
`short_size_mult`、`risk_pct`、`use_atr_risk_sizing`，以及三处死代码
（1H 箱体突破引擎、空头 TP1、动能停滞离场）。换成：

```
notional_frac = clamp(target_vol_annual / realised_vol_20d, 0, max_gross_frac)
heat_frac     = (max_portfolio_heat / assumed_concurrent_symbols) × price / stop_dist
frac          = min(notional_frac, heat_frac)
qty           = eq × frac / price
```

- **可加总**：`max_portfolio_heat=6%`、3 个标的 → 每标的 2% 风险预算。
  v5.0 是每个标的各 90% 名义，三个高相关币同时满仓就是 270% 毛敞口。
- **可比较**：35% 年化波动在 BTC / ETH / SOL 上是同一个风险，而「90% 名义」
  是三个不同的风险。
- **自动防追高**：高潮顶的已实现波动很高 → 仓位自动变小，不需要
  `soft/max/short_max` 三个距离阈值去近似波动率。
- **风险是输出而不是输入**：`risk_pct` 消失，单笔风险由止损宽度和热预算决定。

注意：pydantic 默认忽略未知字段，所以把 v5.0 的 payload 直接喂给 v6
不会报错 —— 但走廊那几个值是**死的**。`run_ablation.py` 里的 `V6_DROP`
已经把该剔的剔掉了。

---

## 3. `run_ablation.py` —— 用表格做决定

```bash
export QP_ADMIN_API_KEY=...            # 和 seeder 同一个 key
export QUANT_API_BASE_URL=http://127.0.0.1:8000

python3 docs/strategies/delphi/run_ablation.py --dry-run      # 只写 ablation_plan.json
python3 docs/strategies/delphi/run_ablation.py                # 15×3 = 45 次回测
python3 docs/strategies/delphi/run_ablation.py \
    --variants abl_fixed,abl_random_entry,abl_v6_voltarget --symbols BTC/USDT:USDT
```

产物：`out/ablation_results.csv`、`out/ablation_summary.md`、
`out/ablation_raw_reports.json`（原始报告，便于事后算 R 分布）。
已完成的 run 会复用，`--force` 才重跑。

变体矩阵：

| 变体 | 回答的问题 |
| --- | --- |
| `abl_fixed` | 基准：v5.0 逻辑 + 8 项修复 |
| `abl_dayroll_off` | 收益里有多少依赖日线按 UTC 结算 |
| `abl_stop_clamp` | v5.0 的止损夹取贡献了多少（通常是"贡献了亏损"） |
| `abl_cooldown_off` | 冷却值不值得 |
| `abl_impulse_v50` | 脉冲失效的守卫到底拦住了什么 |
| `abl_risk_live` | 让 `risk_pct` 真正生效后，收益是变大还是变小 |
| `abl_breakout_only` | S/R 分型引擎 vs v4.x 箱体突破引擎 |
| `abl_both_engines` | 双引擎共振是加分还是加噪 |
| `abl_no_sr_touch` | S/R 邻近距离过滤是不是装饰 |
| `abl_no_pullback` | 回撤深度过滤是不是装饰 |
| `abl_no_slope` | 日线斜率过滤值多少 |
| `abl_no_reversal_exit` | 日线反转离场加分还是减分 |
| **`abl_random_entry`** | **决定性问题：入场信号有没有信息** |
| `abl_v6_voltarget` | 重构后是否保住收益、缩小标的间离散 |
| `abl_v6_heat_3` | 热预算减半后还剩多少收益（判断收益是否来自杠杆） |

判定规则（写在生成出来的 Markdown 末尾）：

1. `abl_random_entry` 不显著输给 `abl_fixed` → 入场逻辑没有信息，剩下的只是
   趋势 beta + 仓位。
2. 任何 `abl_no_*` 与 `abl_fixed` 的差异在噪声内 → 那个过滤器是装饰，删掉，
   而不是继续调它。
3. 先看 `trades`：低于 ~50 笔时，收益列没有决策价值。

---

## 4. 测试

```bash
cd backend_api_python
python3 -m pytest tests/test_delphi_v5_1_logic.py -q
```

29 个测试，全部不需要数据库/网络：用桩 `quant_platform` SDK 直接驱动
`on_bar`，覆盖 F1（含缺口与短日）、F2（三种止损情形 + clamp 兼容）、
F3、F4（含端到端：止损后 `_cooldown_until` 生效）、F5（去重/失效/超时）、
F6（上限与 risk 预算两种约束的定量结果）、F8（确定性）、v6 的波动率缩放与
热预算上限、以及消融矩阵本身的完整性（变体不得给模型发未知参数）。

> 本沙箱的 Python 是 3.11.2，装不上仓库 `requirements.txt`（numpy 要求
> ≥3.11.5），所以整套后端测试跑不起来，本文件用
> `--noconftest` 单独跑通：`python3 -m pytest tests/test_delphi_v5_1_logic.py --noconftest -q`
> → **29 passed**。在没有该限制的环境里直接 `pytest` 即可。

---

## 5. 建议的推进顺序

1. 先跑 `abl_random_entry` + `abl_fixed`（6 次回测，最便宜）。这一组不过关，
   后面都不用做。
2. 再跑修复组（`dayroll_off` / `stop_clamp` / `cooldown_off` / `impulse_v50`），
   把 v5.0 的历史数字拆成「设计」与「bug」两半。
3. 然后跑组件组（`no_*` / `breakout_only` / `both_engines`），删掉装饰性过滤器。
4. 最后在同一窗口跑 `v6_voltarget`；然后把平台窗口切到 2019–2022 重跑
   `abl_fixed` 与 `abl_v6_voltarget` 作为**真**样本外（`--out-dir out/oos`）。
   窗口由平台配置决定，本脚本不伪造日期字段。
