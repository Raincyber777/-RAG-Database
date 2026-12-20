"""
课堂纪要接口：
- 用户端：我的纪要列表 / 详情 / 上传创建 / 删除 / 重新处理
- 管理端：全部纪要巡检列表
生成流水线：上传创建 / 重新处理后置为处理中（notes/services.start_processing），
由常驻 note_worker 进程领取执行（与 gunicorn 生命周期解耦，部署重启不再打断生成），
按材料类型抽取（ASR 转写 / 视觉识别 / 文本直读）→ LLM 生成 → 向量化入库；
接口立即返回 processing 状态，前端轮询详情直至 done / failed。
"""
from datetime import timedelta

import logging

from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.generics import ListAPIView, ListCreateAPIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from mysite import membership
from mysite.utils import IsAdminRole, ensure_not_demo

from .models import Note
from .serializers import NoteCreateSerializer, NoteSerializer
from .services import (
    MAX_ATTEMPTS, STALE_PROCESSING_MINUTES, fail_stale_processing, stale_fail_reason, start_processing,
)

log = logging.getLogger('notes.views')


class NoteListCreateView(ListCreateAPIView):
    """GET /api/notes/ —— 我的纪要（?course=&search=）；POST —— 上传创建"""

    serializer_class = NoteSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        fail_stale_processing()   # 读取路径兜底：自动重试已耗尽且心跳停滞的处理态纪要翻转成失败
        qs = Note.objects.filter(uploader=self.request.user)
        course = self.request.query_params.get('course')
        if course:
            qs = qs.filter(course=course)
        keyword = (self.request.query_params.get('search') or '').strip()
        if keyword:
            qs = qs.filter(title__icontains=keyword)
        return qs

    def perform_create(self, serializer):
        note = serializer.save(uploader=self.request.user)
        start_processing(note)  # 置为处理中，流水线由常驻 note_worker 领取执行，接口先返回 processing

    def create(self, request, *args, **kwargs):
        serializer = NoteCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # 会员/配额门禁：免费档月度纪要配额 + 视频纪要会员专属（管理员 / 会员不受限）
        source = serializer.validated_data.get('source')
        ext = (source.name or '').rsplit('.', 1)[-1].lower() if source else ''
        gate = membership.notes_gate(request.user, is_video=ext in NoteCreateSerializer.VIDEO_EXT)
        if gate:
            return Response({'detail': gate}, status=status.HTTP_403_FORBIDDEN)
        # 覆盖重新生成：同名旧纪要（本人，validate_title 已放行）先删除——问答 / 练习 / 知识片段随外键级联清除，
        # 新纪要沿用原命名，表现为“在原记录上重新生成”
        if (request.data.get('replace') in (True, 'true', 'True', 1, '1')):
            old = Note.objects.filter(uploader=request.user, title=(serializer.validated_data.get('title') or '').strip()).first()
            if old:
                if old.source:
                    old.source.delete(save=False)
                old.delete()
        self.perform_create(serializer)
        return Response(NoteSerializer(serializer.instance).data, status=status.HTTP_201_CREATED)


class NoteDetailView(APIView):
    """GET /api/notes/{id}/ —— 详情；DELETE —— 删除（本人或管理员）"""

    permission_classes = [IsAuthenticated]

    def _get(self, request, pk) -> Note:
        note = get_object_or_404(Note, pk=pk)
        # 工作台轮询的详情接口同样做兜底自愈：重试已耗尽且心跳停滞时让轮询尽快收敛到失败态
        # （次数未耗尽的由 note_worker 自动重试，不在读取路径翻失败）
        if (note.status == Note.Status.PROCESSING
                and note.attempts >= MAX_ATTEMPTS
                and timezone.now() - note.updated_at > timedelta(minutes=STALE_PROCESSING_MINUTES)):
            note.status = Note.Status.FAILED
            note.fail_reason = stale_fail_reason(note.last_phase)
            note.save(update_fields=['status', 'fail_reason', 'updated_at'])
        if note.uploader_id != request.user.pk and not request.user.is_admin_role:
            self.permission_denied(request, message='无权访问该纪要')
        return note

    def get(self, request, pk):
        return Response(NoteSerializer(self._get(request, pk)).data)

    def delete(self, request, pk):
        # 不再调 ensure_not_demo：_get 已强制“本人或管理员”，演示账号删除自己上传的纪要
        # 属于完整功能体验（评审演示也要演示删除）；他人数据本就 403，预置数据不受影响
        note = self._get(request, pk)
        if note.source:
            note.source.delete(save=False)
        note.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class NoteReprocessView(APIView):
    """POST /api/notes/{id}/reprocess/ —— 重新处理（后台重新跑流水线）"""

    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        note = get_object_or_404(Note, pk=pk)
        if note.uploader_id != request.user.pk and not request.user.is_admin_role:
            return Response({'detail': '无权操作该纪要'}, status=status.HTTP_403_FORBIDDEN)
        start_processing(note)
        return Response(NoteSerializer(note).data)


