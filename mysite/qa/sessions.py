"""Database-backed conversation directory and authorized record persistence."""
import re
from uuid import uuid4
from django.db import transaction
from django.db.models import Count
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.generics import ListCreateAPIView, RetrieveUpdateDestroyAPIView
from rest_framework.permissions import IsAuthenticated
from mysite import llm, moderation
from .models import QaSession, QaRecord
from notes.models import Note, NoteChunk


def _enrich_retrieval_from_references(values: dict) -> dict:
    """agent 等链路的 done 帧不携带检索回执（retrieval 为空列表），但引用标注带有片段级线索：
    label 对应片段 ref（录音 mm:ss / 转写原文 / 讲义），detail 即片段正文。按这两条反查知识片段，
    补齐 retrieval 的 chunk_id——数据看板的高频知识点 / 热门追问词云依赖该字段聚合（2026-12-21）。
    retrieval 已有值（legacy 管线自带回执）时原样返回。"""
    if values.get('retrieval'):
        return values
    refs = values.get('references') or []
    note = values.get('note')
    if not refs or note is None:
        return values
    chunks = list(NoteChunk.objects.filter(note=note).only('id', 'ref', 'text'))
    if not chunks:
        return values
    slim = [(c.id, (c.ref or '').strip(), re.sub(r'\s+', '', c.text or '')) for c in chunks]
    hits: list[dict] = []
    seen: set[int] = set()
    for ref in refs:
        if not isinstance(ref, dict):
            continue
        label = str(ref.get('label') or ref.get('cite') or '').strip()
        detail = re.sub(r'\s+', '', str(ref.get('detail') or ''))
        matched = None
        for cid, cref, ctext in slim:
            if label and cref == label:
                matched = cid
                break
            if detail and len(detail) >= 20 and ctext and (ctext.startswith(detail[:30]) or detail[:30] in ctext):
                matched = cid
                break
        if matched is not None and matched not in seen:
            seen.add(matched)
            hits.append({'chunk_id': matched, 'ref': label})
    if hits:
        values['retrieval'] = hits
    return values

class SessionSerializer(serializers.ModelSerializer):
    question_count = serializers.IntegerField(read_only=True)
    class Meta:
        model = QaSession
        fields = ['ref', 'title', 'note', 'pinned', 'pinned_at', 'created_at', 'updated_at', 'question_count']
        read_only_fields = ['ref', 'pinned_at', 'created_at', 'updated_at']

    def validate_note(self, note):
        if note and (note.uploader_id != self.context['request'].user.pk or note.status != Note.Status.DONE):
            raise ValidationError('纪要不存在、无权访问或尚未处理完成')
        return note

    def update(self, instance, validated_data):
        # A conversation keeps its original classroom association.
        if 'note' in validated_data and validated_data['note'] != instance.note:
            raise ValidationError('不能更改已有对话关联的纪要')
        if 'pinned' in validated_data:
            validated_data['pinned_at'] = timezone.now() if validated_data['pinned'] else None
        return super().update(instance, validated_data)

class SessionListView(ListCreateAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = SessionSerializer
    def get_queryset(self):
        return QaSession.objects.filter(user=self.request.user, deleted=False).annotate(question_count=Count('records'))
    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

class SessionDetailView(RetrieveUpdateDestroyAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = SessionSerializer
    lookup_field = 'ref'
    def get_queryset(self):
        return QaSession.objects.filter(user=self.request.user, deleted=False).annotate(question_count=Count('records'))
    def perform_destroy(self, instance):
        with transaction.atomic():
            session = QaSession.objects.select_for_update().get(pk=instance.pk)
            session.deleted = True
            session.save(update_fields=['deleted', 'updated_at'])
            session.records.all().delete()


def prepare_session(user, data, resolved_note):
    ref = data.get('session_ref')
    if ref:
        # Compatibility: an older client may supply a previously unseen ref.
        existing = QaSession.objects.filter(ref=ref).first()
        if existing:
            if existing.user_id != user.pk:
                raise NotFound('对话不存在或无权访问')
            if data.get('note_id') is not None and data['note_id'] != existing.note_id:
                raise ValidationError('对话与纪要不匹配')
            if existing.deleted:
                # 已删除的会话再次提问（典型：课内对话删除后经 ?note= 直达重建）：
                # 原地复活而不是 404——删除语义是「清空这段对话」，不是「封禁这个入口」
                existing.deleted = False
                if existing.note_id is None and data.get('note_id') is not None and resolved_note is not None:
                    existing.note = resolved_note
                existing.save(update_fields=['deleted', 'note', 'updated_at'])
            return existing
    session, created = QaSession.objects.get_or_create(ref=ref or str(uuid4()), defaults={
        'user': user, 'note': resolved_note if data.get('note_id') else None,
        'title': data['question'][:24],
    })
    if session.user_id != user.pk or session.deleted:
        raise NotFound('对话不存在或无权访问')
    return session


def save_answer(session, **values):
    # Serialize with delete so an in-flight answer cannot resurrect a deleted conversation.
    # 检索回执补齐：agent 等链路 retrieval 为空时按引用标注反查知识片段（看板热点依赖）
    values = _enrich_retrieval_from_references(values)
    # 回答侧输出护栏：所有链路（普通/流式/agent/文档附件/图片）的答案落库前在此统一
    # 过 sanitize_answer——隐私格式脱敏 + 违规词整答拒绝；正则零延迟，异常 fail-open。
    values['answer'] = moderation.sanitize_answer(str(values.get('answer') or ''))
    followups = values.get('followups')
    if isinstance(followups, list):
        values['followups'] = [moderation.sanitize_answer(str(x)) for x in followups]
    # 跨对话记忆：问题向量化（同 NoteChunk.embedding 口径）。失败不阻断落库，
    # 记录只是不可被后续跨会话召回；llm 不可用时同样静默跳过。
    question_text = str(values.get('question') or '').strip()
    if question_text and not values.get('question_vec'):
        try:
            vec = llm.embed([question_text[:200]])
            if vec and vec[0]:
                values['question_vec'] = vec[0]
        except Exception:
            pass
    with transaction.atomic():
        current = QaSession.objects.select_for_update().get(pk=session.pk)
        if current.deleted:
            raise NotFound('对话已删除')
        record = QaRecord.objects.create(session=current, session_ref=current.ref, **values)
        current.save(update_fields=['updated_at'])
        return record
