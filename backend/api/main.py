"""
EchoMind 智能客服系统 — FastAPI 入口

所有核心组件在 lifespan 中初始化，通过环境变量配置。
"""
import asyncio
import logging
import os
import pathlib
import sys
import time
import uuid
from tempfile import TemporaryDirectory
from contextlib import asynccontextmanager
from contextlib import nullcontext
from typing import Any, Dict, List, Literal, Optional


_ROOT = str(pathlib.Path(__file__).parent.parent.resolve())
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Response, UploadFile, File, Query, Request as HTTPRequest
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from api.auth import router as auth_router
from auth.auth_service import AuthService
from auth.session_store import SessionStore
from auth.user_repository import UserRepository, DEFAULT_DB
from core.access import authenticate_request
from core.runtime_profile import alpha_offline, validate_runtime
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field
from application.turn_service import RetryContextChanged, TurnConflict, TurnInput, TurnResult, TurnService
from core.performance import collect_performance

if not alpha_offline():
    load_dotenv(pathlib.Path(_ROOT) / '.env')

logging.basicConfig(
    level=getattr(logging, os.getenv("LOG_LEVEL", "INFO")),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

BANNER = r"""
    ʕ•ᴥ•ʔ  ʕ•ᴥ•ʔ  ʕ•ᴥ•ʔ
   ╔══════════════════════╗
   ║   EchoMind  v2.0     ║
   ║   智能客服 AI 系统    ║
   ╚══════════════════════╝
    ʕ•ᴥ•ʔ  ʕ•ᴥ•ʔ  ʕ•ᴥ•ʔ
"""

# ── 全局组件（lifespan 中初始化）─────────────────────────────────────────────
_orchestrator = None
_memory       = None
_tool_manager = None
_monitor      = None
_evaluator    = None
_skill_manager = None
_profile_updater = None
_mcp_client = None
from evaluation.jobs import EvaluationJobs
_eval_jobs = EvaluationJobs()

def _anthropic_cfg() -> Dict[str, Any]:
    key = os.getenv("ANTHROPIC_API_KEY", "")
    if not key:
        raise RuntimeError("未设置 ANTHROPIC_API_KEY")
    cfg: Dict[str, Any] = {
        "api_key":  key,
        "model":    os.getenv("ANTHROPIC_MODEL", "claude-3-5-sonnet-20241022").strip(),
    }
    base_url = os.getenv("ANTHROPIC_BASE_URL", "").strip()
    if base_url:
        cfg["base_url"] = base_url
    return cfg


def _initialize_memory(app, users, cfg):
    from memory.conversation_memory import MemoryManager

    # 记忆管理器（Redis 工作记忆 + ChromaDB 情景记忆/用户画像）
    _memory = MemoryManager(
        redis_url=os.getenv("REDIS_URL", "redis://redis:6379/0"),
        chroma_host=os.getenv("CHROMA_HOST", "chromadb"),
        chroma_port=int(os.getenv("CHROMA_PORT", "8000")),
        chroma_path=os.getenv("CHROMA_PERSIST_DIRECTORY", "/app/data/chroma"),
        api_key=cfg["api_key"],
        base_url=cfg.get("base_url"),
        model=cfg["model"],
    )

    app.state.auth = AuthService(users, SessionStore(
        _memory._redis, idle=int(os.getenv("PW_IDLE_SECONDS", "1800")),
        lifetime=int(os.getenv("PW_LOGIN_SECONDS", "28800")),
    ))
    return _memory


@asynccontextmanager
async def _ticket_runtime(app, users, eval_programs):
    """独立启动票务路径，不创建旧角色、旧检索集合或外部工具连接。"""
    global _memory, _monitor, _evaluator, _profile_updater
    from contextlib import AsyncExitStack
    from anthropic import AsyncAnthropic
    from application.ticket_turn import build_ticket_flow
    from core.concurrency import ProfileUpdater
    from core.ticket_intent_recognizer import TicketIntentRecognizer
    from evaluation.evaluator import EndToEndEvaluator, LLMJudge, TICKET_SCOPE
    from evaluation.ticket_tasks.runner import TicketTaskEvaluator
    from evaluation.turn_environment import build_evaluation_service
    from knowledge import load_corpus
    from knowledge.retrieval import configured_retriever
    from monitor.performance_monitor import PerformanceMonitor

    from core.offline_client import offline_client
    offline = alpha_offline()
    cfg = {"api_key": "", "model": "offline"} if offline else _anthropic_cfg()
    async with AsyncExitStack() as resources:
        client = offline_client() if offline else AsyncAnthropic(
            api_key=cfg["api_key"], base_url=cfg.get("base_url"), max_retries=0)
        resources.push_async_callback(client.close)
        corpus = load_corpus()
        live = configured_retriever(corpus, "live", client=client, model=cfg["model"])
        flow = build_ticket_flow(client=client, model=cfg["model"], programs=app.state.programs,
                                 corpus=corpus, retriever=live)
        _memory = _initialize_memory(app, users, cfg)
        resources.push_async_callback(_memory.close)
        _monitor = PerformanceMonitor(
            orchestrator=flow.execute, tool_manager=flow.execute.tools,
            interval_s=float(os.getenv("MONITOR_INTERVAL", "10")),
            prometheus_port=int(os.getenv("PROMETHEUS_PORT", "0")) or None,
            webhook_url=os.getenv("ALERT_WEBHOOK_URL") or None,
        )
        resources.push_async_callback(_monitor.stop)
        await _monitor.start()

        # 离线部署只暴露聊天，不装配在线裁判或后台摘要任务。保留原始消息和业务状态。
        if offline:
            app.state.ticket_flow = flow
            try:
                yield
            finally:
                app.state.auth = app.state.ticket_flow = None
                _memory = _monitor = None
            return

        evaluation = configured_retriever(corpus, "eval", client=client, model=cfg["model"])

        def new_eval_service():
            return build_evaluation_service(config=cfg, client=client, skills=flow.skills, knowledge_tools=None,
                                            programs=eval_programs, routing_mode="ticket", corpus=corpus,
                                            retriever=evaluation.fork() if evaluation else None)

        baseline = pathlib.Path(os.getenv("EVAL_BASELINE_PATH", "/app/data/eval/baseline.json"))
        _evaluator = EndToEndEvaluator(
            turn_service_factory=new_eval_service, dialog_scope=TICKET_SCOPE,
            recognizer=TicketIntentRecognizer(client=client, model=cfg["model"]),
            baseline_path=str(baseline.parent / TICKET_SCOPE / baseline.name), **cfg,
        )
        resources.push_async_callback(_evaluator.close)
        _profile_updater = ProfileUpdater(_memory, workers=int(os.getenv("PROFILE_UPDATE_WORKERS", "4")))
        _profile_updater.start()
        resources.push_async_callback(_profile_updater.close)
        resources.push_async_callback(_eval_jobs.close)
        app.state.ticket_tasks = TicketTaskEvaluator(
            eval_programs, flow.skills, client=client, model=cfg["model"], corpus=corpus, retriever=evaluation,
            judge=LLMJudge(client, os.getenv("EVAL_JUDGE_MODEL") or cfg["model"]),
            output=os.getenv("PW_EVAL_RUNS_DIR") or baseline.parent / "runs",
        )
        app.state.ticket_flow = flow
        try:
            yield
        finally:
            app.state.auth = app.state.ticket_flow = app.state.ticket_tasks = None
            _memory = _monitor = _evaluator = _profile_updater = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _orchestrator, _memory, _tool_manager, _monitor, _evaluator, _skill_manager, _profile_updater, _mcp_client

    from application.ticket_turn import routing_mode
    validate_runtime()
    mode = routing_mode()
    users = UserRepository(os.getenv("PW_ACCOUNT_DB", DEFAULT_DB))
    users.check_ready()
    from ticketing.seed import open_catalog
    app.state.programs = open_catalog()
    if alpha_offline():
        async with _ticket_runtime(app, users, None):
            yield
        return
    # 所有评测用例只读专用种子快照，查询各自使用独立的只读连接。
    eval_dir = TemporaryDirectory(prefix="pw-eval-")
    eval_programs = open_catalog(pathlib.Path(eval_dir.name) / "catalog.sqlite3")
    if mode == "ticket":
        with eval_dir:
            async with _ticket_runtime(app, users, eval_programs):
                yield
        return
    print(BANNER, flush=True)

    from agents.agent_orchestrator import AgentOrchestrator
    from core.intent_recognizer import IntentRecognizer
    from evaluation.evaluator import DIALOG_SCOPE, EndToEndEvaluator
    from evaluation.turn_environment import build_evaluation_service
    from tooling.knowledge_base import KnowledgeBase
    from tooling.tool_manager import MCPToolManager, Tool
    from monitor.performance_monitor import PerformanceMonitor
    from core.skill_loader import SkillManager

    cfg = _anthropic_cfg()
    logger.info(f"模型: {cfg['model']}  base_url: {cfg.get('base_url', '(官方)')}")

    # 意图识别器（Orchestrator 内部也会创建，这里单独暴露给 Evaluator）
    recognizer = IntentRecognizer(
        api_key=cfg["api_key"],
        base_url=cfg.get("base_url"),
        model=cfg["model"],
    )

    # Skills：启动时从目录加载业务能力说明，并在 Agent 调用 LLM 时动态注入。
    skills_dir = os.getenv("ECHOMIND_SKILLS_DIR", str(pathlib.Path(_ROOT) / "skills"))
    _skill_manager = SkillManager(
        root_dir=skills_dir,
        max_prompt_chars=int(os.getenv("ECHOMIND_SKILLS_MAX_PROMPT_CHARS", "5000")),
    )
    _skill_manager.load()

    # Agent 编排器
    _orchestrator = AgentOrchestrator(
        api_key=cfg["api_key"],
        base_url=cfg.get("base_url"),
        model=cfg["model"],
        skill_manager=_skill_manager,
    )

    _memory = _initialize_memory(app, users, cfg)

    # MCP 工具管理器 + RAG 知识库（基于 ChromaDB 的真实检索）
    _tool_manager = MCPToolManager(
        api_key=cfg["api_key"],
        base_url=cfg.get("base_url"),
        model=cfg["model"],
    )
    kb = KnowledgeBase(
        chroma_host=os.getenv("CHROMA_HOST", "chromadb"),
        chroma_port=int(os.getenv("CHROMA_PORT", "8000")),
        chroma_path=os.getenv("CHROMA_PERSIST_DIRECTORY", "/app/data/chroma"),
    )
    logger.info(f"知识库已加载: {await kb.doc_count_async()} 个文档片段")

    def knowledge_fallback(params: Dict[str, Any], context: Optional[Dict[str, Any]], error: str):
        query = params.get("query", "")
        return [{
            "title": "知识库降级结果",
            "content": f"知识库暂时不可用，未能完成对“{query}”的语义检索。请稍后重试，或转人工客服确认。",
            "score": 0.0,
            "fallback": True,
            "error": error,
        }]

    _tool_manager.register(Tool(
        name="knowledge_search",
        description="搜索知识库（基于 ChromaDB 向量检索）",
        handler=kb.search_handler,
        schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1, "maxLength": 2000},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 20},
            },
            "required": ["query"],
        },
        cache_ttl=300.0,
        supports_rerank=True,
        fallback=knowledge_fallback,
    ))
    # 只复制本地只读知识工具，评测不接入随后注册的外部 MCP 处理函数。
    knowledge_tools = _tool_manager.fork()
    from tooling.mcp_client import StandardMCPClient, load_servers
    from tooling.mcp_server import configure
    configure(kb, _tool_manager)
    mcp_config = pathlib.Path(os.getenv("MCP_SERVERS_CONFIG", str(pathlib.Path(_ROOT) / "config/mcp_servers.json")))
    enabled = os.getenv("MCP_EXTERNAL_ENABLED", "true").lower() in {"1", "true", "yes"}
    _mcp_client = StandardMCPClient(_tool_manager, load_servers(mcp_config) if enabled else [], _refresh_agent_tools)
    # —— 向agent暴露可用工具
    _refresh_agent_tools()
    await _mcp_client.start()

    # 性能监控（可选启动 Prometheus）
    prom_port = int(os.getenv("PROMETHEUS_PORT", "0")) or None
    _monitor = PerformanceMonitor(
        orchestrator=_orchestrator,
        tool_manager=_tool_manager,
        interval_s=float(os.getenv("MONITOR_INTERVAL", "10")),
        webhook_url=os.getenv("ALERT_WEBHOOK_URL") or None,
        prometheus_port=prom_port,
    )
    # 启动性能监控
    await _monitor.start()

    def new_eval_service():
        return build_evaluation_service(config=cfg, client=recognizer.client, skills=_skill_manager,
                                        knowledge_tools=knowledge_tools, programs=eval_programs)

    baseline = pathlib.Path(os.getenv("EVAL_BASELINE_PATH", "/app/data/eval/baseline.json"))
    _evaluator = EndToEndEvaluator(
        turn_service_factory=new_eval_service,
        recognizer=recognizer,
        api_key=cfg["api_key"],
        base_url=cfg.get("base_url"),
        model=cfg["model"],
        baseline_path=str(baseline.parent / DIALOG_SCOPE / baseline.name),
    )

    from core.concurrency import ProfileUpdater
    _profile_updater = ProfileUpdater(_memory, workers=int(os.getenv("PROFILE_UPDATE_WORKERS", "4")))
    _profile_updater.start()
    logger.info("EchoMind 已就绪")
    async with standard_mcp_server.session_manager.run():
        try:
            yield
        finally:
            app.state.auth = None
            await _eval_jobs.close()
            eval_dir.cleanup()
            await recognizer.client.close()
            await _evaluator.close()
            await _profile_updater.close()
            await _mcp_client.close()
            await _monitor.stop()
            if _memory is not None:
                await _memory.close()
            configure(None)
            _orchestrator = _memory = _tool_manager = _monitor = _evaluator = None
            _skill_manager = _profile_updater = _mcp_client = None
            logger.info("EchoMind 已关闭")


