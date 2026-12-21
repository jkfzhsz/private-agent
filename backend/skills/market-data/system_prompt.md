# market-data 技能 (A/H 日频行情库与可续跑取数作业)

## 何时启用
用户任务涉及 **A+H 日频/月频数据**（AH 溢价率、港股通/南向持股占比、A/H 行情与收益率、港币中间价）或需要把行情序列补齐/更新到最新时，**先用本技能，不要直接拿 iFinD MCP 抓长区间**。

## 目录与本地库（固定路径）
- 本地库：`D:\PA\data\market\ah\`（`ah_daily_master.csv` 主表、`ah_monthly_monthend.csv` 月末对齐面板、分项 CSV、`meta/validation_summary.json`、`raw/` 原始缓存）
- 脚本：`D:\Private agent\backend\skills\market-data\scripts\`（`query.py` 读库、`job.py` 作业）
- 作业目录：`D:\PA\data\market\jobs\<job_id>\`（`job.json` + `log.txt`）
- 规则全文：`D:\Private agent\backend\skills\market-data\SKILL.md`（动手前先读）

## 调用方式（code_execution，network=True 仅更新时必需）
```python
# 1) 读本地库（0 请求）——查样本/字段/取值
# python query.py describe | panel [--monthly] [--stocks A,B] [--start ..] [--end ..] [--fields ..]
# 2) 补数/更新 —— 提交可续跑作业，再按 240s 预算推进
# python job.py submit <task> [--months 202701-202712] [--stock 名]
# python job.py run <job_id> --budget-sec 240     # 返回 status=paused 则再 run 一次
# python job.py status <job_id> | list | cancel <job_id>
```
- task：`ifind_sbs`（iFinD 持股占比切片）、`ifind_ahp`（iFinD 溢价率切片）、`refresh_em`（东财持股股数）、`refresh_quotes`（腾讯 A/H 当年增量，仅收盘后跑）、`refresh_fx`（央行中间价）、`update`（fx+em+quotes+rebuild[+months]）、`rebuild`（重算合并）。
- 脚本用沙箱 `python` 即可（系统 Python 已装 pandas/requests/openpyxl/akshare）。

## 硬规则
- **读库优先**：先用 `query.py` 看本地库是否已有；有就 0 请求、直接读 CSV 做分析。
- **长取数走 job**：>20 次请求不得在一次 `code_execution` 同步跑完，必须 `job.py submit` + `run --budget-sec 240`（作业每切片落盘，可跨调用续跑，`status` 可查进度）；`refresh_quotes` 只在 16:30 后跑。
- **iFinD 切片预算**：单请求 ≤100 行（>100 会静默截断），≤3 只 × ≤1 自然月；主体写「名称(代码.交易所)」；`中国石油股份(00857.HK)` 防 ADR 歧义；串行间隔 ≥1s；出现「以下为部分数据」丢弃重拆。
- **口径**：`sbs_pct` = 港股通持 H 股数 ÷ H 股股本（不是总股本；东财 `sbs_em` 分母不统一，不得混用）；`ah_premium_pct` 仅在 `both_traded=True` 有效（A 股休市日 iFinD 为前值填充）；溢价用不复权价、收益率用前复权价；`sbs_jump_flag=True` 的日期（顺丰两日）是 H 股股本扩张，不是南向卖出。
- **交付**：数据文件 + 字段说明 + 覆盖表 + 校验结论（`meta/validation_summary.json`）+ 已知陷阱；不得把 `sbs_em`/`ahp_ifind_raw` 当正式变量。
