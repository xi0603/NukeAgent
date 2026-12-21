# backend/config.py
# 全项目唯一的「配置中心」：从 .env.local 读取所有配置项，供任何模块取用。

from pydantic_settings import BaseSettings   # Pydantic 的「配置基类」，能自动从环境变量/.env 读取并做类型校验
from functools import lru_cache              # 标准库装饰器：缓存函数结果，让函数实际只执行一次
import os, sys
live_path = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

env_local_path = os.path.join(live_path, ".env.local")

class Settings(BaseSettings):
    """配置模型：每个类属性对应 .env.local 里的一项配置。
    继承 BaseSettings 后，Pydantic 会自动把同名（大小写不敏感）的配置读进来并转成对应类型。"""

    # ── 数据库（PostgreSQL）──
    db_host: str = "localhost"   # 主机；写了默认值 = 可选项
    db_port: int = 5433          # 端口；本机 5432 已占用，隔离到 5433
    db_name: str = "nukeagent"    # 库名
    db_user: str                 # 用户名；没有默认值 = 必填，.env.local 缺了会启动报错
    db_password: str             # 密码；同样必填

    @property
    def database_url(self) -> str:
        """把上面几个散件拼成 SQLAlchemy 需要的连接串（用户名/密码做 URL 编码，支持 @ # / 等特殊字符）。"""
        from urllib.parse import quote_plus
        user = quote_plus(self.db_user or "")
        password = quote_plus(self.db_password or "")
        return (
            f"postgresql+asyncpg://{user}:{password}"
            f"@{self.db_host}:{self.db_port}/{self.db_name}"
        )

    # ── Milvus 向量库 ──
    milvus_host: str = "localhost"
    milvus_port: int = 19531     # 本机 19530 已占用，隔离到 19531

    # ── 大模型（DeepSeek）──
    deepseek_api_key: str                                   # 必填：DeepSeek 的 API Key
    deepseek_base_url: str = "https://api.deepseek.com/v1"  # DeepSeek 接口地址
    deepseek_model_chat: str = "deepseek-chat"              # 对话模型名
    llm_extra_body: str = ""                                # 透传给 OpenAI 兼容接口的 extra_body（JSON 字符串，如 {"thinking":{"type":"disabled"}}）

    # ── 本地模型权重路径 ──
    reranker_model_path: str = "./models/reranker/bge-reranker-large"    # 精排模型
    classifier_model_path: str = "./models/classifier/all-MiniLM-L6-v2"  # 意图分类模型
    bge_m3_model_path: str = "./models/embedding/bge-m3"                 # 嵌入模型
    finetuned_classifier_path: str="./models/classifier/finetune"
    reranker_allow_remote: bool = False                                 # 本地权重缺失时是否允许联网下载（默认禁止，生产可复现）
    reranker_remote_model: str = "BAAI/bge-reranker-large"              # 允许联网时使用的 HF 模型 ID（与本地模型保持一致）

    # ── JWT 认证 ──
    jwt_secret_key: str                           # 必填：签发登录令牌用的密钥
    jwt_algorithm: str = "HS256"                  # 签名算法
    jwt_access_token_expire_minutes: int = 60     # Access Token 有效期（分钟，短效 + refresh 续期；泄露窗口可控）
    jwt_refresh_token_expire_days: int = 7        # Refresh Token 有效期（天）
    refresh_rotation_grace_seconds: int = 30       # Refresh 轮换宽限期（秒）：并发刷新时旧 token 在宽限期内仍可换新，超期视为泄露

    # ── MCP Server 地址（第五章用）──
    web_search_mcp_url: str = "http://localhost:8000/mcp/web-search"
    mcp_api_token: str = ""                       # MCP 内部服务令牌（非空时 /mcp/* 需带 X-MCP-Token 头；生产必填）

    # ── Web 搜索（Tavily 可选；留空则自动用免费的 DuckDuckGo）──
    tavily_api_key: str = ""

    # ── 应用基础配置 ──
    app_env: str = "local"                     # 运行环境标识
    app_port: int = 8000                       # 监听端口
    log_level: str = "INFO"                    # 日志级别
    log_json: bool = False                     # 日志是否输出 JSON 行格式（生产建议 true，给日志平台采集）
    cors_allow_origins: str = (                # CORS 白名单（逗号分隔；同源部署时可留空）
        "http://localhost:3000,http://localhost:5173,http://localhost:8080,"
        "http://127.0.0.1:3000,http://127.0.0.1:5173,http://127.0.0.1:8080"
    )

    # ── 高并发治理（可调，默认值见 backend/core/concurrency.py）──
    rate_limit_chat_capacity: int = 30          # 对话入口令牌桶容量（单用户突发上限）
    rate_limit_chat_refill_per_sec: float = 0.5  # 对话入口令牌桶补充速度（个/秒）
    concurrency_acquire_timeout: float = 2.0    # 并发闸门等待超时（秒），超时快速失败
    redis_url: str = ""                         # Redis 地址（如 redis://localhost:6380/0）；留空 = 进程内本地模式

    # ── LLM 成本治理 ──
    llm_daily_token_budget: int = 0             # 每租户每日 token 预算；0 = 不限制
    llm_estimated_tokens_per_request: int = 3000  # 每次请求的预算预扣估算值（防并发 TOCTOU 超支）

    # ── 熔断器（LLM / Milvus 持续故障时快速失败）──
    circuit_breaker_failure_threshold: int = 5     # 连续失败达到多少次后打开
    circuit_breaker_recovery_seconds: float = 30.0  # OPEN 后多久进入 HALF_OPEN 试探
    retry_total_deadline_seconds: float = 60.0     # 同步对话单次 with_retry 总预算（秒）
    retry_job_total_deadline_seconds: float = 900.0  # 后台重任务（整图批改/审查）总预算（秒）

    # ── QA 质量与安全策略 ──
    qa_allow_uncited_answer: bool = False          # 低置信度且无 Web 依据时是否允许 LLM 直答；核电生产默认 false = 无引用不作答
    # 答案级引用一致性校验（Generate → Verify → Repair）：阈值可按金标集校准
    groundedness_min_coverage: float = 0.35        # 回答与参考内容的字符 bigram 覆盖度阈值
    groundedness_min_numeric_support: float = 0.8  # 回答中的数值能在参考内容中找到的比例阈值
    groundedness_repair_enabled: bool = True       # 未通过时是否允许严格重生成一次（仍不通过则显式降级）
    router_confidence_threshold: float = 0.6       # LLM 路由置信度低于该值 → 转 clarify 追问

    # ── Checkpointer 持久化 ──
    checkpoint_backend: str = "memory"          # memory（默认，进程内）/ postgres（AsyncPostgresSaver，需 requirements-persistence.txt）
    checkpoint_postgres_url: str = ""           # 留空则由 database_url 自动转换（去掉 +asyncpg）

    # ── 运维安全 ──
    metrics_token: str = ""                     # 非空时 /metrics 需带 X-Metrics-Token 头（防止指标裸奔）
    upload_dir: str = "./uploads"               # 上传文件落盘目录（相对项目根或绝对路径；多实例需共享卷/对象存储）
    trace_export_file: str = ""                 # 非空时每条 trace 结束时追加 JSONL 到该文件（Loki/Filebeat 采集，重启不丢）

    # ── OpReport 输入限制 ──
    opreport_max_chars: int = 12000             # 送进 LLM 的报告原文最大字符数（避免只截前 4000 字丢掉尾部）
    opreport_max_pages: int = 50                # PDF 最多解析页数（防止超长 PDF 拖垮解析）

    # ── 后台任务队列（持久化 job）──
    job_worker_enabled: bool = True             # lifespan 中启动后台 job worker
    job_worker_concurrency: int = 2             # 单 worker 并发消费数（批改/审查任务并行）
    job_poll_interval: float = 1.0              # worker 轮询间隔（秒）
    job_max_attempts: int = 2                   # 单个后台 job 最大尝试次数
    job_stale_minutes: int = 15                 # running 超过多少分钟视为崩溃遗留（才允许被恢复重排）

    class Config:
        """Pydantic 的元配置：告诉 BaseSettings 该怎么读取配置。"""
        env_file = env_local_path          # 从这个文件读取配置
        env_file_encoding = "utf-8"      # 文件编码
        case_sensitive = False           # 大小写不敏感：环境变量 DB_HOST 能对应字段 db_host
        extra = "ignore"                 # .env.local 里多出来的、模型没定义的字段一律忽略（不报错）


@lru_cache()                             # 缓存：保证 get_settings() 只创建一次 Settings、只读一次文件
def get_settings() -> Settings:
    """获取全局唯一的配置对象。任何模块要用配置，都调用这个函数。"""
    return Settings()                    # 首次调用时创建实例；之后每次都返回同一个缓存对象


if __name__ == '__main__':
    settings = get_settings()
    print(settings.database_url)
    print(settings.db_user)
    ...
