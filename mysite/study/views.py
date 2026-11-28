"""学习中心接口：课表 CRUD、学习画像聚合、AI 学习计划生成与查看。"""
from collections import Counter

from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from notes.models import Note
from quiz.models import WrongRecord
from qa.models import QaRecord

from .agent_planner import generate_plan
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
