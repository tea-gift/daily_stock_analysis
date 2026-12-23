# MCP 服务（内嵌）

daily_stock_analysis 内嵌了一个 MCP（Model Context Protocol）服务，外部
MCP 客户端（Muse、Claude Code、Cursor 等）可以直接调用本系统的只读
数据/分析工具，无需再部署独立 sidecar。

## 启用

在 `.env`（或部署环境变量）里设置一个足够长的随机 token：

```bash
MCP_BEARER_TOKEN=<随机长字符串>
```

未设置时 `/mcp` 返回 503（默认关闭）。设置后所有请求必须携带
`Authorization: Bearer <token>`；Web UI 的管理员 Cookie 不适用于 MCP。

## 连接

- 地址：`https://<你的域名>/mcp`（本地为 `http://127.0.0.1:8000/mcp`）
- 传输：Streamable HTTP，无状态 JSON-RPC 2.0（服务端不推送 SSE 流，
  `GET /mcp` 返回 405）

以支持远程 MCP 的客户端为例，配置形如：

```json
{
  "mcpServers": {
    "daily-stock-analysis": {
      "url": "https://stock.example.com/mcp",
      "headers": { "Authorization": "Bearer <token>" }
    }
  }
}
```

## 暴露范围（第一期：只读白名单）

只暴露策略声明为只读的 Agent 工具，例如实时行情、日线历史、个股信息、
趋势/均线/量能/形态分析、大盘指数、板块排名、资金流、筹码分布、
新闻搜索、回测摘要等（以 `tools/list` 实际返回为准）。

以下能力**不**经 MCP 暴露：

- 持仓快照（`get_portfolio_snapshot`，私有数据）
- 触发 AI 分析（会消耗 LLM 额度）
- 系统配置、组合管理等一切写操作

工具执行复用内部 Tool Surface 的参数校验、股票范围守卫、结果脱敏与审计。
