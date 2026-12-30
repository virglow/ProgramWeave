# ProgramWeave · 票务多 Agent 客服后端

**v0.1.0 · Python 后端源码选集 · 287 项离线测试**

“上海站场馆地址，查我的退款进度。” 同一句话里，场馆地址来自公开目录，退款进度需要核实订单归属。ProgramWeave 按目标分配读取范围，分别处理各分支的结果，再统一提交本轮回复。某个分支缺少证据时，仍可返回其他已核实的结果。

[版本与边界](RELEASE.md) · [验证结果](VISIBLE.md) · [来源与使用范围](NOTICE.md)

## 运行选集示例

示例演示两个方案的票档、数量和共同预算如何绑定。使用 Windows PowerShell、Python 3.12，在仓库根目录的新终端中执行。安装需要 Python 包源或对应离线包。示例与测试无需 API Key、Redis、前端或模型。

```powershell
py -3.12 -m venv .venv
$python = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $python -m pip install -r requirements-demo.txt
& $python -m pip check
$env:PW_SEED_DIR = (Resolve-Path .\examples\lexicon).Path
$env:PYTHON_DOTENV_DISABLED = "1"
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = "1"
Push-Location backend
try {
    & $python -BX utf8 -c "from core.compare_input import pair; print([(c.city, c.price_fen, c.quantity, c.budget_fen) for c in pair('对比上海站320元档两张和北京站460元档一张，预算800元')])"
    & $python -BX utf8 -c "from core.private_intents import identify; print(tuple(item.value for item in identify('上海站场馆地址，查我的退款进度', formal=True).goals))"
    & $python -BX utf8 -m pytest -q -p no:cacheprovider tests
} finally {
    Pop-Location
}
```

预期得到以下两行结果，随后显示 `287 passed`。

```text
[('上海', 32000, 2, 80000), ('北京', 46000, 1, 80000)]
('venue_info', 'refund_status')
```

第一行依次为城市、票档单价（分）、张数和预算（分）。两个方案分别与同一个 800 元预算比较。这里解析用户条件，不查询真实票价、库存和订单。最小词表仅供识别用，无法初始化业务库。

## 沿着一次请求读源码

| 入口 | 可核对的行为 |
|---|---|
| [正式入口](backend/api/v010.py) · [版本配置](backend/core/ticket_profile.py) | 服务端选择票务协议、会话与存储范围 |
| [目标拆分](backend/core/mixed_intents.py) · [混合请求](backend/application/mixed_turn.py) | 公开问题与本人订单分开，记录各目标的位置 |
| [方案条件](backend/core/compare_input.py) · [逐方案核验](backend/application/compare_turn.py) | 分别绑定城市、日期、票档和数量，再按目录核实 |
| [只读天气](backend/application/weather.py) · [MCP 契约](backend/tooling/ticket/weather_contract.py) | 明确的天气请求只传城市码、日期，工具默认关闭 |
| [模板交接](backend/application/handoff_template.py) | 区分用户自述、已核实与待核实，生成可复制文本，不创建工单 |
| [单轮执行](backend/application/private_turn.py) · [会话存储](backend/memory/private_conversation.py) | 汇总分支结果，在提交点复核会话与本轮状态 |

## 结果适用范围

[演示依赖](requirements-demo.txt)只支持上述示例和决策测试。本选集不包含 Vue、完整业务数据、部署环境、模型或正式评测材料。完整应用需要额外配置与资源。**Judge 校准未通过，保持禁用。正式留出验证延期。** 固定可见集结果仅用于工程回归。
