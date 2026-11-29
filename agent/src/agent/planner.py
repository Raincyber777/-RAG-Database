"""学习规划器：任务型工具产出完整计划 dict，外层模型审阅后输出 {"task_result": true}。

数据一律经宿主 Backend（Django 桥接）按当前 UserContext 授权获取；
计划生成在工具内部一次性调用模型，避免外层多轮消耗预算。
"""
import json
import logging
from datetime import timedelta

from langchain.tools import ToolRuntime, tool
from langgraph.config import get_stream_writer

from .prompts import DATA_RULES
from .schemas import UserContext

logger = logging.getLogger(__name__)

PLANNER_TOOLS = {'query_timetable', 'query_wrongbook_stats', 'query_note_coverage', 'generate_study_plan'}

PLANNER_SYSTEM = '''你是「智学纪要」学习规划师，为学生制定可执行的个性化学习计划。
标准流程（一次只调用一个工具）：
1. 依次调用 query_wrongbook_stats、query_note_coverage、query_timetable 了解用户错题分布、已有纪要覆盖和课表安排；
   数据返回后先审阅再继续，不编造任何未返回的数据。
2. 调用 generate_study_plan 生成结构化计划（工具内部会综合数据产出完整计划 JSON）。
3. 审阅工具返回的计划，确认合理后输出 {"task_result": true}，系统取实际结果；
   计划明显不合理（如任务与错题无关）时先说明再重新调用工具。
规则：不查询其他用户；用户数据不足时如实说明并在计划中降低针对性；
不虚构课程名、知识点；JSON 场景只输出规定 JSON，不输出代码围栏。''' + DATA_RULES

PLAN_SCHEMA = '''只输出 {"summary":"一句话总述","days":[
{"label":"阶段标签（工具返回的 periods 里的 label，原样使用）","theme":"阶段主题","tasks":[
{"text":"具体任务","minutes":30,"ref":"任务依据，如：错题知识点「索引」/ 纪要《第5讲 索引与B+树》/ 周三 10:00 数据库系统课"}]}]}。
days 必须与工具返回的 periods 一一对应（数量、顺序、label 全部一致）。
学习内容必须在各阶段均匀分布：每个阶段的任务量与其覆盖天数成正比；
素材内容不足以填满全部阶段时，拉长学习节奏——安排复习巩固、错题重做、阶段自测、
交叉串联等循环任务填满整个时间范围，绝不前紧后松或后半程空转。
每阶段 2~5 个任务；minutes 为该阶段内单日建议完成的量。
任务必须与返回的错题知识点、纪要内容或课表课程对应，不得出现数据里没有的课程或知识点。''' + DATA_RULES


def build_planner_tools(service, safe):
    """Planner toolset；数据方法在宿主 Backend 上，权限由宿主校验。"""

    def _snapshot(runtime):
        """汇总三份数据作为生成依据；工具失败时由 _safe 统一降级。"""
        return {
            'timetable': service.backend.timetable(runtime.context),
            'wrongbook': service.backend.wrongbook_stats(runtime.context),
            'coverage': service.backend.note_coverage(runtime.context),
        }

    @tool
    def query_timetable(runtime: ToolRuntime) -> dict:
        """查询当前用户的每周课表（星期、起止时间、课程、地点）。"""
        return safe(lambda: {'timetable': service.backend.timetable(runtime.context)})

    @tool
    def query_wrongbook_stats(runtime: ToolRuntime) -> dict:
        """查询错题本统计：总数、按课程分布、薄弱知识点标签、最近错题列表。"""
        get_stream_writer()({'event': 'status', 'data': {'stage': 'analyzing'}})
        return safe(lambda: {'wrongbook': service.backend.wrongbook_stats(runtime.context)})

    @tool
    def query_note_coverage(runtime: ToolRuntime) -> dict:
        """查询用户已有的课堂纪要覆盖：课程、标题与主题列表。"""
        return safe(lambda: {'coverage': service.backend.note_coverage(runtime.context)})

    @tool
    def generate_study_plan(start_date: str, end_date: str, minutes_per_day: int,
                            runtime: ToolRuntime[UserContext]) -> dict:
        """综合课表、错题统计与纪要覆盖，生成 start_date 至 end_date（YYYY-MM-DD）、
        每天约 minutes_per_day 分钟的学习计划；日期必须使用我消息里给出的起止日期。"""
        def action():
            from datetime import date as _date
            try:
                d0 = _date.fromisoformat(start_date.strip())
                d1 = _date.fromisoformat(end_date.strip())
            except ValueError:
                raise ValueError('起止日期格式需为 YYYY-MM-DD')
            if d1 < d0:
                raise ValueError('结束日期不能早于开始日期')
            span = (d1 - d0).days + 1
            if span > 366:
                raise ValueError('计划时间范围最长 366 天')
            if not 15 <= minutes_per_day <= 1440:
                raise ValueError('每日时长需为 15~1440 分钟')
            # 阶段划分：≤14 天逐日；更长按周聚合成阶段（最多 12 段），每段带日期区间
            if span <= 14:
                periods = [{'label': f'第{i + 1}天（{(d0 + timedelta(days=i)).strftime("%m.%d")}）',
                            'from': (d0 + timedelta(days=i)).strftime('%m.%d'),
                            'to': (d0 + timedelta(days=i)).strftime('%m.%d'), 'days': 1}
                           for i in range(span)]
            else:
                n = min((span + 6) // 7, 12)
                per = span / n
                periods = []
                for i in range(n):
                    s = d0 + timedelta(days=round(i * per))
                    e = min(d0 + timedelta(days=round((i + 1) * per)) - timedelta(days=1), d1)
                    periods.append({'label': f'第{i + 1}阶段（{s.strftime("%m.%d")}~{e.strftime("%m.%d")}）',
                                    'from': s.strftime('%m.%d'), 'to': e.strftime('%m.%d'),
                                    'days': (e - s).days + 1})
            get_stream_writer()({'event': 'status', 'data': {'stage': 'planning', 'days': span}})
            snapshot = _snapshot(runtime)
            empty = not (snapshot['timetable'] or snapshot['wrongbook'].get('total') or snapshot['coverage'])
            data = service.gateway.chat_json(
                '你是「智学纪要」学习规划师，依据学生真实数据制定可执行计划。' + PLAN_SCHEMA,
                json.dumps({'start': d0.strftime('%Y.%m.%d'), 'end': d1.strftime('%Y.%m.%d'),
                            'span_days': span, 'minutes_per_day': minutes_per_day,
                            'periods': periods, 'data_empty': empty, **snapshot}, ensure_ascii=False),
                temperature=.4)
            plan_days = data.get('days') or []
            if not plan_days:
                raise ValueError('计划为空')
            return {'summary': str(data.get('summary', ''))[:200], 'days': plan_days,
                    'basis': snapshot, 'generated': True}
        return safe(action)

    return [query_timetable, query_wrongbook_stats, query_note_coverage, generate_study_plan]
