# Delphi II：修复版 / 消融实验 / 波动率目标重构版

策略本体是 **Delphi II v5.0**（支撑阻力 + 缠论分型）。它最初写在
`jervis829/QuantPlatform` 的 `scripts/seed_delphi_strategies.py` 里，只能用
那套 SDK 跑，本实例加载不了。

所以这里有两份实现：

- **`delphi_v5_qd.py`**：按 Strategy API V2 重写的移植版，**在本实例直接能跑**，
  配套 `run_local_backtest.py` 本地做消融。
- `delphi_v5_1_fixed.py` / `delphi_v6_vol_target.py`：同一套修复与重构，保持
  QuantPlatform SDK 形态，给那套平台用。

两边回答的是同一个问题：v5.0 的数字里，哪些来自设计、哪些来自 bug、哪些只是
对样本的拟合。

| 文件 | 作用 | 怎么用 |
| --- | --- | --- |
| **`delphi_v5_qd.py`** | **本实例可跑的移植版**（Strategy API V2），v5.0 逻辑 + 8 项修复 + v6 波动率目标，全部由参数切换 | 和任何 v2 策略一样，进回测中心 / 本地 runner |
| **`run_local_backtest.py`** | **本地跑消融**：拉 1H K 线 → 跑 16 个变体 → 出 CSV/Markdown。不碰任何外部服务 | `--list-variants` 先看矩阵 |
| `delphi_v5_1_fixed.py` | QuantPlatform SDK 原版修复（给那套平台用） | 作为 `code` 上传 |
| `delphi_v6_vol_target.py` | QuantPlatform SDK 上的波动率目标重构版 | 同上 |
| `run_ablation.py` | 对着 QuantPlatform API 跑同一套消融 | `--dry-run` 先看计划 |
| `requirements-local.txt` | 本地 runner 需要的**全部**依赖（6 个包），**不要**装整个后端 | `pip install -r ...` |
| `tests/test_delphi_v5_qd_strategy.py` | 移植版 7 个测试（真的会成交，不是空曲线） | `pytest tests/test_delphi_v5_qd_strategy.py` |
| `tests/test_delphi_v5_1_logic.py` | 原版 29 个测试（桩 SDK，逐项验证 8 个修复） | `pytest tests/test_delphi_v5_1_logic.py` |

> 四个策略模块都是自包含的单个代码块，不 import 对方平台的任何东西：
> `*_qd.py` 用 Strategy API V2，`*_fixed.py` / `*_v6.py` 用 QuantPlatform SDK。
> `run_local_backtest.py` 用前者，`run_ablation.py` 用后者。

---

## 0. 在本实例里直接跑（推荐的入口）

原版 Delphi 是给 QuantPlatform SDK 写的，这里跑不起来。`delphi_v5_qd.py` 是
按 Strategy API V2 重写的移植版：入场规则、缠论分型几何、每一个阈值都照搬，
所以同一套消融矩阵可以在本地跑完，不需要第二个服务。

```bash
cd ~/quantdinger-src

# 1) 看矩阵
python3 docs/strategies/delphi/run_local_backtest.py --list-variants

# 2) 第一次拉 1H K 线（币安公共 REST，无需 key），落盘到 data/ 复用
python3 docs/strategies/delphi/run_local_backtest.py --fetch --start 2023-10-15 --end 2026-07-01

# 3) 跑全部 16 个变体 × 3 个标的
python3 docs/strategies/delphi/run_local_backtest.py

# 还是先跑最便宜的一档
python3 docs/strategies/delphi/run_local_backtest.py --variants baseline,v50_literal,random_entry
```

输出：`out/delphi_local_results.csv`、`out/delphi_local_summary.md`。

### 两个必须知道的环境变量

Strategy API V2 **只有在 `QD_STRATEGY_RUNTIME_WORKER=1` 时才真正加载策略函数**，
而且没有 Landlock 时拒绝执行用户代码。少任何一个，回测都会"成功"返回一条
平线——不报错，最坑的一种失败。

- `tests/conftest.py` 已经给了第一个；直接写脚本时要自己设。
- macOS 没有 Landlock，`run_local_backtest.py` 会自动设
  `SAFE_EXEC_ALLOW_NO_LANDLOCK=1` 并打印警告；在 Linux 上用 `--confined` 关掉它。

```bash
# 等价的手写版本
QD_STRATEGY_RUNTIME_WORKER=1 SAFE_EXEC_ALLOW_NO_LANDLOCK=1 python3 - <<'EOF'
...
EOF
```

### 收益必须先过 beta 这一关

报表里有一张 `Exposure and the beta question`:

| 列 | 含义 |
| --- | --- |
| `buy & hold` | 同一段时间直接持有该标的的收益（按引擎实际交易的 K 线区间截取） |
| `excess` | 策略收益 − 持有收益。**唯一能回答"策略有没有加东西"的列** |
| `avg exposure` | 平均总敞口（0.9 = 九成名义本金，2.7 = 三倍杠杆） |
| `time in mkt` | 有仓位的 K 线占比 |
| `ret/exp` | 收益 ÷ 平均敞口；**平均敞口低于 0.25x 时显示 n/a**，否则就是除以接近零 |

为什么必须有这张表:一个"随机入场 + 宽止损"的对照,在牛市里靠**待在场内的时间**
就能赢过慎重的引擎。不比 `excess` 和 `exposure`,会把 beta 当成 alpha。

`Full metrics` 里还有几列是给"同样收益、不同质量"用的:`avg trade` / `median` /
`std`(每笔对初始权益的影响及其离散度)、`t`(均值 ÷ 标准误)、`hold (h)`(平均持仓小时数)。

**`t` 是这张表里最该看的一列。** `|t| < 2` 意味着"平均每笔赚多少"和它的噪声分不开,
这时候正确的动作是**凑样本**(更多标的、更多年份),而不是再调一个参数。

`Pooled across symbols` 把所有标的的交易合并成一行 —— 一个变体真正的样本量是它
在所有标的上打出的全部交易,而不是单标的那一行。`Exit anatomy` 列出离场原因构成
—— 注意 `*_trail_stop`(吊灯移动后的止损)和 `*_stop_triggered`(初始结构止损)是
两件事,混在一起看会误判"止损太紧"。

`random_sparse` 是同一虚无假设的**低频率**版本(`random_entry_prob=0.002`),
用来回答:"随机入场赢,是因为它更聪明,还是因为它更频繁?"

### 换时间窗口做样本外

`--start/--end` 现在会真正**截取**数据,而不是只影响下载:

```bash
# 熊市 / 震荡窗口(缓存没覆盖会自动补下,约 4 万根)
python3 docs/strategies/delphi/run_local_backtest.py --fetch \
  --start 2021-11-10 --end 2023-01-01 \
  --variants baseline,wider_stop,random_entry,random_sparse --symbols BTC
```

以前这两个参数只管下载,缓存命中后直接拿整段数据跑 —— 那会把"样本外"变成
"把样本再跑一遍"。现在会按窗口切片;缓存不覆盖时会重下合并,并在日志里说明。

**下载是断点续传的。** 七年的 1H 历史约 6.5 万根 = 65 页,公网 REST 长跑会掉连接:

- 每页最多重试 3 次(指数退避);
- **已经下到的数据不会被丢弃** —— 早先的版本在拿到 SSL EOF 时清空了 2 万根,
  然后在下一个端点从零重来,最后一个字节都没留下;
- 提前结束时会保留已下载部分并提示,下次运行**并集合并**进缓存,从上次的游标继续;
- 缓存旁边有个 `*.meta.json` 记住"这个窗口已经问过交易所了"。SOL 2020-08 才上市,
  请求 2019 起始永远不可能"被覆盖",没有这个记录就会**每次运行都重下全量**。

想更稳就一个标的一个标的下载,失败一次只损失一个:

```bash
... --fetch --start 2019-01-01 --end 2026-07-01 --symbols BTC
... --fetch --start 2019-01-01 --end 2026-07-01 --symbols ETH
```

缓存和窗口完全不重叠又没给 `--fetch` 时,现在会直接告诉你该补哪条命令,而不是
先打印"用现有数据"再报 0 根。

