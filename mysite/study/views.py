"""学习中心接口：课表 CRUD、学习画像聚合、AI 学习计划生成与查看、AI 导出（Word/PPT/Excel）。"""
import io
import json
from collections import Counter

from django.http import FileResponse
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from mysite import llm, rag
from notes.models import Note
from quiz.models import WrongRecord
from qa.models import QaRecord

from .agent_planner import generate_plan
from .exporters import render_docx, render_pptx, render_xlsx
from .models import StudyPlan, TimetableSlot


class TimetableSlotSerializer(serializers.ModelSerializer):
    class Meta:
        model = TimetableSlot
        fields = ['id', 'weekday', 'start_time', 'end_time', 'course', 'location']


class TimetableListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        slots = TimetableSlot.objects.filter(user=request.user)
        return Response(TimetableSlotSerializer(slots, many=True).data)

    def post(self, request):
        serializer = TimetableSlotSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save(user=request.user)
        return Response(serializer.data, status=201)


class TimetableSlotView(APIView):
    permission_classes = [IsAuthenticated]

    def delete(self, request, pk):
        slot = get_object_or_404(TimetableSlot, pk=pk, user=request.user)
        slot.delete()
        return Response(status=204)


def _wrong_stats(user):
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


class StudyProfileView(APIView):
    """学习画像：错题分布、薄弱知识点、纪要覆盖、问答活跃度。前端直接聚合展示。"""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        notes = (Note.objects.filter(uploader=user, status=Note.Status.DONE)
                 .order_by('-created_at')[:40])
        coverage = [{'course': note.course or '未分类', 'title': note.title} for note in notes]
        by_course: Counter = Counter(item['course'] for item in coverage)
        return Response({
            'wrongbook': _wrong_stats(user),
            'coverage': {'notes': coverage, 'by_course': dict(by_course.most_common(8))},
            'qa_total': QaRecord.objects.filter(user=user).count(),
            'timetable_slots': TimetableSlot.objects.filter(user=user).count(),
        })


class StudyPlanListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        plans = StudyPlan.objects.filter(user=request.user)[:10]
        return Response([{'id': plan.id, 'summary': plan.summary, 'days': plan.days,
                          'basis': plan.basis, 'created_at': plan.created_at}
                         for plan in plans])

    def post(self, request):
        try:
            days = int(request.data.get('days', 5))
            minutes = int(request.data.get('minutes_per_day', 90))
        except (TypeError, ValueError):
            return Response({'detail': '天数与每日时长必须是整数'}, status=400)
        if not 1 <= days <= 14 or not 15 <= minutes <= 480:
            return Response({'detail': '天数需 1~14，每日时长需 15~480 分钟'}, status=400)
        try:
            plan = generate_plan(request.user, days=days, minutes_per_day=minutes)
        except RuntimeError as exc:
            return Response({'detail': str(exc)}, status=503)
        created = StudyPlan.objects.create(user=request.user, summary=plan.get('summary', ''),
                                           days=plan.get('days', []), basis=plan.get('basis', {}))
        return Response({'id': created.id, 'summary': created.summary, 'days': created.days,
                         'basis': created.basis, 'created_at': created.created_at}, status=201)


class StudyPlanDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def delete(self, request, pk):
        plan = get_object_or_404(StudyPlan, pk=pk, user=request.user)
        plan.delete()
        return Response(status=204)


# ---------- AI 导出（Word 复习提纲 / PPT 汇报 / Excel 数据表） ----------

OUTLINE_PROMPT = '''你是学习资料编辑。依据给定课堂纪要材料，产出一份结构化复习提纲 Word 文档内容。
只输出 JSON：{"title":"文档标题","subtitle":"一句话副标题","sections":[{"heading":"章节标题",
"paragraphs":["段落"],"bullets":["要点"]}]}；3~6 个 sections；每段 1~3 条段落或 3~8 条要点；
内容必须来自材料，不得编造；文本中不要出现 Markdown 符号。'''

PPTX_PROMPT = '''你是课堂汇报设计师。依据给定课堂纪要材料，设计一份学生课堂汇报 PPT。
只输出 JSON：{"title":"PPT标题","subtitle":"一句话副标题","slides":[{"title":"页标题",
"bullets":["要点"],"note":"本页备注"}]}；8~10 页（系统自动生成封面，不要把封面算进去）；
每页 3~6 条要点，每条不超过 40 字；内容忠于材料，不得编造。'''

