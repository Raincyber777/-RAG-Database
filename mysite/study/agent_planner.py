"""学习计划生成：复用问答 Agent 运行时（LangGraph + 工具循环），白名单仅规划工具。

素材绑定单一纪要（Note 对象）；时间范围由前端起止日期给出（最长 366 天），
generate_study_plan 工具内部产出完整计划 dict，外层模型以 {"task_result": true} 透传。
"""
import logging
from uuid import uuid4

logger = logging.getLogger(__name__)


def generate_plan(user, note, start_date, end_date, minutes_per_day):
    """按日期区间生成计划并返回计划 dict；Agent 不可用或产出异常时抛 RuntimeError（文案面向用户）。"""
    from agent.planner import PLANNER_SYSTEM, PLANNER_TOOLS
    from agent.runtime import open_agent
    from qa.agent_bridge import UNAVAILABLE, DjangoNoteBackend, agent_settings

    backend = DjangoNoteBackend(user, note)
    with open_agent(backend, settings=agent_settings(), tool_names=PLANNER_TOOLS,
                    system_prompt=PLANNER_SYSTEM,
                    max_model_calls=8) as agent:
        message = (
            f'请为我制定 {start_date.strftime("%Y.%m.%d")} 至 {end_date.strftime("%Y.%m.%d")} '
            f'（共 {(end_date - start_date).days + 1} 天）、每天约 {minutes_per_day} 分钟的学习计划，'
            f'素材绑定纪要《{note.title}》。'
            '先依次查询错题统计、课表，审阅数据后再调用 generate_study_plan；'
            '学习内容要均匀分布到整个时间范围——内容少就拉长节奏，用复习巩固与自测填满。')
        result = agent.invoke(message, context=backend.context, thread_id='plan-' + uuid4().hex)
    output = result.get('output') or {}
    if output.get('degraded') or not output.get('days'):
        logger.warning('学习计划生成降级：%s', str(output.get('answer', ''))[:80])
        raise RuntimeError(output.get('answer') or UNAVAILABLE)
    return output