**时间戳单位是自动识别的。** CSV 里的 `timestamp` 可能是秒、毫秒、微秒、纳秒或
ISO 字符串(本项目自己都写出过秒和毫秒两种)。单位猜错不会报错,只会让每根 K 线
落在 1970 年,然后你要的窗口切出 0 根 —— 一种最悪的失败方式:静默且自信。所以
`_epoch_unit()` 按数量级判断,`tests/test_delphi_local_runner.py` 钉住了四种单位
与 ISO 字符串。**之前写坏的缓存会自动被正确读出来,不用重下。**

### 交易太少,先看漏斗

一笔都不成交和"策略失效"看起来一模一样,收益列都是噪声。所以 `diag` 参数会
在回测里统计每一个拒绝原因,`--diagnose` 打开它并打印漏斗:

```bash
python3 docs/strategies/delphi/run_local_backtest.py --diagnose --symbols BTC
```

```
[diag  ] rejection funnel:
           20000  1H bars processed                                  (bars)
            1743  skipped: warm-up / before trade_start              (warmup)
            1368  skipped: daily trend not established               (gate_no_trend)
            1714  fractals found                                     (fractals)
             771  fractals rejected: impulse already used            (gate_impulse)
              66  fractals rejected: extreme not near EMA20/50/neck  (gate_sr_distance)
            5916  skipped: too extended (> max_dist_atr_d)           (gate_dist_far)
               3  entries taken                                      (entries)
```

读法:**先看哪一列最大**。`gate_dist_far` 最大说明是"离 EMA50 太远"这条硬否决
在卡;`gate_impulse` 最大说明脉冲复用规则太紧;`fractals` 很小说明分型本身
就稀有。改参数之前先确认卡在哪一层,否则会同时动十个旋钮。

计数器是累计值,每 250 根 K 线输出一行,最后一行才是全量结果。

**`stop_rejected_wide` 是唯一一个不该"修"的漏斗。** 仓位本来就是按止损距离
反比缩放的(`notional = risk_pct × close / stop_dist`),一个 20 ATR 的止损和一个
3 ATR 的止损亏掉的是同样 1% 的权益。也就是说"止损太宽就放弃"并没有换来更低
的风险,只换来了更小的样本 —— 8 个标的 7 年才 97 笔,合并 t 只有 0.9。
`wide_accept` 就是把这个否决拆掉、让样本变大的那一行。**当 t 卡在 1 附近时,
正确的动作是加样本,不是调参。**

### 报错怎么办

**`ModuleNotFoundError: No module named 'flask_cors'`** —— 以前会在这里挂掉，现在不会了。
`app/__init__.py` 会建整个 Flask 应用（CORS、蓝图、配置），而跑回测只需要
numpy + pandas。runner 现在会先试真正的 `app`，失败就注册一个空的包占位
（`__path__` 指向 `app/`），子模块照常导入，Flask 根本不建。你会看到一行

```
[env   ] app/__init__.py is not importable here (ModuleNotFoundError: ...).
         Using a bare package stub: data loading and the v2 engine work,
```

这是**正常**的，不是降级运行：数据加载和引擎都是真代码，只是跳过了 Web 层。

**`TypeError: unsupported operand type(s) for |: '_GenericAlias' and 'NoneType'`**
—— 解释器太老。Xcode 自带的 `/usr/bin/python3` 是 3.9,而 v2 引擎用了 PEP 604
的 `int | None`,3.9 会在 import 时就求值它,所以炸在 `market_context.py` 里。
两条路,任选:

```bash
# A) 用你已经构建好的后端镜像跑,不装任何东西(python 3.12 + pandas 都在里面)
cd ~/quantdinger-src
docker run --rm -v "$PWD:/repo" -w /repo --entrypoint python \
  quantdinger-backend:local \
  docs/strategies/delphi/run_local_backtest.py --variants baseline --symbols BTC

# B) 装个新解释器
brew install python@3.12 && python3.12 -m venv .venv-backtest \
  && .venv-backtest/bin/pip install -r docs/strategies/delphi/requirements-local.txt \
  && .venv-backtest/bin/python docs/strategies/delphi/run_local_backtest.py --list-variants
```

B 的依赖就 6 个包(`requirements-local.txt`),引擎链上会 `import` 到 Flask、
prometheus_client、cryptography —— 它们只为满足导入,回测路径一行都用不到,
所以**不要**去装整个后端。

A 的好处:`docs/strategies/delphi/data/` 里的 CSV 已经下好,挂到 `/repo` 直接复用,
不会重下;结果照样写回宿主的 `out/`。镜像名用 `docker images | grep quantdinger` 确认。

其它常见报错：

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `this repo needs Python 3.10 or newer` | 用了 Xcode 的 python3(3.9) | 上面的 A 或 B |
| `missing python packages: numpy, pandas` | 系统 python 没装科学计算包 | `python3 -m venv .venv-backtest && .venv-backtest/bin/pip install -r docs/strategies/delphi/requirements-local.txt` |
| `sandbox network isolation requires Linux` / `sandbox filesystem isolation requires Linux` | macOS 没有 seccomp / Landlock，这两个是 Linux 内核设施 | runner 在 darwin 上自动设 `SAFE_EXEC_ALLOW_NO_SECCOMP=1`；手工跑就照报错里给的变量名设 |
| `strategy sandbox memory limit could not be applied` | macOS 内核不执行 `RLIMIT_AS`（numpy 走的 mmap 不受限），worker 因此拒绝运行 | runner 在 darwin 上自动设 `SAFE_EXEC_ALLOW_NO_MEMORY_LIMIT=1` 并告警；手工跑就自己加这个环境变量 |
| `the v2 engine needs a package that is not installed here: flask` | venv 里只装了 numpy/pandas | 同上；引擎链上还要 `flask` / `prometheus_client` / `cryptography`,**都只是为了能被 import,回测本身不用** |
| `repo data client unavailable` → `could not download` | 网络到不了币安（公司网/代理/TLS 拦截） | 挂代理，或手动放 CSV 到 `data/BTCUSDT_1h.csv` |
| `no candles returned` | 该标的没有永续合约 | 换 `--exchange`，或改用现货符号 |
| 回测 0 笔成交、曲线是平的 | 环境变量没生效，或区间太短没完成预热（1400 根 1H） | 见上一节；确认 `QD_STRATEGY_RUNTIME_WORKER=1` |

### 移植版与原版的差异（引用数字前必读）

1. **成交模型**：这边的引擎在收盘下单、下一根开盘成交；原版是 STOP_MARKET 在
   止损价成交。所以**绝对收益与原平台不可比**，只有本文件内部的变体之间可比。
2. **资金费率**不计入（v2 引擎没有）。空头越多，低估越明显——这正是 v6 把
   空头仓位按波动率压小的另一个理由。
3. **杠杆**：默认 `--leverage 3`，对应策略里 `allow_leverage(max_leverage=3)`；
   原版没有这个上限。
