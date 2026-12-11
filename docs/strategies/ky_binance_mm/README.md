# KY88 Binance Spot Market-Making Strategy (Research)

基于两篇文章实现的做市策略原型：
- https://x.com/ky88nasdaq/status/2130204438568873998
- https://x.com/ky88nasdaq/status/2130899095447572508

## 模型
- 盘口不平衡：`I=(B-A)/(B+A)`
- 短时预测：`alpha = clip(beta0 + beta1*I, -alpha_max, alpha_max)` (bp)
- 库存偏移：`x=(q-q*)/Q_cap`
- 半价差：`h = 1/k + fee_bp + adverse_bp + kappa*z/2`
- 报价中心：`r = m*(1 + (alpha-kappa*x)/10000)`
- 报价：`bid=r-m*h/10000`, `ask=r+m*h/10000`
- 门控：`g_bid/g_ask >= epsilon`、库存上限、最大回撤停机。

## 代码
- `src/ky_mm_strategy.py`：核心策略与模拟器
- `src/data.py`：Binance K线拉取
- `src/backtest_fast.py`：随机搜索+walk-forward风格分割优化
- `src/run_loop.py`：回测-验证-优化循环入口
- `src/stress_test.py`：费用/逆向选择/流动性压力测试
- `src/ky_mm_quantdinger_strategy.py`：QuantDinger 策略脚本模板（v2 initialize/handle_data）

## 运行
```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python -m src.run_loop --symbol BTCUSDT --interval 1m --bars 3000 --rounds 3 --fee-bp 1
python -m src.stress_test
```

## 重要说明（实盘前必读）
- 当前回测是 **OHLCV 代理回测**，没有真实 L2 盘口、队列位置、逐笔成交回报、延迟/撤单失败。
- “触碰 high/low 即成交”对做市策略会显著高估收益；结果只能用于研究筛选，不能当作实盘收益承诺。
- 实盘必须接 Binance 深度/逐笔/订单回报，做 shadow/paper trading，校准 `k/L/fill`，并加入限频、熔断、对账。
