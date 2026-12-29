# ProgramWeave · 票务多 Agent 客服后端

> v0.1.0-beta.1 · Python 后端源码选集 · 原生编排 · 263 项可本地运行的决策测试

用户问「上海站场馆地址，查我的退款进度」，一句话里有两个目标。场馆地址可以从公开目录获取，退款进度则需要确认账号、订单归属和允许读取的字段。ProgramWeave 将这两类请求分开处理，再根据各自的证据组织回答。

[工程评测](VISIBLE.md) · [版本范围与已知限制](RELEASE.md) · [来源及使用范围](NOTICE.md)

## 先试一个例子

在仓库根目录用 Windows PowerShell 和 Python 3.12 执行。建议在新的终端窗口运行。安装依赖需要可用的 Python 包源，测试本身无需 API Key、前端、Redis 或大模型。

```powershell
py -3.12 -m venv .venv
$python = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $python -m pip install -r requirements-demo.txt
$env:PW_SEED_DIR = (Resolve-Path .\examples\lexicon).Path
$env:PYTHON_DOTENV_DISABLED = "1"
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = "1"
Push-Location backend
try {
    & $python -BX utf8 -c "from core.private_intents import identify; print(tuple(item.value for item in identify('上海站场馆地址，查我的退款进度').goals))"
    & $python -BX utf8 -m pytest -q -p no:cacheprovider tests/beta
} finally {
    Pop-Location
}
```

预期得到 `('venue_info', 'refund_status')` 和 `263 passed`。这里识别的是用户想做什么，不会执行退款或查询真实账户。示例词表只提供识别用的项目名、城市和场馆名，缺少完整目录的业务字段。请勿用它初始化业务库。

## 代码阅读路线

| 从哪里读 | 关注的问题 |
|---|---|
| [HTTP 入口](backend/api/beta.py) 与 [单轮执行](backend/application/private_turn.py) | 如何把一次请求交给业务处理，如何处理超时和重试 |
| [目标识别](backend/core/private_intents.py) | 如何区分场馆咨询、支付查询、出票与退款进度 |
| [订单指代](backend/core/private_binding.py) | 订单号、序号与当前列表版本是否一致，何时必须追问 |
| [暂存与恢复](backend/core/private_pause.py) | 临时询问公开问题后，哪些售后线索仍然有效 |
| [本人只读查询](backend/ticketing/private/owned.py) | 读取前如何核对归属及可见字段 |
| [可见集判分](backend/evaluation/ticket_beta/visible_checks.py) | 怎样核对事实、状态和禁用行为，防止两个入口犯同样的错误却通过 |

## 两组结果分别怎么看

- **当前选集**提供 3 个测试模块，覆盖意图、订单指代与暂存决策。使用 [演示依赖](requirements-demo.txt) 即可运行。
- **完整本地候选**使用 18 个已见模拟任务。HTTP 和隔离入口分别通过 54/54 个任务位置。两端输入相同，题数仍为 18。具体分母、时延与限制见[工程评测](VISIBLE.md)。

本选集省略前端、原始数据集、模型、部署配置、上游教程与完整评测材料。完整服务启动、浏览器演练及全量评测依赖这些材料。后端目录中的完整依赖清单仅供阅读完整实现时参考。