4. **严格程度**：`sr_touch_atr=1.2` 是拿 1H ATR 去卡日线均线，命中本来就稀少
   （原版两年半也只有几十笔）。合成数据上它几乎不触发，因此测试里放宽到
   5.0 —— 这是**测试参数**，不是建议值。真实数据请用默认值。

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
python3 -m pytest tests/test_delphi_v5_1_logic.py -q   # 29 个：原版逻辑，桩 SDK
python3 -m pytest tests/test_delphi_v5_qd_strategy.py -q  # 7 个：移植版，真引擎
```

29 个测试，全部不需要数据库/网络：用桩 `quant_platform` SDK 直接驱动
`on_bar`，覆盖 F1（含缺口与短日）、F2（三种止损情形 + clamp 兼容）、
F3、F4（含端到端：止损后 `_cooldown_until` 生效）、F5（去重/失效/超时）、
F6（上限与 risk 预算两种约束的定量结果）、F8（确定性）、v6 的波动率缩放与
热预算上限、以及消融矩阵本身的完整性（变体不得给模型发未知参数）。

`--diagnose` 的漏斗也在测试里:`diag=1` 必须真的产出计数器,且拒绝原因之和
大于零 —— 一个只报零的漏斗和没有漏斗一样。

`test_delphi_v5_qd_strategy.py` 跑的是真引擎：断言**成交笔数 > 0**（防"静默平线"）、
随机对照可复现、两个引擎都能被选中、v6 定仓不爆仓、以及每个审计开关都真的改变了
结果（如果两个开关都不影响结果，说明它们是死的，消融那一行就是噪声）。

> 本沙箱的 Python 是 3.11.2，装不上仓库 `requirements.txt`（pandas 要求
> ≥3.11.5），所以整套后端测试跑不起来，这两个文件用 `--noconftest` 单独跑通：
> `29 passed` 与 `7 passed`。在没有该限制的环境里直接 `pytest` 即可。

---

## 5. 建议的推进顺序

1. 先跑 `abl_random_entry` + `abl_fixed`（6 次回测，最便宜）。这一组不过关，
   后面都不用做。
2. 再跑修复组（`dayroll_off` / `stop_clamp` / `cooldown_off` / `impulse_v50`），
   把 v5.0 的历史数字拆成「设计」与「bug」两半。
3. 然后跑组件组（`no_*` / `breakout_only` / `both_engines`），删掉装饰性过滤器。
4. 最后跑 `v6_voltarget`；再把 `--start/--end` 切到 2020–2022 重跑
   `baseline` 与 `v6_voltarget` 作为**真**样本外。

本地版（`run_local_backtest.py`）的变体名：`baseline` / `v50_literal` /
`dayroll_off` / `stop_clamp` / `cooldown_off` / `impulse_v50` / `risk_live` /
`breakout_only` / `both_engines` / `no_sr_touch` / `no_pullback` / `no_slope` /
`no_reversal_exit` / `random_entry` / `v6_voltarget` / `v6_heat_3`，以及
**按 2023-10~2026-07 BTC 漏斗排序的阶梯**：`no_break_required` /
`multi_pb` / `rearm_12` / `wider_stop` / `arm_96`。

阶梯不是"把参数都放松一遍"，每一行对应漏斗里的一个大数字：

| 变体 | 关掉什么 | 对应漏斗里的哪一列 |
| --- | --- | --- |
| `no_break_required` | `require_fresh_impulse` | `gate_impulse_not_ready`（要求 48H 突破） |
| `multi_pb` | `one_pb_per_impulse` | `gate_impulse_used`（脉冲只能用一次） |
| `rearm_12` | 缩短 `impulse_rearm_bars` | 同上，但保留结构 |
| `wider_stop` | `sr_max_stop_atr` 6→9 | `stop_rejected_wide` |
| `arm_96` | 延长 `fractal_arm_bars` | `arm_expired` |

`impulse` 的两半在实现里是分开的，因为**原因不同、修法不同**：
`require_fresh_impulse` 是"只在突破后的回撤里买"（结构性），
`one_pb_per_impulse` 是"这次突破只能用一次"（记账）。漏斗会把两者分开计数。

---

## 6. `delphi_v7_core.py` —— 换架构，不是换参数

前面所有变体都建立在同一个假设上：**先找一个罕见形态，再决定买多少**。八标的
七年跑完之后，这个假设被数据否掉了：

| | 收益 | 回撤 | 在场时间 | 笔数 |
| --- | --- | --- | --- | --- |
| v5.1 `wider_stop` | +8% ~ +120% | −23% ~ −50% | 1% ~ 6% | 97 |
| 随机入场（同止损带） | −25% ~ −69% | −46% ~ −79% | 3% ~ 7% | 139 |
| 买入持有 | +60% ~ +2086% | −77% | 100% | — |

入场确实比随机好（八标的配对 t ≈ 2.9），但合并 t 只有 0.9 —— **因为它七年只
做了 97 笔，且 97% 的时间不持仓**。收益来自 BTC 上的五笔交易。这不是能调稳定
的东西，这是一个占空比 2% 的罕见事件探测器。

所以 v7 反过来：**制度决定持多少，而不是决定买不买。**

* 日线制度（`close > EMA50_d`、`EMA20_d > EMA50_d`、EMA50 斜率向上）给出方向；
* 仓位 = `core_target_vol / 已实现年化波动`，上限 `core_max_gross`；
* 离场只有两条：制度翻转，或从持仓期最高收盘回撤 `core_trail_atr_d` 个日线 ATR；
* 没有分型、没有回撤深度、没有 S/R 邻近、没有脉冲、没有确认窗口。一个都不留。

```bash
python docs/strategies/delphi/run_core_backtest.py \
  --start 2019-01-01 --end 2026-07-01 \
  --symbols BTC,ETH,SOL,BNB,XRP,ADA,DOGE,AVAX \
  --variants core
```

`run_core_backtest.py` 复用 `run_local_backtest.py` 的加载器、指标定义和 beta 表，
**所以两边的数字可以直接对读**（同一引擎、同一成交模型、同一手续费）。输出在
`out/delphi_core_results.csv` / `out/delphi_core_summary.md`。

变体：`core`（默认）/ `core_long_only` / `core_trail3` / `core_no_trail` /
`core_lever2`。后四个都是一次只动一个轴。

### 第一轮结果作废：两个实现缺陷

2026-11-30 那次八标的实跑（`core` BTC +687% / −87%，XRP −99.9%，`core_lever2`
全线爆仓）**不能用来判断这个架构**，因为文件里有两处错：

**1. `order_target_percent` 会乘杠杆。** 契约里 percent 是"购买力的百分比"：

```python
target_value = equity * order.value * self.leverage     # runtime.py:1696
```

所以 `order_target_percent(0.33)` 在 3 倍杠杆下买的是 **0.99x 权益**，不是
0.33x。策略以为自己一直在 0.5x 左右，实际跑在 1.5x —— 这就是 `core` 在八标的
上平均暴露 1.62x、而上限写着 1.00 的原因，也是回撤能到 −87% 的原因。现在改成
按数量下单（`order_target(symbol, target * equity / close)`），数量不受杠杆
放大，上限才是上限。

顺带一个对 v5 的含义：`max_notional_frac = 0.90` 在 3 倍杠杆下等于 **2.7x**
名义仓位，不是 0.9x。v5 的收益数字（从权益曲线量出来的）不受影响，但"每笔风险
1%"这个说法要改成约 3%。

**2. 台账用"上一个目标"当参照，而不是当前持仓。** 一个 1.0x 的仓位亏掉 40%
权益后自然变成 1.7x，而目标还是 "1.0"，于是什么都不发，漂移自我强化。现在的
判断依据是 `amount * close / equity`，并且漂移只在满足"距上次调仓 ≥24 根 K 线"
时才处理 —— 否则每根 K 线都对齐一次波动率目标，会把一次回测变成 2487 笔"交易"、
5074 次成交，手续费比策略本身还贵。

修完之后合成数据上的冒烟：`core` 23 笔、平均暴露 0.36x、回撤 −19.5%、
`cap_breach = 0`。**真实数据必须重跑，上面那张表作废。**

### 修复后的八标的实跑（2026-11-30，可读）

| | BTC | ETH | SOL | BNB | XRP | ADA | DOGE | AVAX |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `core` 收益 / 回撤 / 暴露 | 514% / −43% / 0.55x | 325% / −54% / 0.44x | 424% / −48% / 0.32x | 704% / −51% / 0.52x | −55% / −84% / 0.40x | 467% / −50% / 0.38x | 308% / −48% / 0.34x | 423% / −42% / 0.33x |
| `core_long_only` | 505% / **−31%** / 0.32x | 312% / **−43%** / 0.26x | 456% / **−41%** / 0.16x | 484% / **−46%** / 0.30x | 82% / **−58%** / 0.16x | 443% / **−33%** / 0.14x | 257% / **−40%** / 0.11x | 401% / **−30%** / 0.12x |
| 买入持有 | 485% | 978% | 2086% | 2088% | 408% | 164% | 1821% | 60% |

三条结论：

1. **空头只买到风险。** 关掉空头后回撤 8/8 更小，收益少 5%（367% 对 389% 的标
   的平均），而暴露几乎少一半。按每单位暴露算，只做多 BTC +1569% 对 935%。
   Calmar 只做多 7/8 更高。
2. **制度过滤确实有信息。** 只做多 31%–46% 的时间在场、平均暴露 0.11–0.32x，却在
   BTC/ADA/AVAX 上跑赢满仓持有；BTC 用 0.32x 拿到 505%，持有是 1x 拿 485%。
3. **XRP 是唯一一个连只做多都打不过持有的标的**（82% 对 408%，回撤 −58%）。别剔
   掉它，那会变成挑选数据；它说明这套制度在长期横盘+插针的标的上不成立。

`core_lever2`（风险预算翻倍 + 空头）一栏是全表最差的 Calmar：收益 630%–2284%，
回撤 −62% 到 −98%。**风险预算是线性的，回撤不是。**

### 扫参结果：参数是平的，冠军和默认分不开（2019-2022，6 标的）

12 组配置，长仓，按 mean Calmar 排名。**关键是最后两列**：

| config | mean Calmar | Δ vs 默认 | **t vs 默认** | worst | episodes |
| --- | --- | --- | --- | --- | --- |
| `ema20_30` | 1.85 | +0.23 | **+0.7** | 1.12 | 133 |
| `slope8` | 1.69 | +0.07 | +1.5 | 1.01 | 106 |
| `slope2` | 1.63 | +0.01 | +0.1 | 0.86 | 112 |
| `ema20_50`（默认） | 1.62 | 0 | — | 1.03 | 105 |
| `ema20_50_macd` | 1.59 | −0.03 | −0.2 | 0.83 | 97 |
| `ema50_100` | 1.50 | −0.12 | −0.4 | 0.28 | 65 |
| `ema30_60` | 1.49 | −0.13 | −0.6 | 0.48 | 95 |
| `ema10_30` | 1.48 | −0.14 | −0.5 | 0.76 | 151 |
| `ema20_60` | 1.36 | −0.26 | −1.4 | 0.53 | 100 |
| `ema30_90` | 1.33 | −0.29 | −1.1 | 0.87 | 72 |
| `ema50_200` | 1.25 | −0.37 | −1.0 | −0.13 | 50 |
| `macd` | 1.23 | −0.39 | −1.2 | 0.50 | 80 |

**冠军 `ema20_30` 对默认的配对 t = 0.7。** 六个标的里它赢三个（ETH +0.69、BNB
+0.69、ADA +1.25）输三个（BTC −0.04、SOL −0.33、AVAX −0.90）。这不是"找到了更好
的参数"，这是**同一个策略换了个标签，差异落在噪声里**。

三个附带结论：

1. **MACD 没有带来新信息。** `ema20_50_macd`（两者同时成立）1.59 ≈ 默认 1.62；
   单独用 `macd` 1.23 更差，而且回撤最深（−40%），因为它少掉了"收盘价在慢线上方"
   和斜率这两个条件 —— 它更松，不是更准。
2. **太慢的会失灵。** `ema50_200` 的 worst Calmar 是 **−0.13**（AVAX −11.8%），
   episode 只有 50 次。7 年只做 50 次决策的系统，单标的方差大到没有意义。
3. **标的选择比参数选择重要得多。** 同一个默认配置，跨标的的 Calmar 从 1.03 到
   2.29（跨度 1.26）；而 12 组配置的均值跨度只有 0.62。**你选哪个币，比你把 EMA
   调成 20/30 还是 20/50 重要一倍。**

所以：**默认保持 `ema20_50`。** 不是因为它是第一名，而是因为第一名和它分不开 ——
在没有证据的时候改参数，只是把噪声写进默认值。

**下一步（3 分钟，不是 30 分钟）**：把 `ema20_30` 套到那 8 个样本外标的上，跟已记录
的基准（平均 Calmar 0.285、赢持有 6/8、timing dd 见上表）直接对打：

```bash
python docs/strategies/delphi/run_core_backtest.py \
  --symbols LTC,LINK,DOT,ATOM,TRX,BCH,ETC,UNI --variants core_long_only \
  --params '{"core_slow_ema":30}'
