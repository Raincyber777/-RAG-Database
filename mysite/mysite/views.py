"""
平台 / 个人数据速览接口（工作台与数据看板用），按角色返回不同口径：
- 普通用户：自己的纪要 / 问答 / 练习 / 错题数量 + 数据看板图表聚合（charts）
- 管理员·超管：平台用户数 / 纪要数 / 问答数 / 待处理反馈数
"""
import re
from datetime import timedelta

from django.db.models import Count
from django.db.models.functions import TruncDate
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import User
from feedback.models import Feedback
from notes.models import Note, NoteChunk
from qa.models import QaRecord
from quiz.models import QuizItem, WrongRecord


_HOT_MD_RE = re.compile(r'\[[^\]]*\]|[#*`>]+|(?<!\d)\d{1,2}[.、)]\s*')
_HOT_SPLIT_RE = re.compile(r'[。！？；，,、：\n（）()]')


def _hot_label(text: str, limit: int) -> str:
    """片段文本 → 看板热点标签。剥掉 markdown/画面标记/序号等装饰后，按句读切出
    「完整短语」再选词——宁可标签更短，也绝不把半句话截在词中间（看板词云要求显示完整）。"""
    t = re.sub(r'\s+', ' ', _HOT_MD_RE.sub('', text or '')).strip()
    t = re.sub(r'^(?:【[^】]*】\s*)+', '', t)  # 剥掉正文开头的引用来源标记（如【文件：xx.png】），否则截短后标签只剩'【文件'
    if not t:
        return '知识点'
    head, sep, _rest = t.partition('：')  # 定义类片段：术语半边本身就是完整标签
    if sep and 1 < len(head.strip()) <= limit:
        return head.strip()
    phrases = [p.strip() for p in _HOT_SPLIT_RE.split(t) if p.strip()]
    fits = [p for p in phrases if 1 < len(p) <= limit]
    if fits:
        return fits[0]  # 按原文顺序取第一个放得下的完整短语
    if not phrases:
        return '知识点'
    # 兜底：limit 内没有任何句读的连续长串，只能在标点处收口，实在没有才硬截
    longest = max(phrases, key=len)
    for i in range(min(len(longest), limit), 1, -1):
        if longest[i - 1] in '—·- ':
            return longest[:i].strip() or '知识点'
    return longest[:limit].strip() or '知识点'


def _retrieval_ranked(qs, label_limit: int = 18) -> list[tuple[str, int]]:
    """问答记录 retrieval 命中的知识片段计数（个人 / 平台看板热点共用）：
    同一片段被命中一次计一次，片段文本截短做标签、同标签合并，按命中次数降序。"""
    hits: dict[int, int] = {}
    for (retrieval,) in qs.values_list('retrieval'):
        for item in retrieval or []:
            cid = (item or {}).get('chunk_id')
            if isinstance(cid, int):
                hits[cid] = hits.get(cid, 0) + 1
    merged: dict[str, int] = {}
    if hits:
        texts = dict(NoteChunk.objects.filter(pk__in=list(hits)).values_list('id', 'text'))
        for cid, c in hits.items():
            label = _hot_label(texts.get(cid, ''), label_limit)
            merged[label] = merged.get(label, 0) + c
    return sorted(merged.items(), key=lambda kv: -kv[1])


class StatsSummaryView(APIView):
    """GET /api/stats/summary/ —— 数据速览（默认：管理员=平台口径；?scope=personal 强制个人口径）"""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        # 用户端数据看板展示的是「本人学习数据」，与角色无关：管理员访问自己的看板
        # 也带 ?scope=personal（不传参维持平台口径，管理端速览不受影响）
        if user.is_admin_role and request.query_params.get('scope') != 'personal':
            return Response({
                'scope': 'platform',
                'users': user.__class__.objects.filter(role='user').count(),
                'notes': Note.objects.count(),
                'qa_records': QaRecord.objects.count(),
                'pending_feedbacks': Feedback.objects.filter(status=Feedback.Status.PENDING).count(),
                'quiz_items': QuizItem.objects.count(),
            })
        return Response({
            'scope': 'personal',
            'notes': Note.objects.filter(uploader=user).count(),
            'qa_records': QaRecord.objects.filter(user=user).count(),
            'quiz_items': QuizItem.objects.filter(uploader=user).count(),
            'wrong_records': WrongRecord.objects.filter(user=user).count(),
            'charts': _personal_charts(user),
        })


