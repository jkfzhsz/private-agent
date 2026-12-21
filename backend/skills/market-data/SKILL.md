# market-data — A/H 日频行情库与可续跑取数作业

> 建立：2026-12-21 ｜ 本地库：`D:\PA\data\market\ah\` ｜ 脚本：本技能 `scripts/` ｜ 作业目录：`D:\PA\data\market\jobs\`
> 适用：AH 溢价 / 港股通（南向）持股 / A+H 日行情 / 港股通事件研究等日频面板取数

## 一、什么时候用本技能（先用它，再考虑 iFinD / 搜索）

- 需要 **A/H 日行情、港股通持股占比、AH 溢价率、港币汇率** 的日频/月频序列 → **先读本地库**（0 网络请求，见 `query.py`）。
- 需要 **增量补数 / 更新到最新** → 用 `job.py` 作业（切片、限速、断点续跑、进度可查）。
- 只有 iFinD 独有指标（财务、公告、其他指标）或本地库没有的股票/区间 → 再用 `ifind-finance-data` 技能，并遵守其「取数预算规则」（≤3 股 × ≤1 自然月，≤100 行/次）。

## 二、本地库（`D:\PA\data\market\ah\`）

| 文件 | 内容 |
|---|---|
| `ah_daily_master.csv` | **主表** 股票-日（43 列）：`sbs_pct` 港股通持股占比（H 股口径，iFinD）、`ah_premium_pct` AH 溢价率（iFinD，仅双边交易日有值）、`a_*`/`h_*` 不复权 OHLCV、`a_close_qfq`/`h_close_qfq` 前复权收盘、`ret_a_pct`/`ret_h_pct`、`hkd_cny`（央行中间价/100）、`sbs_jump_flag`（持股分母跳变日）、`both_traded`、`prem_valid`、`d_sbs_pp`/`d_prem_pp` |
| `ah_monthly_monthend.csv` | **月末对齐面板** 股票-月：`sbs_date`/`sbs_pct_me`、`prem_date`/`ah_premium_pct`、`d_sbs_pp`/`d_prem_pp`、`sbs_jump_flag`（用于月频回归，替代随机日期抽样面板） |
| `ah_quotes_daily.csv` / `sbs_daily.csv` / `ah_premium_daily.csv` | 分项视图 |
| `AH日序列.xlsx` | 主表 + 覆盖统计（report 用） |
| `meta/validation_summary.json` | 每次 rebuild 的校验：行数/覆盖/溢价复算误差/成交量单位自检/东财 vs iFinD 差异/跳变日 |
| `meta/jump_flags.csv` | 分母跳变日清单（顺丰 2025-07-04、2026-06-09） |
| `raw/` | 原始缓存：`ifind/`（切片 json）、`tencent/`、`tencent_qfq/`、`southbound_em_*.csv`、`fx_currency_boc_safe.csv` |

### 字段口径速查（防错）
- `sbs_pct` = 港股通持有 H 股数 ÷ **H 股股本** ×100（**不是总股本**）。东财 `sbs_em` 分母不统一（中芯差 12.94pp、移动 0.65、海天 0.83、顺丰 0.57），只用于核查，**不得与 `sbs_pct` 混用**。
- `ah_premium_pct` = `A收盘 ÷ (H收盘 × hkd_cny) − 1`，仅 `both_traded=True` 时为有效值；A 股休市日 iFinD 原值会前值填充，存在 `ahp_ifind_raw` 里，**不要用**。
- `a_volume` 已统一为「股」（腾讯主板/创业板原始为手 ×100，科创板 688 原始即股数）；`h_volume` 为股。
- 做溢价率用不复权 `a_close`/`h_close`；做收益率用 `a_close_qfq`/`h_close_qfq`（`ret_*_pct` 已算好）。
- 持股占比骤变先查 `sbs_jump_flag`：顺丰两次腰斩是 H 股股本扩张（+41%、+94%），不是南向卖出。

## 三、读库：`query.py`（只读，0 请求）

```bash
PY="C:/Users/zongxin/AppData/Local/Programs/Python/Python310/python.exe"   # 沙箱内直接 python 亦可
cd "D:/Private agent/backend/skills/market-data/scripts"
python query.py describe
python query.py panel --monthly --stocks 招商银行,中芯国际 --start 2025-01 --end 2026-12
python query.py panel --stocks 顺丰控股 --start 2026-06-01 --end 2026-06-15 --fields date,name,sbs_pct,ah_premium_pct,a_close,h_close --out out.csv
python query.py panel --jump            # 仅分母跳变日
```

## 四、更新/补数：`job.py` 可续跑作业

**为什么不直接跑长抓取**：iFinD MCP 单次 ≤100 行（超了静默截断）；PA 沙箱是 Windows Job Object（`KILL_ON_JOB_CLOSE`），沙箱里起的后台子进程会被杀；单次 code_execution 默认超时 300s。  
**协议**：`submit` 建作业（立即返回 `job_id`）→ `run --budget-sec 240` 按预算推进（每切片原子落盘）→ 若 `status=paused` 再 `run`（可跨工具调用/跨轮）→ `succeeded` 后读本地库/重跑回归。**每步都有进度输出，严禁无进度地等**。

```bash
cd "D:/Private agent/backend/skills/market-data/scripts"
python job.py submit ifind_sbs --months 202701-202712   # iFinD 切片补持股占比（只补缺失切片；末尾自动 rebuild）
python job.py submit ifind_ahp --months 202701-202712   # iFinD 切片补 AH 溢价率
python job.py submit refresh_em                         # 东财南向持股（11 只，2 年滚动窗；末尾 rebuild）
python job.py submit refresh_quotes                     # 腾讯 A/H 当年增量（22 腿 × 不复权+前复权；末尾 rebuild）
python job.py submit refresh_fx                         # 央行港元中间价
python job.py submit update [--months 202701-202712]    # fx + em + quotes + rebuild [+ 指定月份 iFinD]
python job.py submit rebuild                            # 只重算合并（改了口径/解析后）
python job.py run <job_id> --budget-sec 240             # 推进；paused 就再跑一次
python job.py status <job_id>                           # 进度/失败切片/最近结果
python job.py list ; python job.py cancel <job_id>
```

规则：
- **submit 不联网**；只有 `run` 会发请求并消耗可能的时间/配额。
- 一个切片失败不会中断整个作业：`failed` 计数 + `failures` 列表（`status` 可看）；修复后可 `submit` 同任务（已缓存/已完成的切片自动跳过）。
- `refresh_quotes` **只在收盘后跑**（≥16:30 北京时间）：腾讯当日 K 线盘中可能返回未完成 bar。
- 预计耗时（实测基准）：iFinD 切片约 3–5 s/切片 → 1 年 4 组 ≈ 16 切片 ≈ 1 分钟；EM 11 只 ≈ 25 s；fx ≈ 15 s；rebuild ≈ 20 s。

## 五、数据源与分工（为什么这么取）

| 数据 | 源 | 说明 |
|---|---|---|
| 港股通持股占比 | iFinD `global_stock_quotes`，按月×≤3 股切片 | H 股口径、官方；2024-01 起全量日频（2024-12-23 前无免费替代） |
| 港股通持股数 | 东财 `RPT_MUTUAL_STOCK_HOLDRANKS` | 滚动 2 年窗；用于分母跳变检测；比例分母不统一 |
| AH 溢价率 | iFinD `get_stock_performance`（A 股口径），同样切片 | 复核：`A/(H×央行中间价)−1`（最大误差 0.00005pp） |
| A/H 日行情 | 腾讯 `web.ifzq.gtimg.cn`（不复权 + 前复权） | 免鉴权、无配额；东财 push2his 不稳定，已弃用 |
| 港元汇率 | 央行中间价（akshare `currency_boc_safe`） | 全量历史，日频 |

## 六、iFinD 调用硬规则（本技能内也要守，详细版见 `ifind-finance-data/SKILL.md`）

1. 单请求 **≤100 行**；切片 ≤3 只 × ≤1 自然月；出现「找到 N 条」（N>100）或「以下为部分数据」= 已截断，**丢弃并拆小重试**。
2. 主体写「**名称(代码.交易所)**」：`中国石油股份(00857.HK)`（写「中国石油」会命中 ADR `PTRCY.PQ` 导致行数翻倍/截断）；`招商银行(03968.HK)`、`中芯国际(00981.HK)`；A 股用 6 位代码。
3. 串行单飞，间隔 ≥1s（建议 1.2s）；429/超时指数退避；>20 次请求必须走 `job.py`，不在 `code_execution` 里同步跑完。
4. 按列头单位换算（成交量/成交额单位随指标数在「亿/万」间变化）。

## 七、标准输出契约（向用户交付取数结果时）

1. 数据文件（CSV/XLSX，落 `outputs/` 或指定路径）+ 字段说明；
2. 覆盖表（起止、行数、非空计数）；
3. 校验结论（`meta/validation_summary.json` 的 `rows/premium_check/ifind_vs_em/jump_flags`）+ 已知陷阱提示（休市前值、分母跳变、口径）；
4. 不得把 `sbs_em` 或 `ahp_ifind_raw` 当正式变量。

## 八、扩展（换股票池/换区间）

- 股票池在 `scripts/config.py` 的 `STOCKS`（name → A 代码, H 代码, 分组）；H 代码为 5 位含前导零（如 `00981`）。
- 起始年 `fetch_quotes.START_YEAR=2024`；build_master `START="2024-01-02"`。
- 测试用环境变量：`PA_MARKET_DATA=D:/tmp/xxx` 指向临时库（jobs 自动在 `<lib>/../jobs`，或用 `PA_MARKET_JOBS`）。