```

判据（同样先写死）：**平均 Calmar > 0.285、赢持有 ≥ 6/8、mean timing dd 更小。**
三条全过才换默认；否则记录"扫参未通过"，继续用 EMA20/50。

### 样本外验证通过：6/8（2026-11-30）

8 个从未参与设计的标的（LTC/LINK/DOT/ATOM/TRX/BCH/ETC/UNI），参数一个不动，
`core_long_only` + EMA20/50：

| | LTC | LINK | DOT | ATOM | TRX | BCH | ETC | UNI |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 策略 Calmar | −0.02 | 0.13 | 0.38 | 0.37 | **0.98** | 0.09 | 0.18 | 0.17 |
| 持有 Calmar | −0.01 | **0.17** | −0.22 | −0.17 | 0.78 | 0.01 | −0.02 | −0.12 |
| 收益 | −8.8% | +51.7% | +99.4% | +120.5% | +757% | +37.1% | +51.7% | +44.7% |
| 持有 | −7.5% | +156.9% | −76.0% | −67.2% | +1758% | +8.4% | −9.8% | −48.8% |

**6/8，平均 Calmar 0.285 对 0.053** —— 预先写死的判据（≥6/8 且平均优势为正）
**通过**。加上设计标的的 5/8，累计 **11/16**。

但要看清这 6 分是怎么来的：**其中 4 分赢在持有正在亏钱**（DOT −76%、ATOM −67%、
ETC −9.8%、UNI −48.8%），策略在这些标的上做到 +37% 到 +120%，靠的是**离场，不是
入场**。在持有真正赚钱的两个标的里，赢一个（TRX）、输一个（LINK，+52% 对 +157%）。

### 一个更有用的诊断：回撤里有多少是择时亏的

0.17x 的仓位亏出 −51% 的回撤，这不可能是 beta —— 按 0.17x 敞口扛住标的 −90% 的
暴跌，只该亏 15 个点。剩下 35 个点是**买在假突破上再砍掉**。

所以报告新增两列，把回撤拆开：

* `beta dd` = 该平均敞口 × 持有的最大回撤（"什么都不做、只承担这些 beta"的成本）
* `timing dd` = 实际最大回撤 − `beta dd`（择时在多空切换上亏掉的部分）

八个样本外标的全部是 timing 主导：

| | LTC | LINK | DOT | ATOM | TRX | BCH | ETC | UNI |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `beta dd` | −16% | −15% | −11% | −13% | −29% | −15% | −13% | −11% |
| `timing dd` | **−42%** | **−35%** | −22% | −23% | −11% | **−39%** | −25% | −27% |

**这就是下一轮该修的东西。** 制度过滤确实躲开了崩盘（否则 Calmar 不会赢），但它在
震荡里被反复打脸的成本，比它躲开的 beta 还大。而"多久算一次趋势"正是 EMA 长度决
定的事 —— 所以扫参现在有了明确目标，不是"找一个更好看的 Calmar"，而是
**压低 timing dd，同时不丢掉样本外的 6/8**。

### 剩下的唯一杠杆：分散（`portfolio_from_curves.py`）

到这里所有参数层面的问题都问完了，答案一致：**换指标 +0.02~+0.23（t 0.2~0.7），换
trail ±0.00。** 剩下能改善的东西不是参数，是把多个这样的本子同时持有 —— 这是这门
学科里唯一免费的午餐。

`run_core_backtest.py` 现在会为每个 (variant, symbol) 写一条权益曲线到
`out/core_curves/<variant>_<symbol>.csv`；`portfolio_from_curves.py` 把同一 variant
的所有曲线按等权合并：

```bash
python docs/strategies/delphi/portfolio_from_curves.py --variant core_long_only
```

规则很硬：每个 sleeve 先归一化到 1，再取算术平均（= 1/K 资金、sleeve 之间不调仓），
且只在**所有 sleeve 都有数据的 K 线**上合并 —— 晚开始的标的不能被追认为早就有收益。

**读法：把组合 Calmar 跟"最好的那个 sleeve"比，不是跟平均值比。** 事后挑出最好的标
的不是能力，组合才是对"没人能提前知道哪个最好"的诚实回答。如果组合 Calmar 明显高于
平均 sleeve 而接近最好的那个，那说明分散确实在起作用；如果它只是平均值，说明这些
标的同涨同跌，分散没有意义。

结果如下。

### 分散：结果（8 个与 16 个 sleeve）

等权、sleeve 之间不调仓，两个窗口各跑一次（2020-09 起，受最晚上市的标的限制）：

| | 8 个样本外 sleeve | 16 个 sleeve |
| --- | --- | --- |
| 组合收益 | +100.01% | +203.33% |
| 年化 | +12.73% | +21.20% |
| 最大回撤 | −30.41% | −29.47% |
| **组合 Calmar** | **0.42** | **0.72** |
| 平均 sleeve Calmar | 0.26 | 0.48 |
| 最好 sleeve Calmar | 0.88（TRX） | 1.06（AVAX） |
| 相对平均的增益 | 1.64x | 1.49x |
| 打赢多少个 sleeve | 7 / 8 | 11 / 16 |

**我在上一轮写下的预判：组合 Calmar 落在 0.5–0.8、回撤 −20%~−30%。第一个错了，第二个压在边界上。**
样本外组合是 0.42 —— 低于我给的下界。原因写下面。

#### 分散在回撤上是成立的，一次不差

16 个 sleeve 的平均最大回撤是 **−41.9%**，组合是 **−29.47%**（0.70x）。
组合的回撤**比 16 个 sleeve 里的任何一个都低** —— 包括回撤最小的 AVAX（−30.35%）。
这是教科书上那句话：等权组合消掉的是个体风险，不是市场风险。

#### 但它没有赢过"只做 BTC"

BTC sleeve 自己：Calmar **1.00**、回撤 **−30.69%**、年化 **+30.74%**。
等权组合：Calmar **0.72**、回撤 **−29.47%**、年化 **+21.20%**。

**回撤几乎一样，年化少 10 个百分点。** 因为等权把 1/16 的钱交给了 LINK（−11.6%，回撤 −50.8%）
和 LTC（+2.6%，回撤 −58.6%）—— 两个六年没赚到钱的 sleeve。分散买到的是"不用挑"，
代价是把钱也分给了挑错的那些。

而"不用挑"这件事本身仍然有价值：**在 16 个标的里，等权组合的 Calmar 位于第 69 百分位**
（只输 AVAX/BTC/TRX/SOL/ADA 五个），而你不需要在 2020 年 9 月知道这五个是谁。
样本外 8 个里它打赢 7 个。

#### 为什么我的预判偏高：这是 16 个 ticker，不是 16 个赌注

平均 sleeve Calmar 只有 0.48，等权最多把它抬到 0.72（1.49x），而不是 sqrt(16) 那种抬法。
平均回撤从 −41.9% 只降到 −29.5%，同样远不到 sqrt(16)。
两个数字指向同一个东西：**sleeve 之间高度相关**。加密只有一个大因子，制度翻转是
全市场同时发生的，所以回撤也同时发生 —— 没有东西可以互相抵消。

（诊断命令会把这个数打出来，见下一段。）

#### 「高收益」这一半，是仓位问题不是信号问题

单个 sleeve 的平均暴露是 **0.11x–0.39x**，16 个等权合起来约 **0.185x** —— 也就是
**81% 的钱一直空着**。年化 21.20% 是拿 18.5% 的资本赚的。

这不是"策略赚得少"，是"资本用得少"。但把它乘上去不是免费的：杠杆让收益和回撤
一起走（前面量过，`core_long_2x` 的 Calmar 与 1x 在 8/8 个标的上相同）。
5.4 倍才到满仓，年化会到 180% 量级，回撤也会到 −90% 以上 —— 那不是"稳定"。

**所以 0.72 就是这个设计的天花板，除非改结构，而不是改倍数。**

#### 工具现在会自己回答"还能不能靠加 sleeve 降回撤"

`portfolio_from_curves.py` 多打了三行，都是白送的（读 CSV，秒级）：

```
pairwise correlation of sleeve returns  mean +0.5x
  least  AAA/BBB +0.xx   most CCC/DDD +0.xx