def _personal_charts(user) -> dict:
    """个人数据看板的四张图聚合（全部实时计算）：
    - daily：近 14 天本人追问量按天计数（缺的日子补 0）
    - materials：本人纪要材料类型分布（doc 与未知类型并入「其他」）
    - top_points / cloud：本人问答记录 retrieval 里命中的知识片段计数
      （片段文本截短做标签；同标签合并计数；top_points 取 Top10，cloud 取 Top16）
    - trend_delta：近 7 日对比前 7 日的百分比变化，无基线（前 7 日全为 0）时为 None
    """
    today = timezone.localdate()

    per_day = dict(
        QaRecord.objects.filter(user=user, created_at__date__gte=today - timedelta(days=13))
        .annotate(day=TruncDate('created_at')).values_list('day')
        .annotate(c=Count('id')).values_list('day', 'c')
    )
    daily = [{'date': (today - timedelta(days=o)).strftime('%m-%d'),
              'count': per_day.get(today - timedelta(days=o), 0)} for o in range(13, -1, -1)]
    last7 = sum(d['count'] for d in daily[7:])
    prev7 = sum(d['count'] for d in daily[:7])
    trend_delta = round((last7 - prev7) / prev7 * 100) if prev7 else None

    mat_names = {'audio': '音频', 'video': '视频', 'image': '图片', 'ppt': 'PPT', 'doc': '文档'}
    mat_counts = {'音频': 0, '视频': 0, '图片': 0, 'PPT': 0, '文档': 0, '其他': 0}
    for (stype,) in Note.objects.filter(uploader=user).values_list('source_type'):
        mat_counts[mat_names.get(stype or '', '其他')] += 1
    materials = [{'name': k, 'value': v} for k, v in mat_counts.items()]

    ranked = _retrieval_ranked(QaRecord.objects.filter(user=user))

    return {
        'daily': daily,
        'materials': materials,
        'top_points': [{'label': k, 'count': v} for k, v in ranked[:10]],
        'cloud': [{'text': k, 'count': v} for k, v in ranked[:16]],
        'trend_delta': trend_delta,
    }


class DashboardFeedView(APIView):
    """GET /api/stats/dashboard/ —— 管理端数据看板聚合（仅管理员）
    近 7 日问答量按天聚合 + 最新动态（纪要完成 / 提问 / 注册 / 反馈合并取最新）
    + 热门知识点（问答命中片段聚合）+ 7 日增量。
    """

    permission_classes = [IsAuthenticated]
    EVENT_PER_KIND = 20  # 每类各取最新若干，合并后再取全局最新，防某类刷屏挤掉其他类

    def get(self, request):
        if not request.user.is_admin_role:
            return Response({'detail': '仅管理员可查看平台看板数据。'}, status=403)

        today = timezone.localdate()
        days = [today - timedelta(offset) for offset in range(6, -1, -1)]
        week_start = days[0]
        weekly = [
            {'day': d.strftime('%m-%d'), 'count': QaRecord.objects.filter(created_at__date=d).count()}
            for d in days
        ]

        events: list[tuple] = []
        for n in Note.objects.filter(status=Note.Status.DONE).select_related('uploader')[:self.EVENT_PER_KIND]:
            events.append((n.updated_at, f'「{n.title}」纪要生成完成（上传者：{n.uploader.username}）'))
        for r in QaRecord.objects.select_related('user', 'note')[:self.EVENT_PER_KIND]:
            if r.note_id:
                events.append((r.created_at, f'用户「{r.user.username}」围绕「{r.note.title}」提问'))
            else:
                events.append((r.created_at, f'用户「{r.user.username}」发起自由问答'))
        for u in User.objects.order_by('-created_at')[:self.EVENT_PER_KIND]:
            events.append((u.created_at, f'新用户「{u.username}」完成注册'))
        for f in Feedback.objects.select_related('user')[:self.EVENT_PER_KIND]:
            events.append((f.created_at, f'用户「{f.user.username}」提交反馈：{f.title}'))
        events.sort(key=lambda e: e[0], reverse=True)

        def fmt(dt) -> str:
            return timezone.localtime(dt).strftime('%m-%d %H:%M')

        return Response({
            'weekly': weekly,
            'events': [{'time': fmt(dt), 'text': text} for dt, text in events[:12]],
            # 热门知识点：全平台问答命中的知识片段聚合（和个人看板词云同源），管理端词云展示
            'hot_terms': [{'text': k, 'count': v} for k, v in _retrieval_ranked(QaRecord.objects.all())[:16]],
            'counts': {
                'users_7d': User.objects.filter(role='user', created_at__date__gte=week_start).count(),
                'notes_7d': Note.objects.filter(
                    status=Note.Status.DONE, updated_at__date__gte=week_start,
                ).count(),
                'qa_7d': sum(w['count'] for w in weekly),
            },
        })