REPORT_PROMPT = '''你是学习分析师。依据给定学生的学习数据，产出一份学习分析报告 Word 文档内容。
只输出 JSON：{"title":"学习分析报告","subtitle":"一句话概要","sections":[{"heading":"章节标题",
"paragraphs":["段落"],"bullets":["要点"]}]}；必须包含「整体状况」「薄弱环节」「已覆盖内容」「改进建议」
四个部分；引用数据时使用给定真实数字；改进建议具体可执行。'''


def _note_material(note: Note) -> str:
    """纪要正文（主题 + 分块带出处），与问答桥接的取材口径一致；超长截断。"""
    text = '\n'.join([note.theme or '', *[f"[{c['ref']}] {c['text']}" for c in rag.chunk_note(note)]])
    return text[:12000]


def _llm_json(prompt: str):
    """json_mode 生成 + 一次重试：qwen-plus 长 JSON 实测 45~90s（60s 超时必炸），180s 起步。"""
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


class StudyExportView(APIView):
    """AI 导出：kind=docx-outline|pptx-report|docx-report|xlsx-wrongbook。
    前三种调用模型产出结构化 JSON 后渲染；xlsx 直接聚合真实数据渲染。"""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        kind = request.data.get('kind', '')
        note_id = request.data.get('note_id')

        if kind in ('docx-outline', 'pptx-report'):
            note = get_object_or_404(Note, pk=note_id, uploader=request.user, status=Note.Status.DONE)
            material = _note_material(note)
            prompt = (OUTLINE_PROMPT if kind == 'docx-outline' else PPTX_PROMPT) + material
            spec = _llm_json(prompt)
            if spec is None:
                return Response({'detail': '模型服务暂不可用或生成超时，请稍后再试'}, status=503)
            if kind == 'docx-outline':
                spec.setdefault('title', f'{note.title} · 复习提纲')
                payload, filename = render_docx(spec), f'智学纪要-复习提纲-{note.title[:30]}.docx'
            else:
                if not spec.get('slides'):
                    return Response({'detail': '生成内容为空，请重试'}, status=502)
                payload, filename = render_pptx(spec), f'智学纪要-汇报PPT-{note.title[:30]}.pptx'
            return FileResponse(io.BytesIO(payload), as_attachment=True, filename=filename)

        if kind == 'docx-report':
            stats = _wrong_stats(request.user)
            notes = (Note.objects.filter(uploader=request.user, status=Note.Status.DONE)
                     .order_by('-created_at')[:40])
            data = {'wrongbook': stats,
                    'coverage': [{'course': n.course or '未分类', 'title': n.title} for n in notes],
                    'qa_total': QaRecord.objects.filter(user=request.user).count()}
            spec = _llm_json(REPORT_PROMPT + json.dumps(data, ensure_ascii=False))
            if spec is None:
                return Response({'detail': '模型服务暂不可用或生成超时，请稍后再试'}, status=503)
            payload = render_docx(spec)
            return FileResponse(io.BytesIO(payload), as_attachment=True, filename='智学纪要-学习分析报告.docx')

        if kind == 'xlsx-wrongbook':
            rows = (WrongRecord.objects.filter(user=request.user).select_related('quiz')
                    .order_by('-created_at')[:300])
            detail = [[r.quiz.course or '未分类', r.quiz.get_type_display(), r.quiz.stem[:80],
                       r.quiz.knowledge, r.created_at.strftime('%m-%d %H:%M')] for r in rows]
            stats = _wrong_stats(request.user)
            weak = [[w['knowledge'], w['count']] for w in stats['weak_points']]
            timetable = [[dict(TimetableSlot.Weekday.choices)[s.weekday], s.start_time.strftime('%H:%M'),
                          s.end_time.strftime('%H:%M'), s.course, s.location]
                         for s in TimetableSlot.objects.filter(user=request.user)]
            spec = {'title': '错题与学习数据统计', 'sheets': [
                {'name': '错题明细', 'headers': ['课程', '题型', '题干', '知识点', '收录时间'], 'rows': detail},
                {'name': '薄弱知识点', 'headers': ['知识点', '错题次数'], 'rows': weak},
                {'name': '每周课表', 'headers': ['星期', '开始', '结束', '课程', '地点'], 'rows': timetable},
            ]}
            payload = render_xlsx(spec)
            return FileResponse(io.BytesIO(payload), as_attachment=True, filename='智学纪要-错题学习统计.xlsx')

        return Response({'detail': '不支持的导出类型'}, status=400)