drawdowns  mean sleeve -41.89%   portfolio -29.47%   (ratio 0.70x)
portfolio trough 2021-05-19T...
  14 of 16 sleeves bottom out within 90 days of it
```

相关系数按**所有共有 K 线**算，空仓的 K 线算作 0 收益 —— 那正是要被摊薄的东西。
只取"两边都在场"的 K 线会把组合的好看虚增出来。

从 −41.9% 降到 −29.5%（0.70x）反推，平均 rho 大概在 **0.5–0.6**。工具跑一遍就能
证实或推翻这个推算 —— 如果它打出来是 0.15，那说明回撤另有原因，我的推理错了。

#### 下一步只有一个假设，判据先写在这里

如果 rho 高且谷底扎堆（"这是一次市场事件"），唯一的修法不是加 sleeve，是**同时让所有
sleeve 空仓** —— 一个跨标的的市场闸门（例如"市场 sleeve 空仓时，组合整体空仓"）。

**判据（在看到任何结果之前写下）：**

1. 组合 Calmar 必须同时在设计 8 标的和样本外 8 标的上都上升；
2. 上升必须来自回撤下降，不能来自少亏的反弹 —— 也就是说收益可以降，但降幅必须
   小于回撤的降幅；
3. 只做一个版本，不扫闸门的宽度/阈值。

三条全过才换默认。如果 rho 打出来其实很低，那**不做这个实验** —— 答案是加 sleeve，
不是加闸门。

> **结果：rho = +0.40，低于 0.5。实验取消，未实施。** 见下一节的"分散到此用尽"。

### 诊断出来了：rho 0.40，闸门实验取消，分散到此用尽

| | 16 个 sleeve | 8 个样本外 sleeve |
| --- | --- | --- |
| 平均两两相关 rho | **+0.40** | **+0.41** |
| 最相关的一对 | BTC/ETH +0.65 | DOT/LINK +0.53 |
| 最不相关的一对 | DOGE/TRX +0.19 | TRX/UNI +0.25 |
| 谷底在组合谷底 ±90 天内的 sleeve | 5 / 16 | 3 / 8 |
| 回撤比值（组合 / 平均 sleeve） | 0.70x | 0.70x |
| 组合谷底时间 | 2023-10-12 | 2023-09-11 |

**我预判 rho 落在 0.5–0.6，实际是 +0.40。这是这一轮里我第三次预判失败。**

按预注册的规则："如果 rho 低于 0.5，这个实验不做。" **市场闸门实验取消。** 判据不
改、阈值不动、也不"再想想"。谷底也没有扎堆：16 个 sleeve 只有 5 个在组合谷底附近
见底，8 个里只有 3 个。

#### 但理论是对的，我猜错的是输入

等权组合的波动率是 σ·sqrt((1+(K−1)ρ)/K)：

| | 预测的波动率比 | 实测的回撤比 |
| --- | --- | --- |
| K=8, rho=0.41 | 0.696 | **0.70** |
| K=16, rho=0.40 | 0.661 | 0.70 |

8 个 sleeve 那一组是精确命中。所以回撤降得不多不少，**正好是 0.40 这个相关系数允许
它降的量** —— 不是理论失效，是我把输入猜大了。

#### 所以"再加 sleeve"的天花板也知道了

K→∞ 时这个比值收敛到 sqrt(ρ) = **0.63**。现在是 **0.70**。

**再加多少个 sleeve，回撤最多再降 10%。** 分散这条路走到头了 —— 不是因为相关性
高，而是因为 0.40 的相关性本身就把上限锁死在 0.63。

### 把止损压到 2%：一次失败的实验，和一个被它暴露出来的错误

用 `core_trail_atr_d = 0.4`（≈2%，正好是 50x 的强平距离）跑 8 个样本外标的：

| | 默认（≈30%） | trail 0.4（≈2%） |
| --- | --- | --- |
| 收益 | +8.80 … +757% | **−11.6 … −36.7%（8/8 全负）** |
| 平均 Calmar | 0.285 | **−0.115** |
| 持仓时长 | 349–694 小时 | **16–22 小时** |
| 在场时间 | 33–53% | 6–13% |
| episode 标准差 | 24% | **1.47%** |
| episode 均值 | +2.86%（t 2.4） | **−0.10%（t −2.9）** |

**episode 标准差从 24% 掉到 1.47%** 是这件事的全部：这个策略的期望值整个活在
右尾里。把右尾切掉，剩下的均值是**显著为负**的（t −2.9，1896 笔）。

但这个实验也暴露了我自己的一个错误：**我用"跟踪止损"去实现"固定止损"。**
trail 是从最高点回落 2%，价格一涨，止损跟着涨 —— 这是**砍赢家**的止损。
而"亏 5U 就认输、赢了让它跑"要的是**入场时定死、一路不动**的止损。两件事相反。

所以加了 `core_hard_stop_atr_d`：**从入场价算起的固定距离，不随价格上移**，默认 0.0
（关闭，所有历史结果不变）。它才是"用止损算仓位"能对着定价的那个数 —— 因为
只有它在一笔交易开始前就是已知的。

#### 固定止损：也测了，判据没过

`core_hard_stop_atr_d = 0.4`（≈2%）和 `0.8`（≈4%），8 个样本外标的：

| | 无固定止损 | 4% 固定 | 2% 固定 | 2% 跟踪（上一节） |
| --- | --- | --- | --- | --- |
| 平均收益 | **+144.2%** | +115.4% | +83.3% | （8/8 全负） |
| **平均最大回撤** | **−43.56%** | −44.67% | **−43.16%** | — |
| 平均 Calmar | **0.285** | 0.246 | 0.199 | −0.115 |
| episodes | 403 | 511 | 711 | 1896 |
| 平均每笔 | **+2.86%** | +1.81% | +0.94% | −0.10% |
| `t episode` | **2.4** | 2.3 | 1.9 | −2.9 |
| 胜率区间 | 23.5–40.8% | 16.4–34.8% | 10.9–27.2% | 30.8–37.7% |

预注册的三条判据：`t ≥ 2`（2% 那条只有 **1.9，挂**）、`≥6/8 为正`（6/8 与 7/8，过）、
**两个宽度都要过（挂）**。**判据没过，不换默认。**

**真正的发现是这张表单调，而且回撤那一行几乎不动**：一个 2% 的逐笔止损，把平均回撤从
−43.56% 压到 **−43.16%（只降 0.4 个百分点）**，同时把平均收益从 +144% 砍到 +83%。

为什么：这本书的回撤不是"某一笔亏太大"造成的，是**很多笔小亏连续发生**造成的。止损
把每笔亏损砍到 2%，代价是笔数从 403 涨到 711、胜率从 23–41% 掉到 11–27%。你付了
1/3 的收益，换回来的是 0.4 个百分点的回撤。

顺带说公平话：**"胜率 × 盈亏比" 这个框架在单笔层面是成立的。** 2% 止损下胜率 11–27%，
均值仍是正的（+0.94%），说明赔率确实被拉到了 6:1 量级、确实越过了盈亏平衡。它不是
错的算术，它是**对的算术用在了错的尺度上**。

**止损宽度必须匹配你优势的时间尺度。** 这本书的优势是 350–700 小时、20–30% 的趋势；
2–4% 的止损是 2–8 小时的尺度。用 2 小时的止损管理一个两周的判断，止损只是在替你做
随机决定。

### 整个设计可以写成一个公式

等权组合把收益留在 sleeve 平均值上（`ann_p ≈ ann_s`），把回撤压到它的
sqrt(ρ)（`dd_p ≈ dd_s · sqrt(ρ)`）。两式相除：

```
组合 Calmar ≈ 单 sleeve Calmar / sqrt(ρ)
```

两组实跑各自验算：

| | 单 sleeve 平均 Calmar | sqrt(ρ) | 公式预测 | 实测 |
| --- | --- | --- | --- | --- |
| 16 个 sleeve | 0.48 | 0.63 | 0.76 | **0.72** |
| 8 个样本外 | 0.26 | 0.64 | 0.41 | **0.42** |

样本外那一组几乎精确命中。这不是巧合，这是等权组合的定义。

**把公式反过来读，就是这个策略的天花板**：

```
组合 Calmar 要 1.0  →  单 sleeve Calmar 要 ≥ sqrt(ρ) = 0.63
现在单 sleeve 是 0.48
```

**差 30%，而且这 30% 不在组合层，在单 sleeve 里。** 也就是说：再换 16 个标的、
再调 12 个制度指标、再把 trail 收一收，都到不了 1.0 —— 因为那三样都只动分母里的
ρ 和分子里的组合效应，不动单 sleeve 本身的 0.48。

单 sleeve 为什么只有 0.48：胜率 33–50%、`timing dd` 普遍比 `beta dd` 大 10–30pp。
**入场在亏钱，离场是对的。** 参数层面已经量完了，所以这 30% 只能来自一个不同的想法，
不是不同的数值。

### 回撤的形状：`--pain`

最深回撤只是一个数。真正决定拿不拿得住的是**它出现过几次、每次多久**：

```bash
python docs/strategies/delphi/portfolio_from_curves.py --pain
```

打印的内容：深度超过 −10% / −20% / −30% / −40% 的**期数**、峰值到回本的**中位数与
最长天数**、多少比例的 K 线在高水位之下、最差 30 / 90 / 180 天窗口。

一个 −29.5% 的回撤，可能是"一次砍到底然后半年回来"，也可能是"三年里挨了七次 −15%"。
这两种书是完全不同的人生，而 Calmar 一个数看不出来。**上线前先看这个，再签字。**

实跑（16 sleeve，2020-09 .. 2026-07）：

| | 值 |
| --- | --- |
| 深度 > −10% 的期数 | 5 次（约每 14 个月一次） |
| 深度 > −20% 的期数 | 1 次 |
| 最深 | −29.47%，2021-11-09 → 2023-10-12 |
| **回本用时** | **777 天（2.13 年）** |
| 最差 30 / 90 / 180 天 | −10.83% / −12.05% / −16.04% |
| 样本结束时 | 仍在水下：2025-08-14 起 −16.90% |

**短期的痛很轻（最差 90 天 −12%），长期的等待很重（2.13 年不创新高）。** 这本书是磨损型
不是暴跌型，所以任何"看到新低就停"的规则都会在第一天就触发 —— 停机必须按回撤深度定。

工具现在直接把这两个数打出来，不再只给一句"相关性低就多加 sleeve"的定性建议
（那句建议在 ρ=0.40 时是错的）：

```
     floor for any number of sleeves: sqrt(rho) = 0.63x   (this book: 0.70x)
     headroom left from adding sleeves: 10%
  -> adding sleeves is finished. The remaining problem is not
     diversification, and no number of tickers will fix it.