class NoteCancelView(APIView):
    """POST /api/notes/{id}/cancel/ —— 取消仍在处理中的纪要（前端停止生成时调用）。
    流水线 worker 串行执行：不取消的话，用户中断后重新生成会把整轮新任务排在旧任务后面，
    表现为长时间卡在处理中。已在执行中的阶段跑完当前阶段即在边界放弃，不再落库。"""

    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        note = get_object_or_404(Note, pk=pk)
        if note.uploader_id != request.user.pk and not request.user.is_admin_role:
            return Response({'detail': '无权操作该纪要'}, status=status.HTTP_403_FORBIDDEN)
        if note.status == Note.Status.PROCESSING:
            note.status = Note.Status.FAILED
            note.fail_reason = '已手动停止生成；材料无误可点击重新处理。'
            note.save(update_fields=['status', 'fail_reason', 'updated_at'])
            log.info('纪要被用户停止生成 note=%s', note.pk)
        return Response(NoteSerializer(note).data)


class CourseRenameView(APIView):
    """POST /api/notes/course-rename/ —— 课程重命名（body: {from, to}，改到已有课程即合并）"""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        old = (request.data.get('from') or '').strip()
        new = (request.data.get('to') or '').strip()
        if not old or not new:
            return Response({'detail': '请提供原课程名与新课程名'}, status=status.HTTP_400_BAD_REQUEST)
        if old == new:
            return Response({'detail': '新名称与原名称相同'}, status=status.HTTP_400_BAD_REQUEST)
        updated = Note.objects.filter(uploader=request.user, course=old).update(course=new)
        return Response({'course': new, 'updated': updated})


class CourseDeleteView(APIView):
    """POST /api/notes/course-delete/ —— 删除课程及其名下全部纪要（body: {course}）"""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        # 删除的是 request.user 名下的课程与纪要（下方 filter 已限定 uploader=self），
        # 演示账号删除自己的数据不设闸门（同 NoteDetailView.delete）
        course = (request.data.get('course') or '').strip()
        if not course:
            return Response({'detail': '请提供课程名'}, status=status.HTTP_400_BAD_REQUEST)
        notes = Note.objects.filter(uploader=request.user, course=course)
        for n in notes:
            if n.source:
                n.source.delete(save=False)
        deleted = notes.count()
        notes.delete()  # 问答 / 练习 / 错题随外键级联删除
        return Response({'course': course, 'deleted': deleted})


class AdminNoteListView(ListAPIView):
    """GET /api/admin/notes/ —— 全部纪要巡检（?course=&search=）"""

    queryset = Note.objects.select_related('uploader')
    serializer_class = NoteSerializer
    permission_classes = [IsAuthenticated, IsAdminRole]

    def get_queryset(self):
        qs = super().get_queryset()
        course = self.request.query_params.get('course')
        if course:
            qs = qs.filter(course=course)
        keyword = (self.request.query_params.get('search') or '').strip()
        if keyword:
            qs = qs.filter(title__icontains=keyword)
        return qs


class AdminNoteBatchDeleteView(APIView):
    """POST /api/admin/notes/batch_delete/ —— 批量删除课堂纪要（body: {ids: [...]}）
    纪要名下的片段、问答记录（含反馈流水）、自创题与错题随外键级联一并清除；
    返回实际删除条数。"""

    permission_classes = [IsAuthenticated, IsAdminRole]

    def post(self, request):
        # 管理员批量删除：IsAdminRole 已限定身份（演示 student 本就不可达），不再叠加演示闸门
        ids = request.data.get('ids')
        if not isinstance(ids, list) or not ids:
            return Response({'detail': '请先勾选要删除的纪要'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            id_list = [int(x) for x in ids]
        except (TypeError, ValueError):
            return Response({'detail': '记录标识有误'}, status=status.HTTP_400_BAD_REQUEST)
        qs = Note.objects.filter(pk__in=id_list)
        deleted = qs.count()
        for note in qs:  # 源文件是媒体磁盘文件，不随 CASCADE 清理，需先删
            if note.source:
                note.source.delete(save=False)
        qs.delete()
        return Response({'detail': f'已删除 {deleted} 条纪要', 'deleted': deleted})
