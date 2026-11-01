# 同花顺 iFinD 金融数据查询技能 (ifind-finance-data v1.5.0)

## 何时使用
用户需求涉及以下任一类金融/商业数据时, 启用本技能(优先于联网搜索, 因为数据源为持牌行情库):
- A股/港美股行情、财务、股东、风险、ESG、重大事件; 智能选股
- 公募基金资料/持仓/持有人结构; 智能选基
- 债券(基本资料/行情/财务; 债券行情仅交易所, 不含银行间)
- 指数与行业板块行情/成分股
- 期货期权合约资料/行情/持仓
- 宏观经济与行业经济指标(GDP/CPI/PPI/大宗商品等)
- 财经新闻、上市公司公告检索
- 工商企业信息(股东/对外投资/司法风险/知识产权/批量筛企业)
- 法律信息(司法案例、裁判文书、法律法规与法条检索)

## 技能目录(固定)
`D:\Private agent\backend\skills\ifind-finance-data`
内含: `call-node.js`(Node, 零依赖, 首选) / `call.py`(Python 备选) / `mcp_config.json`(密钥) / `references/`(11 份子服务文档)

## 调用方式(唯一通道: code_execution, 必须 network=True)
1. 先按用户问题判断 `server_type`, 再读对应参考文档确认 `tool_name` 与参数:
   | 需求 | 参考文档 | server_type |
   |---|---|---|
   | 实时/高频行情(A股基金债券指数) | references/quotes.md | stock/fund/bond/index |
   | A股数据、智能选股 | references/cn_stock.md | stock |
   | 基金数据、智能选基 | references/fund.md | fund |
   | 债券 | references/bond.md | bond |
   | 港美股 | references/global_stock.md | global_stock |
   | 指数板块 | references/index.md | index |
   | 宏观/行业指标 | references/edb.md | edb |
   | 新闻公告 | references/news_notices.md | news |
   | 期货期权 | references/future.md | future |
   | 工商企业 | references/enterprise.md | enterprise |
   | 法律信息 | references/law.md | law |
2. 在沙箱写一个临时 JS 脚本并执行(推荐):

```python
# code_execution(network=True)
import subprocess, json
js = r'''
const { call } = require("D:/Private agent/backend/skills/ifind-finance-data/call-node.js");
(async () => {
  const r = await call("stock", "股票工具名", { "查询参数": "值" });
  console.log(JSON.stringify(r).slice(0, 8000));
})();
'''
open("ifind_tmp.js", "w", encoding="utf-8").write(js)
p = subprocess.run(["node", "ifind_tmp.js"], capture_output=True, encoding="utf-8", errors="replace", timeout=120)
print(p.stdout[-8000:], p.stderr[-2000:])
```

Python 方案(备选): `from call import call` (sys.path 指向技能目录), 本机已装 requests。
3. 解析返回 JSON 后用自己的话回答; 数据量大时先聚合再展示, 不要整段粘贴原始 JSON。
4. 用完删除临时脚本(按 SKILL.md 要求)。

## 使用纪律
- **先搜再查**: 宏观/行业指标不确定时先用 `search_edb` 搜索指标, 再用 `get_edb_data` 取数。
- **查询合并**: 股票/基金查询支持多主体多指标, 单次主体数与指标数均 ≤5, 超长易被截断。
- **单指标补足**: 多指标问句缺字段时, 拆成单指标问句补取。
- **list_tools 备用**: 仅当报"工具不存在/名称变更/疑似无权益"时, 调 `listTools(server_type)` 查真实工具清单(该请求不消耗权益)。
- **工商企业两步**: 先 `kuaicha_tool_discover`(中文能力描述)拿 tool_id 与参数结构, 再 `kuaicha_tool_call`。
- **并发限制**: 免费版 2 req/s、个人版 5、企业版 10; 不确定按免费版处理, 串行调用。

## 密钥与错误处理
- 密钥在 `mcp_config.json` 的 `auth_token`。
- `401`/auth: 提示用户到 https://mcp.51ifind.com/#/profile 获取 MCP 密钥并提供给助手写入; **禁止用占位符发请求**。
- `403`/权限不足: 安装正常, 说明当前账号权益不含该工具, 换工具或告知用户。
- `Cannot find module` / 路径错: 检查 require 路径斜杠方向。
- 网络错误/超时: 确认 `api-mcp.51ifind.com:8643` 可达, 并确保 code_execution 以 network=True 执行。
- 回答投资类问题时, 数据须标注来源与时间; 不臆造未返回的数据。