```

#### 顺带一个重要的发现：这个策略的风险不是崩盘，是磨

组合的最深回撤见底在 **2023-10-12** —— 那不是 LUNA、不是 FTX、不是 2022 年 11 月，
那是横盘磨人的一年。而且只有 5/16 个 sleeve 在那附近见底。

意思是：**把 16 个 sleeve 打穿的不是一次共同崩盘，是一段谁都没赚到钱的长草期。**
这跟前面所有结论是自洽的（timing dd 主导、离场规则无效、制度翻转是唯一的开关）。
它也说明了为什么"崩盘保险"类的东西不会有用 —— 该防的是磨损，而磨损期正是策略
本来就大部分时间空仓的时候。

### 上线清单：`DEPLOY.md`

决定、配置、资金分配、停机规则、已知缺口都在 [`DEPLOY.md`](DEPLOY.md)。那份文件是
"上线前要签的纸"，不是策略说明。本 README 记的是为什么走到那一步。

### 你要"更高收益"？那是尺寸问题，不是边缘问题：`--scales`

组合只用了 0.185x 的总暴露。把它放大不会改变 Calmar（前面量过，杠杆让收益和回撤
一起走），但会把"要不要"变成一个具体的数字：

```bash
python docs/strategies/delphi/portfolio_from_curves.py --scales 0.5,1,2,3
```

输出是**逐 K 线重算**的：把每根 K 线的收益乘以倍数再复利，而不是把最终权益乘以
倍数（后者会虚构从未发生过的复利）。如果某个倍数在某根 K 线上亏穿，会直接写
"wiped out at <时间>"。

实跑（16 sleeve，2020-09 .. 2026-07）：

| scale | 收益 | 年化 | 最大回撤 | Calmar | 毛暴露 |
| --- | --- | --- | --- | --- | --- |
| 0.5x | +78.59% | +10.57% | −15.71% | 0.67 | 9.3% |
| 1x | +203.33% | +21.20% | −29.47% | 0.72 | 18.5% |
| 2x | +652.17% | +41.85% | **−51.70%** | 0.81 | 37% |
| 3x | +1421.81% | +60.27% | **−67.90%** | 0.89 | 55.5% |

**Calmar 随倍数上升是算术假象，不是边缘。** 回撤上限是 −100%、收益没有上限，而这条
曲线是"涨了很多"的那种路径，所以回撤增长是亚线性的（2x 的回撤只有 1x 的 1.75 倍，
3x 是 2.30 倍）。照这个逻辑，3x 那一行看起来"风险调整后更好"，其实它只是一个更大
的注，而 −67.9% 是你要活过去的数字，不是可以拿来平均的数字。

**没算进去的东西**：资金费（1x 毛暴露 18.5% 约 2–4%/年；3x 毛 55.5% 约 7–11%/年，
会把那 60% 砍到 50% 左右）、保证金、强平（3x 时一根 −33% 的 K 线直接出局，交易所
的维持保证金比这更早）、以及引擎自己的 gross 上限。

**结论：`--scales` 这张表不是"哪个倍数最好"的排行榜，是你要签的那条线。**

### 样本外：`core_slow_ema=30` 三条判据全过，但幅度是噪声

| | LTC | LINK | DOT | ATOM | TRX | BCH | ETC | UNI |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 默认 Calmar | −0.02 | 0.13 | 0.38 | 0.37 | 0.98 | 0.09 | 0.18 | 0.17 |
| `slow=30` | 0.06 | 0.18 | 0.27 | 0.23 | **1.20** | 0.11 | 0.19 | 0.20 |
| 持有 | −0.01 | 0.17 | −0.22 | −0.17 | 0.78 | 0.01 | −0.02 | −0.12 |

平均 Calmar **0.305 对 0.285**、赢持有 **8/8**（默认是 6/8）、mean timing dd
**−27.1% 对 −28.4%** —— 三条判据全部通过。

**但配对 t = 0.51，8 个标的里 6 个改善、2 个变差，均值差 +0.02。** 这是噪声量级，
而第 2 步的稳定性判据又已经失败。按事先写好的规则（三步全过才换默认），**默认保持
`ema20_50`**。

8/8 这个数字仍然值得记下来：**这是目前为止唯一一个在 8 个未见标的上全部赢过持有的
配置。** 它作为一条观察留档，不作为一次切换。

### 2023-2026 重跑：冠军掉到第 5，我的预判也错了

| config | 2019-2022 名次 | 2023-2026 名次 | 窗口 2 的 mean Calmar | t vs 默认 |
| --- | --- | --- | --- | --- |
| `ema20_30`（窗口 1 冠军） | **1** | **5** | 0.70 | +0.2 |
| `ema30_60`（窗口 2 冠军） | 7 | 1 | 0.76 | +0.7 |
| `ema20_50`（默认） | 4 | 7 | 0.67 | — |
| `ema50_200` | 11 | 12 | 0.40 | −1.0 |
| `ema10_30` | 8 | 9 | 0.59 | — |

**预注册的稳定性判据没过**：窗口 1 的冠军在第 2 个窗口排第 5，不在 top 3。窗口 2
的新冠军对默认的配对 t 仍然是 **+0.7** —— 换了个窗口，冠军换了人，显著性没变过。

顺带承认：我在上一轮预判"牛市窗口里长周期会往上走"，**反了** —— `ema50_100` 从第 6
掉到第 10，`ema50_200` 还是最后一名。慢线在单边里不是少被打脸，是入场太晚。

### 离场规则也不是杠杆

样本外 8 标的，长仓，只改 trail 宽度：

| | mean Calmar | 说明 |
| --- | --- | --- |
| `trail 6`（默认） | 0.285 | |
| `trail 50`（等于关掉） | 0.286 | DOT/ATOM/UNI 的回撤与默认**完全相同** |
| `trail 3` | 0.221 | 回撤略降、收益大降，TRX 从 757% 掉到 481% |

**trail 6 和 trail 50 的差别在小数点后第三位**，说明这条 trail 基本没在起作用：
回撤完全由制度翻转产生，trail 几乎不参与。收紧到 3 ATR 反而更差。这一轮**推翻了我
上一轮"timing dd 由离场规则决定"的猜测** —— 它由制度翻转的时刻决定，而砍掉那个时刻
就等于砍掉策略本身。

### 制度指标是可换的：扫参协议

EMA50 从来不是一个有依据的数，它只是第一个看起来合理的数。现在制度是参数化的：

| 参数 | 默认 | 含义 |
| --- | --- | --- |
| `core_regime` | `ema` | `ema` 用均线堆叠；`macd` 用 MACD 水上/水下；`ema_macd` 两者同时成立 |
| `core_fast_ema` / `core_slow_ema` | 20 / 50 | 日线快慢均线周期（alpha 一律 2/(n+1)） |
| `core_slope_lookback_d` | 4 | 慢线斜率的天数窗口 |
| `core_macd_fast` / `core_macd_slow` / `core_macd_signal` | 12 / 26 / 9 | 日线 MACD |

`--sweep` 跑一组预注册的 12 个配置（全部长仓），按 **mean Calmar** 排名，同时列出
最差标的、跑赢持有的标的数、episode 数：

```bash
python docs/strategies/delphi/run_core_backtest.py --sweep \
  --symbols BTC,ETH,SOL,BNB,XRP,ADA,DOGE,AVAX \
  --start 2019-01-01 --end 2022-12-31
