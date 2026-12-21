# backend/core/exceptions.py
# NukeAgent 统一异常体系：所有自定义异常都继承同一个基类，
# 便于「一次捕获全部」以及按「可重试 / 不可重试」分类处理。


class NukeAgentBaseError(Exception):
    """所有 NukeAgent 自定义异常的基类（继承 Python 内置的 Exception）。
    比普通异常多带两样上下文：是哪个 Agent 出的错、以及任意细节字典。"""
    def __init__(self, message: str, agent_type: str = "", details: dict = None):
        # message：错误描述文字；agent_type：哪个 Agent（qa/safety_exam/...）；details：额外细节
        super().__init__(message)          # 调用父类 Exception 的初始化，把错误消息存好
        self.agent_type = agent_type       # 记录出错的 Agent 类型，方便日志与排查
        self.details = details or {}       # 记录细节字典；传 None 时用空字典 {} 兜底，避免后续访问报错


class LLMAPIError(NukeAgentBaseError):
    """大模型 API 调用失败（超时 / 限流 / 网络错误）。属于【可重试】异常。"""
    pass                                   # 无需额外逻辑，直接继承基类的能力即可


class AgentExecutionError(NukeAgentBaseError):
    """Agent 业务逻辑执行失败。"""
    pass


class PipelineError(NukeAgentBaseError):
    """多 Agent Pipeline（流水线编排）失败。"""
    pass


class IntentRouteError(NukeAgentBaseError):
    """意图识别路由失败（没判断出该交给哪个 Agent）。"""
    pass


class MilvusConnectionError(NukeAgentBaseError):
    """Milvus 向量库连接失败。属于【可重试】异常。"""
    pass


class FileParseError(NukeAgentBaseError):
    """文件解析失败（Word / PDF）。"""
    pass


class InvalidInputError(NukeAgentBaseError):
    """用户输入不合法。属于【不可重试】异常（重试也不会变合法）。"""
    pass


class AuthenticationError(NukeAgentBaseError):
    """认证失败。属于【不可重试】异常。"""
    pass


class ConcurrencyLimitError(NukeAgentBaseError):
    """并发闸门已满（快速失败）。属于【不可重试】异常（立刻重试只会继续被拒）。"""
    pass


class RateLimitExceeded(NukeAgentBaseError):
    """请求过于频繁（令牌桶限流）。属于【不可重试】异常。"""
    pass


class CircuitOpenError(NukeAgentBaseError):
    """下游熔断器打开（快速失败）。属于【不可重试】异常，调用方应直接走降级。"""
    pass
if __name__ == '__main__':
    # 抛出一个带上下文的异常，并用基类捕获
    try:
        raise LLMAPIError("DeepSeek 超时", agent_type="qa", details={"timeout": 30})
    except Exception as e:
        print("捕获:", type(e).__name__, "| msg:", e, "| agent:", e.agent_type, "| details:", e.details)

    print("LLMAPIError 是 NukeAgentBaseError 子类:", issubclass(LLMAPIError, NukeAgentBaseError))