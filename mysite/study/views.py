"""学习中心接口：课表（含备份）、学习画像、AI 学习计划、AI 导出与问答文件下载。"""
import io
import json
from collections import Counter

from django.http import FileResponse
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from mysite import membership
from notes.models import Note
from qa.models import QaRecord

from .agent_planner import generate_plan
from .generator import generate_export_file
from .models import GeneratedFile, GridBackup, StudyPlan, TimetableGrid, TimetableSlot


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


class TimetableView(APIView):
    """自由表格课表：GET 取网格，PUT 整表保存（headers + rows 全量提交）。"""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        grid_obj = getattr(request.user, 'timetable_grid', None)
        grid = grid_obj.grid if grid_obj else {'headers': ['时间', '周一', '周二', '周三', '周四', '周五'],
                                               'rows': [['第1节', '', '', '', '', '']]}
        return Response({'grid': grid, 'updated_at': grid_obj.updated_at if grid_obj else None})

    def put(self, request):
        grid = request.data.get('grid')
        if not isinstance(grid, dict) or not isinstance(grid.get('headers'), list) or not isinstance(grid.get('rows'), list):
            return Response({'detail': 'grid 需包含 headers 与 rows 两个数组'}, status=400)
        headers = [str(h)[:30] for h in grid['headers']][:12]
        rows = [[str(cell)[:60] for cell in row[:len(headers)]] for row in grid['rows'][:60]]
        if len(rows) > 60 or not headers:
            return Response({'detail': '表格规模超限（≤60 行 × 12 列）'}, status=400)
        obj, _ = TimetableGrid.objects.update_or_create(user=request.user, defaults={'grid': {'headers': headers, 'rows': rows}})
        return Response({'grid': obj.grid, 'updated_at': obj.updated_at})