```

**但排名表本身不是结论。** 12 组配置 × 8 个高度相关的标的，第一名必然存在，哪怕全
是噪声 —— 那是排序，不是信息。所以判据写在跑之前：

1. **选择**：2019-01→2022-12、8 个设计标的，按 mean Calmar 排名。
2. **验证 A（时间）**：2023-01→2026-07、同一批标的再跑一次。冠军必须仍在 top 3，
   且 mean Calmar 高于默认 `ema20_50`。
3. **验证 B（标的）**：把冠军参数用 `--params` 套到 8 个样本外标的上：

   ```bash
   python docs/strategies/delphi/run_core_backtest.py \
     --symbols LTC,LINK,DOT,ATOM,TRX,BCH,ETC,UNI --variants core_long_only --fetch \
     --params '{"core_regime":"macd"}'
   ```

   要求 Calmar 高于持有 ≥ 6/8。

**三步全过**，参数才算可信，才允许写进默认值；**任何一步不过**，退回 `ema20_50`
并记录"扫参未通过" —— 那不是失败，那是把一次本会发生的自欺挡住了。

**第四步（新增，因为现在有了基准）**：任何候选参数都必须**打赢上表那 8 个样本外
数字** —— 平均 Calmar 高于 0.285、赢持有 ≥ 6/8、且 timing dd 更小。默认配置已经
把这条线画在了那里；新参数不是跟"没有策略"比，是跟它比。

一个额外的读法：如果 MACD 打败 EMA 系，先别高兴。MACD 的线就是两条 EMA 之差，
和均线堆叠是同一信息的另一种估计 —— 两者在多标的上同向，说明信号是真的；如果它
们在样本外套上互相翻转，说明赢的那个只是在拟合噪声的形状。

### 判据没过，以及它为什么没过

上一轮预先写下的判据是「8 个标里至少 6 个 Calmar 高于持有」。实测 **5/8**：

| | BTC | ETH | SOL | BNB | XRP | ADA | DOGE | AVAX |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `core_long_only` Calmar | 0.99 | 0.56 | 0.85 | 0.70 | 0.17 | 0.91 | 0.59 | 1.06 |
| 持有 Calmar | 0.38 | 0.53 | 0.73 | 0.86 | 0.34 | 0.17 | 0.69 | 0.09 |
| 差 | **+0.61** | +0.03 | +0.12 | **−0.16** | **−0.17** | **+0.74** | **−0.10** | **+0.97** |

**判据不成立。** 八标的平均 Calmar 0.73 对 0.47，期望上是赢的，但"至少 6 个"这个
门槛没过，所以不能对外说"它比拿着强"。

输的三个（BNB、XRP、DOGE）有一个共同点：它们的行情是**垂直的**——几周内走完，
日线 EMA50 追上之前就走了大半。赢的三个（BTC、ADA、AVAX）是缓慢的、能反复回踩
的牛市。**这套制度赚的是"长趋势"，不是"暴涨"。** 这句话是事后观察，不是事前假
设，所以它需要一次独立的检验才能算结论，见下。

`core_long_2x` 的 Calmar 与 `core_long_only` 基本持平（0.49–1.39 对 0.17–1.06），
这正是应该发生的事：把风险预算翻倍，分子分母一起放大，Calmar 大致不变。它验证
的是**回测框架本身的缩放是对的**，同时说明"加杠杆"不是提高风险调整收益的办法，
只是选择承受多少回撤。

### 下一轮：样本外标的

为了检验"长趋势 vs 垂直行情"这个说法，用**没参与过任何设计决策**的标的跑同一
个策略，不调任何参数：`LTC, LINK, DOT, ATOM, TRX, BCH, ETC, UNI`。

```bash
python docs/strategies/delphi/run_core_backtest.py \
  --start 2019-01-01 --end 2026-07-01 \
  --symbols LTC,LINK,DOT,ATOM,TRX,BCH,ETC,UNI \
  --variants core_long_only --fetch
