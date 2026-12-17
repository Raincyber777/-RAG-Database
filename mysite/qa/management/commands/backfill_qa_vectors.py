"""回填 QaRecord.question_vec：为存量问答记录补问题向量，启用跨会话相关历史召回。

用法：python manage.py backfill_qa_vectors [--batch 200]
分批（EMBED_BATCH=10 条/次）调用百炼 embeddings；单条失败跳过不中断；
moderation 非空（拦截/引导）与空问题的记录不向量化；重复执行只补缺失的。
"""
from django.core.management.base import BaseCommand

from mysite import llm
from qa.models import QaRecord


class Command(BaseCommand):
    help = '为存量问答记录补问题向量（跨会话相关历史召回用），重复执行只补缺失的'

    def add_arguments(self, parser):
        parser.add_argument('--batch', type=int, default=200, help='每轮处理的记录数')

    def handle(self, *args, **options):
        batch_size = max(1, min(options['batch'], 1000))
        if not llm.available():
            self.stderr.write('llm 不可用（未配置 DASHSCOPE_API_KEY？），中止')
            return
        total_done = 0
        while True:
            rows = list(
                QaRecord.objects.filter(question_vec=[])
                .exclude(question='')
                .order_by('id').values('id', 'question')[:batch_size]
            )
            if not rows:
                break
            questions = [r['question'][:200] for r in rows]
            vecs = llm.embed(questions)
            if not vecs:
                self.stderr.write('embed 返回空，中止（避免死循环）')
                return
            for r, vec in zip(rows, vecs):
                if not vec:
                    continue
                QaRecord.objects.filter(id=r['id']).update(question_vec=vec)
                total_done += 1
            self.stdout.write(f'已向量化 {total_done} 条…')
        self.stdout.write(self.style.SUCCESS(f'完成：共向量化 {total_done} 条记录'))
