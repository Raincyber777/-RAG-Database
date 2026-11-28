"""学习计划生成：复用问答 Agent 运行时（LangGraph + 工具循环），白名单仅规划工具。

数据经 DjangoNoteBackend 按 UserContext 授权读取；generate_study_plan 工具
内部一次性调用模型产出完整计划 dict，外层模型以 {"task_result": true} 透传。
"""
import logging
from uuid import uuid4

logger = logging.getLogger(__name__)


def generate_plan(user, days=5, minutes_per_day=90):
    """生成并返回计划 dict；Agent 不可用或产出异常时抛 RuntimeError（文案面向用户）。"""
    from agent.planner import PLANNER_SYSTEM, PLANNER_TOOLS
    from agent.runtime import open_agent
    from qa.agent_bridge import UNAVAILABLE, DjangoNoteBackend, agent_settings

    backend = DjangoNoteBackend(user, None)
    with open_agent(backend, settings=agent_settings(), tool_names=PLANNER_TOOLS,
                    system_prompt=PLANNER_SYSTEM,
                    max_model_calls=6) as agent:
        message = (f'请为我生成 {days} 天、每天约 {minutes_per_day} 分钟的学习计划。'
                   '先依次查询错题统计、纪要覆盖和课表，审阅数据后再调用 generate_study_plan。')
        result = agent.invoke(message, context=backend.context, thread_id='plan-' + uuid4().hex)
    output = result.get('output') or {}
    if output.get('degraded') or not output.get('days'):
        logger.warning('学习计划生成降级：%s', str(output.get('answer', ''))[:80])
        raise RuntimeError(output.get('answer') or UNAVAILABLE)
    return output