class TimetableImportView(APIView):
    """Excel 导入课表：上传 .xlsx，首个工作表解析为网格（首行为表头）。"""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        file = request.FILES.get('file')
        if file is None or not file.name.lower().endswith(('.xlsx', '.xlsm')):
            return Response({'detail': '请上传 .xlsx 文件'}, status=400)
        from openpyxl import load_workbook
        try:
            wb = load_workbook(file, read_only=True, data_only=True)
        except Exception:
            return Response({'detail': 'Excel 文件解析失败'}, status=400)
        ws = wb.worksheets[0]
        rows = []
        for row in ws.iter_rows(max_row=60, max_col=12, values_only=True):
            rows.append(['' if v is None else str(v)[:60] for v in row])
        wb.close()
        rows = [row for row in rows if any(cell for cell in row)]
        if not rows:
            return Response({'detail': '表格内容为空'}, status=400)
        grid = {'headers': rows[0], 'rows': rows[1:]}
        obj, _ = TimetableGrid.objects.update_or_create(user=request.user, defaults={'grid': grid})
        return Response({'grid': obj.grid, 'updated_at': obj.updated_at})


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
        from datetime import date as _date
        # 会员门禁：AI 学习规划是会员专属（管理员 / 会员不受限）
        gate = membership.planner_gate(request.user)
        if gate:
            return Response({'detail': gate}, status=403)
        note_id = request.data.get('note_id')
        if not note_id:
            return Response({'detail': '请先选择素材纪要'}, status=400)
        try:
            note = Note.objects.get(pk=note_id, uploader=request.user, status=Note.Status.DONE)
        except Note.DoesNotExist:
            return Response({'detail': '素材纪要不存在或未完成生成'}, status=400)
        try:
            start = _date.fromisoformat(str(request.data.get('start_date') or ''))
            end = _date.fromisoformat(str(request.data.get('end_date') or ''))
        except ValueError:
            return Response({'detail': '起止日期格式需为 YYYY-MM-DD'}, status=400)
        if end < start:
            return Response({'detail': '结束日期不能早于开始日期'}, status=400)
        span = (end - start).days + 1
        if span > 366:
            return Response({'detail': '计划时间范围最长 366 天'}, status=400)
        try:
            minutes = int(request.data.get('minutes_per_day', 90))
        except (TypeError, ValueError):
            return Response({'detail': '每天时长必须是分钟数'}, status=400)
        if not 15 <= minutes <= 1440:
            return Response({'detail': '每天时长需为 15~1440 分钟（最多 24 小时）'}, status=400)
        try:
            plan = generate_plan(request.user, note, start, end, minutes)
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
    生成核心在 study.generator.generate_export_file（问答内文件生成共用）。"""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        kind = request.data.get('kind', '')
        note_id = request.data.get('note_id') or None
        topic = str(request.data.get('topic') or '').strip()
        try:
            payload, filename, _summary = generate_export_file(
                request.user, kind, note_id=note_id, topic=topic)
        except ValueError as exc:
            return Response({'detail': str(exc)}, status=400)
        return FileResponse(io.BytesIO(payload), as_attachment=True, filename=filename)


class GeneratedFileDownloadView(APIView):
    """问答内 AI 生成文件的下载（鉴权 + 仅本人文件）。"""
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        gf = get_object_or_404(GeneratedFile, pk=pk, user=request.user)
        return FileResponse(io.BytesIO(bytes(gf.content)), as_attachment=True, filename=gf.filename)


def _grid_hash(grid: dict) -> str:
    import hashlib
    return hashlib.sha256(json.dumps(grid, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()


class GridBackupListCreateView(APIView):
    """课表备份：GET 列表；POST 备份当前课表（需命名；同内容重复备份返回 409 引导）。"""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        backups = GridBackup.objects.filter(user=request.user).order_by('-created_at')[:30]
        return Response([{'id': b.id, 'name': b.name,
                          'headers': b.grid.get('headers', []),
                          'row_count': len(b.grid.get('rows', [])),
                          'created_at': b.created_at} for b in backups])

    def post(self, request):
        name = str(request.data.get('name') or '').strip()[:60]
        if not name:
            return Response({'detail': '请给备份起个名字'}, status=400)
        overwrite_id = request.data.get('overwrite_id')
        grid_obj = getattr(request.user, 'timetable_grid', None)
        grid = grid_obj.grid if grid_obj else {'headers': [], 'rows': []}
        digest = _grid_hash(grid)
        same_content = GridBackup.objects.filter(user=request.user, content_hash=digest)
        if not overwrite_id:
            if same_content.filter(name=name).exists():
                return Response({'code': 'duplicate', 'detail': '该表格已经备份过了，无需重复备份'}, status=409)
            other = same_content.order_by('-created_at').first()
            if other:
                return Response({'code': 'rename_confirm', 'existing_id': other.pk,
                                 'existing_name': other.name,
                                 'detail': f'该表格此前已备份过（名为「{other.name}」）'}, status=409)
        if overwrite_id:
            target = get_object_or_404(GridBackup, pk=overwrite_id, user=request.user)
            target.name, target.grid, target.content_hash = name, grid, digest
            target.save()
            return Response({'id': target.id, 'name': target.name, 'overwritten': True})
        backup = GridBackup.objects.create(user=request.user, name=name, grid=grid, content_hash=digest)
        return Response({'id': backup.id, 'name': backup.name, 'created_at': backup.created_at}, status=201)


class GridBackupDetailView(APIView):
    """备份重命名 / 删除。"""
    permission_classes = [IsAuthenticated]

    def put(self, request, pk):
        backup = get_object_or_404(GridBackup, pk=pk, user=request.user)
        name = str(request.data.get('name') or '').strip()[:60]
        if not name:
            return Response({'detail': '名称不能为空'}, status=400)
        backup.name = name
        backup.save()
        return Response({'id': backup.id, 'name': backup.name})

    def delete(self, request, pk):
        backup = get_object_or_404(GridBackup, pk=pk, user=request.user)
        backup.delete()
        return Response(status=204)


class GridBackupUseView(APIView):
    """使用备份：覆盖当前课表网格。"""
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        backup = get_object_or_404(GridBackup, pk=pk, user=request.user)
        obj, _ = TimetableGrid.objects.update_or_create(user=request.user, defaults={'grid': backup.grid})
        return Response({'grid': obj.grid, 'updated_at': obj.updated_at})
