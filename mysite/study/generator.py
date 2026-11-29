"""AI 导出生成核心：被 /api/study/export/（学习中心导出）与问答内文件生成共用。

generate_export_file(user, kind, note_id, topic) -> (bytes, filename, summary)
解析失败 / 超时 / 参数无效时抛 ValueError（文案面向用户，可直接展示）。
"""
import io
import json

from django.shortcuts import get_object_or_404

from mysite import llm, rag
from notes.models import Note
from quiz.models import WrongRecord

from .exporters import render_docx, render_pptx, render_xlsx

OUTLINE_PROMPT = '''你是学习资料编辑。依据给定的课堂纪要材料或需求描述，产出一份结构化复习提纲 Word 文档内容。
只输出 JSON：{"title":"文档标题","subtitle":"一句话副标题","sections":[{"heading":"章节标题",
"paragraphs":["段落"],"bullets":["要点"]}]}；3~6 个 sections；每段 1~3 条段落或 3~8 条要点；
内容忠于给定来源：材料存在时必须来自材料；仅有需求描述时围绕需求合理展开，不虚构具体数据；
文本中不要出现 Markdown 符号。'''

PPTX_PROMPT = '''你是课堂汇报设计师。依据给定的课堂纪要材料或需求描述，设计一份学生课堂汇报 PPT。
只输出 JSON：{"title":"PPT标题","subtitle":"一句话副标题","slides":[{"title":"页标题",
"bullets":["要点"],"note":"本页备注"}]}；8~10 页（系统自动生成封面，不要把封面算进去）；
每页 3~6 条要点，每条不超过 40 字；内容忠于给定来源：材料存在时必须来自材料；
仅有需求描述时围绕需求合理展开，不虚构具体数据。'''

REPORT_PROMPT = '''你是学习分析师。依据给定学生的学习数据，产出一份学习分析报告 Word 文档内容。
只输出 JSON：{"title":"学习分析报告","subtitle":"一句话概要","sections":[{"heading":"章节标题",
"paragraphs":["段落"],"bullets":["要点"]}]}；必须包含「整体状况」「薄弱环节」「已覆盖内容」「改进建议」
四个部分；引用数据时使用给定真实数字；改进建议具体可执行。'''


def _llm_json(prompt: str):
    """json_mode 生成 + 一次重试：qwen-plus 长 JSON 实测 45~90s，180s 起步。"""
    for _ in range(2):
        raw = llm.chat([{'role': 'user', 'content': prompt}], json_mode=True, timeout=180)
        if raw:
            try:
                data = json.loads(raw)
                if isinstance(data, dict):
                    return data
            except ValueError:
                continue
    return None


def _note_material(note: Note) -> str:
    text = '\n'.join([note.theme or '', *[f"[{c['ref']}] {c['text']}" for c in rag.chunk_note(note)]])
    return text[:12000]


def _wrong_stats(user):
    from collections import Counter
    rows = (WrongRecord.objects.filter(user=user).select_related('quiz')
            .order_by('-created_at')[:120])
    by_course: Counter = Counter()
    by_knowledge: Counter = Counter()
    recent = []
    for record in rows:
        quiz = record.quiz
        by_course[quiz.course or '未分类'] += 1
        if quiz.knowledge:
            by_knowledge[quiz.knowledge] += 1
        if len(recent) < 8:
            recent.append({'course': quiz.course, 'type': quiz.get_type_display(),
                           'stem': quiz.stem[:60], 'knowledge': quiz.knowledge})
    return {'total': len(rows),
            'by_course': dict(by_course.most_common(8)),
            'weak_points': [{'knowledge': k, 'count': c} for k, c in by_knowledge.most_common(8)],
            'recent': recent}


def generate_export_file(user, kind: str, note_id=None, topic: str = '', question: str = ''):
    """按 kind 生成文件。返回 (bytes, filename, summary)。参数无效/超时抛 ValueError。"""
    topic = (topic or question or '').strip()
    note = None
    if note_id:
        note = get_object_or_404(Note, pk=note_id, uploader=user, status=Note.Status.DONE)

    def _require(spec):
        if spec is None:
            raise ValueError('模型服务暂不可用或生成超时，请稍后再试')
        return spec

    if kind == 'xlsx-wrongbook':
        from .models import TimetableSlot
        rows = (WrongRecord.objects.filter(user=user).select_related('quiz')
                .order_by('-created_at')[:300])
        detail = [[r.quiz.course or '未分类', r.quiz.get_type_display(), r.quiz.stem[:80],
                   r.quiz.knowledge, r.created_at.strftime('%m-%d %H:%M')] for r in rows]
        stats = _wrong_stats(user)
        weak = [[w['knowledge'], w['count']] for w in stats['weak_points']]
        timetable = [[dict(TimetableSlot.Weekday.choices)[s.weekday], s.start_time.strftime('%H:%M'),
                      s.end_time.strftime('%H:%M'), s.course, s.location]
                     for s in TimetableSlot.objects.filter(user=user)]
        payload = render_xlsx({'title': '错题与学习数据统计', 'sheets': [
            {'name': '错题明细', 'headers': ['课程', '题型', '题干', '知识点', '收录时间'], 'rows': detail},
            {'name': '薄弱知识点', 'headers': ['知识点', '错题次数'], 'rows': weak},
            {'name': '每周课表', 'headers': ['星期', '开始', '结束', '课程', '地点'], 'rows': timetable},
        ]})
        return payload, '智学纪要-错题学习统计.xlsx', '错题统计表已生成，含错题明细、薄弱知识点与课表三张表。'

    if kind == 'docx-report':
        notes = (Note.objects.filter(uploader=user, status=Note.Status.DONE)
                 .order_by('-created_at')[:40])
        data = {'wrongbook': _wrong_stats(user),
                'coverage': [{'course': n.course or '未分类', 'title': n.title} for n in notes],
                'qa_total': notes.count()}
        spec = _require(_llm_json(REPORT_PROMPT + json.dumps(data, ensure_ascii=False)))
        payload = render_docx(spec)
        return payload, '智学纪要-学习分析报告.docx', '学习分析报告已生成，基于你的错题分布与纪要覆盖数据。'

    if kind in ('docx-outline', 'pptx-report'):
        parts = []
        title_base = ''
        if note is not None:
            parts.append('【课堂纪要材料】\n' + _note_material(note))
            title_base = note.title
        if topic:
            parts.append(('【需求描述】\n' + topic) if note is not None else topic)
        if not parts:
            raise ValueError('请选择纪要或填写需求描述')
        prompt = (OUTLINE_PROMPT if kind == 'docx-outline' else PPTX_PROMPT) + '\n\n'.join(parts)
        spec = _require(_llm_json(prompt))
        if kind == 'docx-outline':
            spec.setdefault('title', f'{title_base or topic[:16]} · 复习提纲')
            payload = render_docx(spec)
            name = title_base or topic[:12] or '学习提纲'
            return payload, f'智学纪要-复习提纲-{name[:30]}.docx', f'复习提纲《{spec.get("title", name)}》已生成。'
        if not spec.get('slides'):
            raise ValueError('生成内容为空，请调整需求后重试')
        payload = render_pptx(spec)
        name = title_base or topic[:12] or '课堂汇报'
        return payload, f'智学纪要-汇报PPT-{name[:30]}.pptx', f'汇报 PPT《{spec.get("title", name)}》已生成（{len(spec["slides"])} 页）。'

    raise ValueError('不支持的导出类型')