def _refresh_agent_tools():
    from agents.tools import build_shared_rag_tools
    if _orchestrator is not None and _tool_manager is not None:
        tools = build_shared_rag_tools(_tool_manager)
        if _mcp_client is not None:
            tools.update(_mcp_client.agent_tools())
        _orchestrator.set_shared_tools(tools)


from tooling.mcp_server import http_app as standard_mcp_app, server as standard_mcp_server


# ── FastAPI ───────────────────────────────────────────────────────────────────
app = FastAPI(title="ProgramWeave", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(auth_router)
# 仅在进程内由开发脚本调用，不挂载到用户应用或公网代理。
internal_app = FastAPI(title="ProgramWeave internal")


@app.exception_handler(RequestValidationError)
async def invalid_request(request, error):
    # FastAPI 默认的 input 字段可能包含原始密码。
    return JSONResponse({"detail": "请求参数无效"}, status_code=422)


@app.middleware("http")
async def access_control(request: HTTPRequest, call_next):
    async def authorized(req):
        return await _dispatch(req, call_next)

    return await authenticate_request(request, authorized)


async def _dispatch(request, call_next):
    is_chat = request.url.path == "/chat" and request.method == "POST"
    started = time.perf_counter()
    if is_chat and _monitor is not None and "requests_total" in _monitor._prom:
        _monitor._prom["requests_total"].inc()
    with collect_performance() if is_chat else nullcontext():
        response = await call_next(request)
    if is_chat:
        elapsed = (time.perf_counter() - started) * 1000
        response.headers["Server-Timing"] = f"chat;dur={elapsed:.1f}"
        if _monitor is not None and "chat_latency_ms" in _monitor._prom:
            _monitor._prom["chat_latency_ms"].labels(status=str(response.status_code)).observe(elapsed)
    return response


# ── 请求/响应模型 ─────────────────────────────────────────────────────────────
class ChatRequest(BaseModel):
    message:     str = Field(min_length=1, max_length=12000)
    client_request_id: Optional[str] = Field(default=None, min_length=1, max_length=128)  #逻辑消息id
    conv_id:     Optional[str] = Field(default=None, min_length=1, max_length=128)


class ChatResponse(TurnResult):
    """保留公开 API 的响应模型名称和字段。"""


class ToolTraceResponse(BaseModel):
    request_id: str
    found: bool
    trace: Dict[str, Any] = Field(default_factory=dict)


class RecentToolTracesResponse(BaseModel):
    items: List[Dict[str, Any]] = Field(default_factory=list)


# ── 路由 ──────────────────────────────────────────────────────────────────────
@app.get("/health")
async def health():
    if _orchestrator is None and getattr(app.state, "ticket_flow", None) is None:
        raise HTTPException(503, "服务未就绪")
    return {"status": "ok"}


@internal_app.get("/skills", tags=["Skills"])
async def skills_summary():
    """查看当前已加载的 Skills，便于确认热加载结果和排查解析错误。"""
    if flow := getattr(app.state, "ticket_flow", None):
        return flow.skills.summary()
    if _skill_manager is None:
        raise HTTPException(503, "Skills 未初始化")
    return _skill_manager.summary()


@internal_app.post("/skills/reload", tags=["Skills"])
async def reload_skills():
    """运行时重新扫描 Skill 目录，不需要重启服务。"""
    if flow := getattr(app.state, "ticket_flow", None):
        reloaded = await asyncio.to_thread(flow.skills.reload)
        return {"reloaded": reloaded, **flow.skills.summary()}
    if _skill_manager is None:
        raise HTTPException(503, "Skills 未初始化")
    _skill_manager.reload()
    if _orchestrator is not None:
        _orchestrator.set_skill_manager(_skill_manager)
    return _skill_manager.summary()

# ——  /chat  主链路
@app.post("/chat", response_model=ChatResponse)
async def chat(req: ChatRequest, http_request: HTTPRequest):
    """解析可信身份、补全请求标识，转交统一的单轮执行服务。"""
    from core.concurrency import ConversationBusyError, LeaseLostError

    flow = getattr(http_request.app.state, "ticket_flow", None)
    if (_orchestrator is None and flow is None) or _memory is None:
        raise HTTPException(503, "服务未就绪")
    account = http_request.state.account
    sessions = http_request.app.state.auth.sessions
    user = account.user_id
    client = req.client_request_id or str(uuid.uuid4())
    if req.conv_id:
        conv = req.conv_id
        allowed = await sessions.owns(account, conv)
    else:
        # 首轮响应丢失时，相同登录态与逻辑请求 ID 仍能找到原回执。
        conv = str(uuid.uuid5(uuid.UUID(account.session_id), client))
        allowed = await sessions.register_conversation(account, conv)
    if not allowed:
        raise HTTPException(403, "当前登录无法访问此会话")
    service = TurnService(_memory, _orchestrator, _profile_updater, ticket_flow=flow,
                          programs=getattr(http_request.app.state, "programs", None))
    try:
        result = await service.execute(TurnInput(user, conv, client, req.message))
        if result.status == "failed":
            return JSONResponse(result.model_dump(), status_code=503)
        return ChatResponse(**result.model_dump())
    except RetryContextChanged as ex:
        return JSONResponse({"detail": str(ex), "error_code": ex.error_code, "retryable": False}, status_code=409)
    except TurnConflict as ex:
        raise HTTPException(409, str(ex)) from ex
    except TimeoutError as ex:
        raise HTTPException(504, "本轮处理超过 50 秒，请使用相同 client_request_id 重试") from ex
    except (ConversationBusyError, LeaseLostError) as ex:
        raise HTTPException(503, str(ex)) from ex


@internal_app.get("/monitor")
async def monitor_summary():
    """实时监控摘要：Agent 成功率、工具统计、告警、优化建议。"""
    if _monitor is None:
        raise HTTPException(503, "服务未就绪")
    summary = _monitor.summary()
    if flow := getattr(app.state, "ticket_flow", None):
        summary["skill_stats"] = flow.skills.summary()
    return summary


@internal_app.get("/trace/tool/{request_id}", response_model=ToolTraceResponse)
async def get_tool_trace(request_id: str):
    """查看某次请求的工具调用明细。"""
    if _orchestrator is None and getattr(app.state, "ticket_flow", None) is None:
        raise HTTPException(503, "服务未就绪")
    trace = await _memory.get_trace(request_id) if _memory else None
    if not trace and _orchestrator is not None:
        trace = _orchestrator.get_tool_trace(request_id)
    return ToolTraceResponse(
        request_id=request_id,
        found=trace is not None,
        trace=trace or {},
    )


@internal_app.get("/trace/tools", response_model=RecentToolTracesResponse)
async def list_recent_tool_traces(limit: int = 20):
    """查看最近 N 次请求的工具调用明细。"""
    if _orchestrator is None and getattr(app.state, "ticket_flow", None) is None:
        raise HTTPException(503, "服务未就绪")
    return RecentToolTracesResponse(items=await _memory.recent_traces(limit) if _memory else _orchestrator.get_recent_tool_traces(limit=limit))


@internal_app.get("/metrics")
async def prometheus_metrics():
    """Prometheus 指标入口。"""
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@internal_app.post("/search")
async def search(query: str = Query(min_length=1, max_length=2000), top_k: int = Query(default=5, ge=1, le=20)):
    """
    演示检索优化链路：查询改写 → 并行召回 → 重排 → Top-K。
    展示 MCP 工具调用的核心亮点。
    """
    if _tool_manager is None:
        raise HTTPException(503, "服务未就绪")
    result = await _tool_manager.search_with_rewrite("knowledge_search", query, top_k=top_k)
    return {"query": query, "results": result.data, "reranked": result.reranked, "cached": result.cached}


class DocInput(BaseModel):
    """单篇文档输入。"""
    title:   str
    content: str
    document_id: Optional[str] = None


class BatchDocInput(BaseModel):
    """批量文档导入请求体。"""
    documents: List[DocInput]


class EvalIntentInput(BaseModel):
    """意图识别评测用例。"""
    message: str
    expected_intent: str
    context: Optional[Dict[str, Any]] = None


class EvalDialogInput(BaseModel):
    """对话质量评测用例。question 单轮，turns 多轮。"""
    question: Optional[str] = None
    reference_answer: Optional[str] = Field(default=None, max_length=12000)
    evidence: Optional[str] = Field(default=None, max_length=20000)
    turns: Optional[List[str]] = Field(default=None, max_length=50)
    user_id: Optional[str] = None
    conv_id: Optional[str] = None
    expected_agent: Optional[Literal["general", "program", "policy", "technical", "billing", "escalation"]] = None
    expected_intent: Optional[str] = None
    required_tools: List[str] = Field(default_factory=list, max_length=20)
    required_skills: Optional[List[str]] = Field(default=None, max_length=20)
    forbidden_skills: Optional[List[str]] = Field(default=None, max_length=20)
    required_steps: Optional[List[str]] = Field(default=None, max_length=20)
    expected_entities: Dict[str, List[str]] = Field(default_factory=dict)


class EvalRunInput(BaseModel, extra="forbid"):
    """评测请求。为空时使用内置默认用例。"""
    intent_cases: Optional[List[EvalIntentInput]] = Field(default=None, max_length=200)
    dialog_cases: Optional[List[EvalDialogInput]] = Field(default=None, max_length=100)
    suite: Optional[Literal["ticket_smoke_v1", "ticket_alpha_v1", "ticket_intents_v1",
                            "ticket_knowledge_v1", "custom"]] = None
    task_ids: Optional[List[str]] = Field(default=None, min_length=1, max_length=36)
    repeat: Optional[int] = Field(default=None, strict=True)
    mode: Optional[Literal["deterministic", "hybrid"]] = None
    online: Optional[bool] = Field(default=None, strict=True)

    @property
    def has_inline_cases(self):
        return self.dialog_cases is not None or self.intent_cases is not None


@internal_app.post("/knowledge/add", tags=["知识库"])
async def add_knowledge(body: BatchDocInput):
    """
    批量导入文档到知识库。

    文档会自动切片（每片 500 字）并存入 ChromaDB，ChromaDB 内置 Embedding 模型自动向量化。

    示例请求体：
    ```json
    {
      "documents": [
        {"title": "退款政策", "content": "用户在购买后 7 天内可以申请无理由退款..."},
        {"title": "配送说明", "content": "标准配送 3-5 个工作日..."}
      ]
    }
    ```
    """
    tool = _tool_manager._tools.get("knowledge_search") if _tool_manager else None
    if tool is None:
        raise HTTPException(503, "知识库未初始化")
    kb = tool.handler.__self__
    try:
        count = await kb.add_documents_async([d.model_dump(exclude_none=True) for d in body.documents])
    except ValueError as ex:
        raise HTTPException(400, str(ex)) from ex
    finally:
        _tool_manager.invalidate_cache("knowledge_search")
    total = await kb.doc_count_async()
    return {"message": f"成功导入 {count} 个文档片段", "added_chunks": count, "total_chunks": total}


@internal_app.post("/knowledge/upload", tags=["知识库"])
async def upload_knowledge(file: UploadFile = File(...)):
    """
    上传文件导入知识库。

    支持格式：
    - `.txt` / `.md`：整个文件作为一篇文档，文件名作为标题
    - `.json`：JSON 数组格式 `[{"title": "...", "content": "..."}, ...]`

    文件大小限制：10MB
    """
    tool = _tool_manager._tools.get("knowledge_search") if _tool_manager else None
    if tool is None:
        raise HTTPException(503, "知识库未初始化")
    kb = tool.handler.__self__

    filename = file.filename or "unknown"
    if pathlib.Path(filename).suffix.lower() not in {".txt", ".md", ".json"}:
        raise HTTPException(400, "仅支持 .txt、.md、.json 文件")
    content = await file.read(10 * 1024 * 1024 + 1)
    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(413, "文件大小超过 10MB 限制")

    text = content.decode("utf-8", errors="ignore")
    filename = file.filename or "unknown"

    if filename.lower().endswith(".json"):
        import json as _json
        try:
            docs = _json.loads(text)
            if not isinstance(docs, list):
                raise HTTPException(400, "JSON 文件应为数组格式: [{title, content}, ...]")
        except _json.JSONDecodeError as e:
            raise HTTPException(400, f"JSON 解析失败: {e}")
    else:
        # txt / md：整个文件作为一篇文档
        title = filename.rsplit(".", 1)[0] if "." in filename else filename
        docs = [{"title": title, "content": text}]

    try:
        validated = [DocInput.model_validate(doc).model_dump(exclude_none=True) for doc in docs]
        count = await kb.add_documents_async(validated)
    except ValueError as ex:
        raise HTTPException(400, "文档格式不正确：需要非空 title、content 和可选 document_id") from ex
    finally:
        _tool_manager.invalidate_cache("knowledge_search")
    total = await kb.doc_count_async()
    return {
        "message": f"文件 {filename} 导入成功",
        "added_chunks": count,
        "total_chunks": total,
    }


@internal_app.get("/knowledge/stats", tags=["知识库"])
async def knowledge_stats():
    """查看知识库统计信息（文档片段总数）。"""
    tool = _tool_manager._tools.get("knowledge_search") if _tool_manager else None
    if tool is None:
        raise HTTPException(503, "知识库未初始化")
    kb = tool.handler.__self__
    return {"total_chunks": await kb.doc_count_async()}


@internal_app.post("/eval/run", status_code=202)
async def run_eval(body: Optional[EvalRunInput] = None):
    if _evaluator is None:
        raise HTTPException(503, "服务未就绪")
    snapshot = body.model_copy(deep=True) if body else None
    if body and body.suite != "ticket_knowledge_v1" and (body.repeat is not None or len(body.task_ids or []) > 24):
        raise HTTPException(422, "该参数仅适用于知识专项")
    if body and any(value is not None for value in (body.suite, body.task_ids, body.mode, body.online)):
        if not getattr(app.state, "ticket_tasks", None):
            raise HTTPException(422, "当前模式不支持票务任务集")
        if body.has_inline_cases:
            if body.suite != "custom" or any(v is not None for v in (body.task_ids, body.mode, body.online)):
                raise HTTPException(422, "旧格式用例不可混用任务编号或运行配置")
        elif body.suite == "ticket_knowledge_v1":
            if body.online or body.mode == "hybrid" or body.repeat not in (None, 1, 3):
                raise HTTPException(422, "知识专项仅允许离线确定性评测，重复 1 或 3 次")
            from evaluation.ticket_knowledge.loader import load_plan
            try:
                load_plan(app.state.ticket_tasks.corpus, body.task_ids or ())
            except (KeyError, OSError, ValueError) as exc:
                raise HTTPException(422, "知识专项任务或数据清单无效") from exc
        elif body.suite == "ticket_intents_v1":
            if body.task_ids or body.mode == "hybrid":
                raise HTTPException(422, "意图专项不接受对话任务或裁判")
        elif body.suite == "custom" or body.task_ids:
            from evaluation.ticket_tasks.loader import select_tasks
            try:
                select_tasks(body.suite or "custom", body.task_ids or ())
            except ValueError as exc:
                raise HTTPException(422, "任务选择无效") from exc
    try:
        return _eval_jobs.submit(lambda progress: _execute_eval(snapshot, progress))
    except RuntimeError as ex:
        raise HTTPException(429, str(ex)) from ex


@internal_app.get("/eval/jobs/{job_id}")
async def get_eval_job(job_id: str):
    job = _eval_jobs.get(job_id)
    if job is None:
        raise HTTPException(404, "评测任务不存在或已过期；服务重启后需要重新提交")
    return job


async def _execute_eval(body: Optional[EvalRunInput] = None, progress=None):
    """运行内置评测用例，返回评测报告。"""
    if _evaluator is None:
        raise HTTPException(503, "服务未就绪")
    from evaluation.evaluator import (DEFAULT_DIALOG_CASES, DEFAULT_INTENT_CASES, DIALOG_SCOPE,
                                      TICKET_SCOPE, IntentTestCase)

    scope = getattr(_evaluator, "dialog_scope", DIALOG_SCOPE)
    ticket = scope == TICKET_SCOPE
    if ticket and (body is None or not body.has_inline_cases):
        request = body or EvalRunInput()
        suite = request.suite or ("custom" if request.task_ids else "ticket_smoke_v1")
        return await app.state.ticket_tasks.run(
            suite, request.task_ids or (), mode=request.mode or "deterministic",
            online=bool(request.online), progress=progress, repeat=request.repeat or 1)
    if body and body.intent_cases is not None:
        intent_cases = [
            IntentTestCase(
                message=c.message,
                expected_intent=c.expected_intent,
                context=c.context,
            )
            for c in body.intent_cases
        ]
    else:
        intent_cases = [] if ticket else DEFAULT_INTENT_CASES

    if body and body.dialog_cases is not None:
        dialog_cases = [
            c.model_dump(exclude_none=True)
            for c in body.dialog_cases
        ]
    else:
        dialog_cases = [] if ticket else DEFAULT_DIALOG_CASES

    report = await _evaluator.run(
        intent_cases=intent_cases,
        dialog_cases=dialog_cases,
        progress=progress,
    )
    return {
        "pass_rate":       report.pass_rate,
        "scope":           scope if (dialog_cases or ticket) else "intent",
        "status":          report.status,
        "suite_id":        report.suite_id,
        "regression_note": report.regression_note,
        "valid_total":     report.valid_total,
        "evaluation_errors": report.evaluation_errors,
        "total":           report.total,
        "passed":          report.passed,
        "avg_scores":      report.avg_scores,
        "regressions":     report.regressions,
        "recommendations": report.recommendations,
        "results": [
            {
                "test_id": r.test_id,
                "passed": r.passed,
                "scores": r.scores,
                "detail": r.detail,
                "metadata": r.metadata,
            }
            for r in report.results
        ],
    }


class MCPCallInput(BaseModel):
    name: str
    arguments: Dict[str, Any] = Field(default_factory=dict)


@internal_app.get("/integrations/embedding", tags=["Embedding"])
async def embedding_status():
    if _orchestrator is None:
        raise HTTPException(503, "服务未就绪")
    recognizer = _orchestrator._intent_recognizer
    return {**recognizer._embedding.status(), 'branch_enabled': recognizer._embedding_enabled}


class EmbeddingCheckInput(BaseModel):
    message: str = Field(default='这笔钱能退给我吗？', min_length=1, max_length=2000)


@internal_app.post('/integrations/embedding/check', tags=['Embedding'])
async def embedding_check(req: EmbeddingCheckInput):
    """仅运行意图向量分支，验证模板和问题的实际来源，不调用聊天模型。"""
    if _orchestrator is None:
        raise HTTPException(503, '服务未就绪')
    return await _orchestrator._intent_recognizer.check_embedding(req.message)


@internal_app.get("/integrations/mcp", tags=["MCP"])
async def mcp_status():
    """查看外部标准 MCP 连接状态和已发现的白名单工具。"""
    if _mcp_client is None:
        raise HTTPException(503, "MCP 尚未初始化")
    return _mcp_client.summary()


@internal_app.post("/integrations/mcp/call", tags=["MCP"])
async def mcp_call(body: MCPCallInput):
    """调试已配置的外部 MCP 工具，无需先调用 LLM。"""
    if _mcp_client is None or _tool_manager is None:
        raise HTTPException(503, "MCP 尚未初始化")
    if not _mcp_client.owns_tool(body.name):
        raise HTTPException(404, "MCP 工具未连接或未在配置白名单中")
    result = await _tool_manager.call(body.name, body.arguments)
    return {"success": result.success, "data": result.data, "error": result.error,
            "cached": result.cached, "latency_ms": round(result.latency_ms, 1)}


internal_app.mount("/mcp", standard_mcp_app)


if __name__ == "__main__":
    if "--cli" in sys.argv:
        from api.cli import main
        asyncio.run(main())
    else:
        uvicorn.run(
            "api.main:app",
            host=os.getenv("API_HOST", "0.0.0.0"),
            port=int(os.getenv("API_PORT", "8000")),
            reload=os.getenv("APP_ENV") == "development",
        )