```

判据（同样先写死）：**Calmar 高于持有的标的数 ≥ 6/8**，且平均优势为正。过了，
"制度过滤在多头资产上优于持有"就成立，可以谈上线；不过，就到此为止，把结论
写成"这套设计在 2019–2026 的八个主流币上不优于持有"，也是有用的结论。

### 先写下判据，再看结果

新架构上来先看四件事，顺序不能换：

1. **在场时间**：应该在 40%–70%。还是 3% → 说明制度条件太紧，没换成功。
2. **回撤**：应显著小于持有的 −77%。若接近，trail 和制度都没在干活。
3. **Calmar（年化 / 最大回撤）对持有**：这是"更好"的定义。逐标的比，不看总和。
4. **`core_long_only` 对 `core`**：空头如果吃掉了收益，答案就是只做多——
   加密永续的 funding 在本引擎里没建模，空头在真实账户上还要再扣一层。

**不要在这个窗口上调 `core_target_vol` / `core_trail_atr_d`。** 它们的作用是
定义风险预算，不是待拟合的参数；用同一段数据挑出来的值，下一次一定不成立。

---

## 十二、Delphi VIII：三周期级联（合约用，长多短空）

> **规格以 `STRATEGY_MTF_SPEC.md` 为准**（十几节，含决策流、参数表、完整算例、判据）。
> 本节是摘要；代码在规格被确认之前只是草稿实现，不是承诺。
> 缺口分析（"你的思路缺了什么"）留档在 `DESIGN_MTF.md`。

上面整本书是**日线单周期、平均持仓数周**的形状——那是现货的形状。合约要的是
**近的结构性止损 + 可控的每笔风险**，所以这一版换了入场尺度，不换目标。

### 12.1 设计（逐字按需求实现）

| 日线 | 4H | 1H | 动作 |
|---|---|---|---|
| 多 | 多 | 回踩企稳 | 做多 |
| 多 | 空 | 回踩企稳 | **短空或不做** |
| 空 | 多 | 回踩企稳 | **短多或不做** |
| 空 | 空 | 回踩企稳 | 做空 |

"或不做"不是含糊，它是这张表里唯一没被数据回答过的格子，所以**两种读法都实现**：

- `mtf_counter 0`（`mtf_align`）：日线说了算，方向不一致的格子**不做**。这是文字版。
- `mtf_counter 1`（`mtf_4h`）：4H 说了算，日线不否决。逆势格子照做。

两边都跑，让回测挑，而不是我替他挑。

**"回踩企稳"的可执行定义**（`mtf_pullback_atr 0.5`）：

- 多头：价格在 1H EMA20 之上，且当前这根的高点距离**上一个摆动低点**已回撤 ≥ 0.5 ATR
  → 视为回踩过；当根收在 EMA20 上方 → 企稳 → 下一根开盘买入。
- 空头镜像。

**止损**：回踩区间的极值再外扩 `mtf_stop_buffer_atr 0.3` 个 ATR，即"最低点再往下面一点"。
止损距离被夹在 `[0.3, 3.0] ATR`：太近会被噪声打掉（成本占比失控），太远就退化成现货
（这正是上一版被否掉的原因）。### 12.1b 离场：四条，顺序固定

| 顺序 | 规则 | 为什么 |
|---|---|---|
| 1 | 收盘穿越止损 → 全平（`mtf_stop`） | 这是入场位置的唯一理由 |
| 2 | 日线或 4H 不再同向 → 全平（`mtf_bias`） | 前提没了但止损没碰，这才是最常见的死法 |
| 3 | 到 **+1R** → 平 `mtf_partial_frac`（一半），余下止损移到成本价（`mtf_partial`） | 把"赢的那一半"变成现实：先落袋，再让它跑 |
| 4 | 之后跟踪最近一个**已确认**的 4H 摆动（低点 −0.3 ATR），只收紧不放松 | 用结构离场，不用百分比 |

+1R **之前**止损不动。这是刻意的：上一版把移动止损压紧过（`core_trail_atr_d 0.4`），
八个标的全部变差，不要重跑。

为什么必须有第 3、4 条：1R 的结构止损 + 没有离场规则 = 用 1R 的风险去博不到 1R 的收益。
40% 胜率下，扣掉 0.14% 往返成本，这个形状**必然亏**。右尾不是优化项，是这个设计成立的条件。

**仓位**由止损距离反推，不是固定手数：

```
notional = equity × mtf_risk_frac / stop_distance_pct
```

`mtf_risk_frac 0.005` 就是"1000U 本金、每笔最多亏 5U"。止损 1% → 名义 50% 权益；
止损 2% → 25%；止损 4% → 12.5%。再乘总敞口上限 `mtf_max_gross 1.0`（超了记 `gross_capped`）。
这就是 §6b 那个不等式 `d < 1/L` 在代码里的样子：**杠杆不设，止损距离设。**

### 12.2 跑法

```bash
cd ~/quantdinger-src && source .venv-backtest/bin/activate
export SAFE_EXEC_ALLOW_NO_LANDLOCK=1

# 主读法 + 两个对照（mtf_align 是策略，其余两个是诊断）
python docs/strategies/delphi/run_mtf_backtest.py \
  --symbols BTC,ETH,SOL,BNB,XRP,LTC,LINK,DOT \
  --variants mtf_align,mtf_align_long,mtf_4h \
  --start 2020-01-01 --end 2026-07-01 --no-curves

python docs/strategies/delphi/run_mtf_backtest.py --list-variants   # 看三种读法
```

单跑一个标的、看每一笔的进出场理由：

```bash
python docs/strategies/delphi/run_mtf_backtest.py --symbols BTC \
  --variants mtf_align --diagnose --params '{"mtf_risk_frac":0.01}'
```

### 12.3 判据（先写死，再看结果）

1. **`t episode` ≥ 2.0**（pooled，八个标的合起来）。这是唯一躲不掉的判据：
   每笔的收益必须大到不像噪声，否则 40 个 episode 的漂亮曲线一文不值。
2. **平均 episode > 0 且 ≥ 6/8 标的为正。**
3. **`mtf_align` 对 `mtf_4h`**：如果去掉日线否决之后变好，说明日线是装饰；
   如果变差，说明日线是边缘。**这一条不改策略**（逆势格子已经决定不做），
   它只决定我们怎么描述这个策略，以及下一轮还算不算得上"过滤器"。
4. **分批有没有用**：看 `exits` 列里 `mtf_partial` 的占比，以及平均 episode 相对
   不分批的变化。如果分批之后平均 episode 反而变小，说明 1R 就减仓砍掉了右尾。
5. **对 Delphi VII 同标的的 Calmar**：不用赢，但要知道是哪一个家族更强。

**我现在的预判（写在这里以便被打脸）：** 8 个里 4–6 个为正，pooled `t` 在 1 附近——
也就是又一个"看着像、但不够确定"的结果。理由：`mtf_stop` 占离场的 ~70%，
说明这套设计的胜负几乎全部由"止损放得对不对"决定，而止损位置是结构定的、不是拟合的，
这既是它的优点（不会过拟合）也是它的弱点（赚不赚钱取决于市场给不给连续性）。

**不要在这个窗口上调 `mtf_pullback_atr` / `mtf_stop_buffer_atr` / `mtf_risk_frac`。**
前两个定义"什么算回踩"，第三个定义风险预算——都是设定，不是待拟合参数。
跑完只看上面四条。
