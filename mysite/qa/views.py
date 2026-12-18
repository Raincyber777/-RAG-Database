"""
问答接口：
- 用户端：提问（一次性 / SSE 流式，返回答案 + 引用来源 + 追问）/ 历史记录 / 点赞 / 反馈埋点
- 安全门禁：敏感内容审核（拦截 / 政治引导）+ 健康档案提取与禁忌阻断（mysite/moderation.py）
- 数据进化：召回片段落库、反馈升降片段权重、知识库缺口聚合、训练样本池（强审核）
- 管理端：全部问答记录巡检 / 训练样本审核与导出
"""
import hashlib
import json
import re
from contextlib import closing

from django.db.models import F, Q
from django.db.models.functions import Greatest, Least
from django.http import HttpResponse, StreamingHttpResponse
from django.utils import timezone
from rest_framework import status
from rest_framework.generics import ListAPIView
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from mysite.utils import IsAdminRole, ensure_not_demo
from mysite import llm, moderation, rag
from mysite import membership
from notes.models import Note, NoteChunk
from safety.masking import mask_contact, mask_health_detail
from safety.models import HealthProfile, SensitiveAuditLog

from .models import KnowledgeGap, QaFeedback, QaRecord
from .serializers import AskSerializer, QaRecordSerializer
from . import agent_bridge
from .sessions import prepare_session, save_answer
from .images import prepare_images, image_events
from .documents import extract_doc_text, doc_events


def _score(question: str, text: str) -> int:
    """演示检索打分：问题与片段的 2-gram 重合数。TODO: 替换为向量相似度召回。"""
    q = ''.join(ch for ch in question if ch.isalnum())
    if len(q) < 2:
        return 0
    grams = {q[i:i + 2] for i in range(len(q) - 1)}
    return sum(1 for i in range(len(text) - 1) if text[i:i + 2] in grams)


def demo_answer(note: Note, question: str) -> tuple[str, list[dict]]:
    """
    演示版检索问答：按 2-gram 重合度取 Top3 片段拼装答案与引用来源。
    作为 RAG（mysite/rag.answer_note）失败时的降级路径，保证问答闭环不依赖外网。
    """
    chunks = rag.chunk_note(note)
    top = sorted(chunks, key=lambda c: _score(question, c['text']), reverse=True)[:3]
    top = [c for c in top if _score(question, c['text']) > 0] or chunks[:1]
    refs = [{'label': f'{note.title}', 'time': '', 'detail': c['ref']} for c in top]
    body = '\n'.join(f'· {c["text"]}' for c in top)
    answer = f'根据《{note.title}》的纪要内容：\n{body}\n\n以上内容可在「引用来源」中核对原文（演示检索）。'
    return answer, refs


# ---------- 安全门禁与进化辅助 ----------

def _audit(user, kind: str, action: str, question: str, detail: list | None = None):
    """敏感事件入审计日志：内容与词条一律先脱敏（避免明文留存）。"""
    try:
        SensitiveAuditLog.objects.create(
            user=user, kind=kind, action=action,
            question=mask_contact(question)[:500],
            detail=detail or [],
        )
    except Exception:
        pass  # 审计失败不影响问答主链路


# 寒暄/闲聊快判（零成本正则）：这类消息进 agent 只会因「每句必须带引用」的证据校验
# 反复打回，烧完 8 轮模型预算后以「轮次上限」替换掉已经流出的回答。
CHITCHAT_RE = re.compile(
    r'你好|您好|哈喽|哈罗|嗨|[Hh]i|hello|hey|在吗|在不在|早上好|中午好|下午好|晚上好|晚安'
    r'|你是谁|你叫什么|机器人|人工智能|你是ai|你是吗'
    r'|笑话|开玩笑|逗我|聊聊天|陪我聊|聊天吗|说句话'
    r'|谢谢|多谢|辛苦了|麻烦了|再见|拜拜|测试|test|ping'
)

# 「问助手自己/产品功能」的元问题：课程笔记里永远找不到可引用的证据，
# 进 agent 只会烧光轮次预算后报错，同样路由 legacy 通用问答。
META_RE = re.compile(
    r'上下文(?:长度|能力|窗口|限制)|几轮|多少轮|多轮对话'
    r'|外[部来](?:知识|资料)|联网|实时搜索|上网搜'
    r'|你的(?:名字|功能|能力|作者|开发者|模型|版本)'
    r'|(?:能|可以|支持|会)(?:帮我)?(?:上传|生成|识别|解析|导出|下载)'
    r'|(?:生成|制作)(?:学习)?纪要|纪要功能'
    r'|^如何上传|^怎么上传'
)

GREETING_PREFIX_RE = re.compile(
    r'^(?:你好|您好|哈喽|哈罗|嗨|[Hh]i|hello|hey)[，,。.~！!？?\s]+'
)


def is_chitchat(question: str) -> bool:
    """寒暄快判（仅 ≤16 字短句）：问候语带正题前缀时（如「你好，索引怎么建」）
    先剥前缀再判，避免把正经课程问题误当闲聊。"""
    text = (question or '').strip()
    if not text or len(text) > 16:
        return False
    stripped = GREETING_PREFIX_RE.sub('', text)
    if stripped != text:
        return not stripped.strip() or bool(CHITCHAT_RE.search(stripped))
    return bool(CHITCHAT_RE.search(text))


def is_meta_question(question: str) -> bool:
    text = (question or '').strip()
    return bool(text) and len(text) <= 16 and bool(META_RE.search(text))


# 「问助手自己/产品功能」的固定介绍文案：这类问题走外检会「查无依据」，直接给产品能力介绍
META_INTRO = (
    '当然可以！我是智学纪要的课堂助教，可以：\n'
    '1. 基于你上传的课堂纪要回答课程问题，回答会标注来源；\n'
    '2. 联网检索外部资料，补充课内没有的内容（外部结论会注明「补充自外部知识」）；\n'
    '3. 生成学习纪要、出练习题，还支持图片提问。\n'
    '把课堂材料上传到「课堂纪要」后体验最完整，有什么想问的尽管来～'
)

# ---------- 系统使用手册：使用类问题（怎么导出/在哪备份/支持什么格式）以本手册为据作答 ----------
USAGE_MANUAL = (
    '【智学纪要 使用手册（供回答系统使用类问题）】\n'
    '1. 课堂纪要（工作台）：上传五类材料——音频（mp3/wav/m4a 等）、视频（mp4 等，抽取音轨转写）、'
    '图片（板书/PPT 拍照，视觉识别）、PPT（pdf/pptx）、文档（pdf/docx/txt/md/xlsx/csv/zip）；'
    '支持批量上传与 zip 压缩包；单视频建议 ≤20 分钟（过长先抽音轨）。上传后 Agent 流水线自动：'
    '抽取 → 关键帧 → 图片理解 → 语音转写 → 融合生成结构化纪要（主题/知识点/术语/重点，带录音时间戳）。\n'
    '2. 智能问答：左侧会话列表可新增/置顶/重命名/删除对话；课内提问绑定纪要（回答带 [编号] 引用，'
    '点开可看片段与录音时间点）；不绑纪要为自由对话（跨纪要感知+联网补充，外部结论注明来源）；'
    '支持图片/文档附件提问、语音输入、消息引用、回滚（rewind）、点赞/点踩/复制反馈、重新生成；'
    '回答里可直接让 AI 生成文件（如「帮我生成一份 XX 的汇报 PPT」），气泡内出现下载卡片。\n'
    '3. 悬浮球快问：任意页面右下角悬浮球，与智能问答 100% 同步（同一份会话与消息）；'
    '球体可拖拽，贴近屏幕边缘自动收纳（露出 3/4），点击露出的部分展开。\n'
    '4. 自创题练习：选课程/题型/数量出题（单选/多选/不定项/判断/填空/简答），每题带出处；'
    '答错自动进错题本，可重练与移出。\n'
    '5. 学习中心：课程表支持自由表格编辑、Excel 导入（导入即覆盖，可先备份）、命名备份与恢复；'
    '「生成计划」选一份纪要做素材 + 起止日期 + 每天时长（≤24 小时），AI 按时间范围均匀分布学习内容，'
    '长跨度自动按周分阶段；生成可中断，刷新页面不打断后台生成；已生成计划在「学习计划」中查看、打卡、删除。\n'
    '6. AI 导出：学习中心「AI 生成」或问答对话中可生成文件——汇报 PPT、复习提纲 Word、学习分析报告、'
    '错题统计 Excel，生成后自动下载。\n'
    '7. 数据看板：问答趋势、课程分布（可搜索/翻页）、热门知识点、实时动态。\n'
    '8. 已知限制：老版 .ppt/.doc/.xls 不支持（请另存为新格式）；音视频直接上传到「智能问答」不支持'
    '（请先到「课堂纪要」转写）；删除类操作有二次确认；反馈可带截图。'
)

USAGE_QA_RE = re.compile(
    r'(怎么|如何|在哪|能不能|可以|支持|会不会|能不|要怎么|怎样)(?:[^？?]{0,24})?'
    r'(上传|导入|导出|下载|备份|恢复|删除|重命名|生成|创建|使用|操作|找|打开|切换|取消|中断|保存|编辑)'
)

def _is_usage_question(question: str) -> bool:
    """使用类问题：问系统功能怎么用/在哪/能不能（区别于课程知识问题）。
    特性名词命中 + 疑问词（怎么/如何/在哪…）即可，不苛求动作动词（「怎么用」没有动作词）。"""
    text = (question or '').strip()
    if not text or len(text) > 60:
        return False
    nouns = ('悬浮球', '学习中心', '课程表', '错题本', '学习计划', '备份', '导入', '导出',
             '生成 PPT', '生成PPT', '汇报 PPT', '提纲', '纪要怎么', '怎么上传', '怎么用', '错题统计')
    interrog = ('怎么', '如何', '在哪', '能不能', '可以', '支持', '会不会', '咋')
    hits = sum(1 for kw in nouns if kw in text)
    return hits >= 1 and any(w in text for w in interrog)


def _answer_usage_question(user, question: str) -> str | None:
    """以使用手册为据回答使用类问题；模型不可用时回退 None（调用方降级到固定介绍）。"""
    if not llm.available():
        return None
    return llm.chat([
        {'role': 'system', 'content':
            '你是「智学纪要」的产品使用助手。只依据给定使用手册回答系统功能与操作问题，'
            '用中文分点简洁作答；手册未覆盖的功能如实说明暂不支持，不编造。'},
        {'role': 'user', 'content': USAGE_MANUAL + '\n\n【用户问题】' + question},
    ], json_mode=False, temperature=0.4, timeout=60)


# 「我上传的东西」类问题（我上传了…/我的纪要…）：系统里查得到真实记录，
# 不能落进通用联网问答让模型凭空答「无法查看」。命中即用纪要数据作答。
UPLOAD_QA_RE = re.compile(r'我(?:上传|传了|导入了|上传过)|我的(?:纪要|笔记|文件|材料|音频|视频|课件)')


_FILEGEN_PATTERNS = [
    ('pptx-report', re.compile(r'ppt|幻灯|幻灯片|演示文稿|汇报片|slides', re.I)),
    ('xlsx-wrongbook', re.compile(r'错题统计|错题.{0,4}(excel|表格)|错题导出', re.I)),
    ('docx-report', re.compile(r'学习报告|学习分析报告|分析报告')),
    ('docx-outline', re.compile(r'(复习)?提纲|复习资料|复习文档|知识点(汇总|清单)')),
]
_FILEGEN_VERB = re.compile(r'生成|制作|做一|帮我做|帮我写|帮我出|写一|输出|导出|给我做|来一份|整理成|转成|变成')


def _filegen_kind(question: str):
    """识别「生成文件」意图：动词 + 文件类型词共现才接管；普通提问（如「PPT 第3页讲了什么」）不拦。"""
    q = question.strip()
    if len(q) > 100:
        return None
    for kind, pattern in _FILEGEN_PATTERNS:
        if pattern.search(q) and _FILEGEN_VERB.search(q):
            return kind
    return None


def is_upload_question(question: str) -> bool:
    """「我上传了…」类问题的路由级判定：命中即强制 legacy（用真实纪要记录作答）。"""
    return bool(UPLOAD_QA_RE.search((question or '').strip()))


def _answer_upload_question(user, question: str) -> tuple[str, list, list] | None:
    """用用户真实纪要回答「我上传了…」类问题；未命中返回 None 走原链路。"""
    if not UPLOAD_QA_RE.search(question or ''):
        return None
    total = Note.objects.filter(uploader=user).count()
    if not total:
        return ('目前还没有查到你的上传记录。把课堂材料上传到「课堂纪要」并生成纪要后，'
                '我就能基于它回答问题啦。'), [], []
    recent = list(Note.objects.filter(uploader=user).order_by('-created_at')[:5])
    lines = [f'查到啦！你在系统里目前共有 {total} 份纪要，最近上传的是：']
    for n in recent:
        state = '已完成' if n.status == Note.Status.DONE else (
            '生成中' if n.status == Note.Status.PROCESSING else '生成失败')
        lines.append(f'· 《{n.title}》（{n.course} · 录音 {n.duration or "时长未知"} · {state}）')
    lines.append('要针对某份纪要提问，在「智能问答」左侧选中它即可，我会引用其中的内容并标注录音时间点。')
    return '\n'.join(lines), [], []


def _session_history(user, session_ref: str, limit: int = 3) -> list[tuple[str, str]]:
    """本会话最近几轮 (问, 答)：通用链路回答时带入，承接式闲聊（「来吧」「继续」）
    才能接住上文——单看这类短句只会得到泛泛问候。当前这轮尚未入库，取到的全是前文。"""
    if not session_ref:
        return []
    prior = list(QaRecord.objects.filter(user=user, session_ref=session_ref)
                 .order_by('-created_at').values('question', 'answer')[:limit])
    return [(p['question'], p['answer'][:300]) for p in reversed(prior)]


def _related_history(user, question: str, exclude_ref: str, limit: int = 2) -> list[dict]:
    """跨会话相关历史：当前问题向量 vs 本人其他会话的问答记录问题向量（余弦，JSON 存储同
    NoteChunk.embedding 口径；量级几百条 Python 毫秒级，量大后平迁 pgvector）。
    只召回其他会话（同会话近几轮已单独注入）；阈值宁缺毋滥；任何异常 fail-open 返回 []。
    返回 [{'q','a','score'}]，已按相关度降序。"""
    try:
        if not QaRecord.objects.filter(user=user).exclude(question_vec=[]).exists():
            return []
        qvec = (llm.embed([question[:200]]) or [None])[0]
        if not qvec:
            return []
        rows = (QaRecord.objects.filter(user=user)
                .exclude(session__deleted=True)
                .exclude(session_ref=exclude_ref)
                .exclude(question_vec=[])
                .order_by('-created_at').values('question', 'answer', 'question_vec')[:400])
        scored = []
        for r in rows:
            vec = r['question_vec']
            if not vec or len(vec) != len(qvec):
                continue
            score = rag._cosine(qvec, vec)
            if score >= 0.55 and (r['answer'] or '').strip():
                scored.append((score, r))
        scored.sort(key=lambda t: t[0], reverse=True)
        return [{'q': r['question'][:160], 'a': r['answer'][:300], 'score': round(score, 3)}
                for score, r in scored[:limit]]
    except Exception:
        return []


def _rewrite_question(user, session_ref: str, question: str) -> tuple[str, bool]:
    """会话内追问改写：结合本会话最近两轮把「那第二种呢？」改写成独立完整的问题，
    检索与生成都用改写结果；同时判定是否为与学习无关的寒暄闲聊（供引擎路由，
    闲聊走 legacy 通用问答）。无历史 / 超时 / 失败一律回退 (原文, False)。"""
    if not session_ref:
        return '', False
    prior = list(QaRecord.objects.filter(user=user, session_ref=session_ref)
                 .order_by('-created_at').values('question', 'answer')[:2])
    if not prior:
        return '', False
    context = '\n'.join(f'问：{p["question"]}\n答（节选）：{p["answer"][:120]}' for p in reversed(prior))
    data = llm.chat_json(
        [{'role': 'system', 'content': (
            '根据最近的对话上下文，把学生这条新消息改写成一个不依赖上下文、独立完整的问题。'
            '消息本身已经完整时原样保留。同时判断这条消息是否「与课程学习无关」：'
            '寒暄闲聊（问候、玩笑、致谢告别、纯生活闲聊），或询问助手自身/产品功能而非课程'
            '内容（如能否引用外部资料、支持几轮对话、上下文多长、能否生成纪要、如何上传文档'
            '等），这两类都算 chitchat。只输出 JSON：'
            '{"question": "...", "chitchat": true|false}')},
         {'role': 'user', 'content': f'最近对话：\n{context}\n\n学生新消息：{question}'}],
        model=llm.MODEL_LITE, temperature=0.1, timeout=4,
    )
    if not isinstance(data, dict):
        return '', False
    rewritten = str(data.get('question') or '').strip()
    rewrite = rewritten[:500] if 2 <= len(rewritten) <= 300 else ''
    return rewrite, bool(data.get('chitchat'))


def _health_gate(user, question: str) -> tuple[bool, str]:
    """健康链路：词命中 → 提取建档；求建议且档案非空 → 禁忌比对，命中返回拦截文案。
    返回 (profile_updated, blocked_message)。"""
    profile_updated = False
    if not (moderation.health_hit(question) or moderation.health_advice_hit(question)):
        return False, ''
    profile, _ = HealthProfile.objects.get_or_create(user=user)
    if moderation.health_hit(question):
        extracted = moderation.extract_health(question)
        if extracted and profile.merge(extracted):
            profile.save()
            profile_updated = True
            _audit(user, 'health_extract', 'extract', question,
                   mask_health_detail([it for items in extracted.values() for it in items]))
    if moderation.health_advice_hit(question):
        items = profile.items()
        if items:
            conflicts = moderation.contraindication_conflict(question, items)
            if conflicts:
                _audit(user, 'health_block', 'block', question, mask_health_detail(conflicts))
                return profile_updated, moderation.health_block_message(conflicts)
    return profile_updated, ''


def _prepare_ask(user, data: dict) -> dict:
    """提问前置三步：内容审核 → 健康门禁 → 会话改写（含闲聊判定）。
    返回 {'reject': msg} / {'health_block': msg} / 正常 {'question', 'rewrite', 'chitchat', 'profile_updated'}。
    政治引导不在这里拦（作为正常回答流下发），由调用方按 moderate 结果处理。"""
    question = data['question']
    verdict = moderation.moderate(question)
    if verdict['verdict'] == 'block':
        _audit(user, 'blocked', 'block', question)
        return {'reject': verdict['message']}
    # 会员/配额门禁：普通用户月度免费额度（管理员 / 会员不受限），超额引导开通会员
    quota_msg = membership.qa_quota_gate(user)
    if quota_msg:
        _audit(user, 'quota', 'reject', question)
        return {'reject': quota_msg, 'quota': True}
    profile_updated, blocked = _health_gate(user, question)
    if blocked:
        return {'health_block': blocked, 'question': question, 'rewrite': '',
                'profile_updated': profile_updated, 'moderate': verdict}
    if data.get('images') or data.get('image_record_id') or data.get('documents'):
        rewrite, chitchat = '', False  # 附件提问不按闲聊路由，也不做会话改写（问题围绕附件本身）
        related = []
    else:
        rewrite, chitchat = _rewrite_question(user, data.get('session_ref', ''), question)
        # 跨会话相关历史召回（闲聊不需要；用改写后的问题匹配，指代已被消解）
        related = [] if chitchat else _related_history(user, rewrite or question, data.get('session_ref', ''))
    if not chitchat and is_chitchat(question):
        chitchat = True
    if not chitchat and is_meta_question(question):
        chitchat = True  # 元问题硬路由：flash 判定实测会漏（线上冒烟），正则为准
    return {
        'question': question,
        'moderate': verdict,
        'rewrite': rewrite,
        'profile_updated': profile_updated,
        'chitchat': chitchat,
        'related': related,
    }


def _upsert_gap(record: QaRecord):
    """知识库缺口聚合：无依据问题按规范化 key 聚合计数，供管理端补充材料。"""
    key = ''.join(record.question.split())[:50].lower()
    if not key:
        return
    gap = KnowledgeGap.objects.filter(key=key).first()
    if gap:
        gap.count = F('count') + 1
        gap.sample_record = record
        gap.status = KnowledgeGap.Status.OPEN if gap.status != KnowledgeGap.Status.RESOLVED else gap.status
        gap.save(update_fields=['count', 'sample_record', 'updated_at'])
    else:
        KnowledgeGap.objects.create(key=key, question=record.question[:200], sample_record=record)


def _evolve_weights(record: QaRecord, action: str, value: str):
    """反馈闭环：按消息反馈升降召回 top1 片段的权重（clamp 0.2~2.0）。
    点赞 / 复制 / 停留 ≥30s 上调；点踩 / 重新提问下调；点踩且无知识库引用 → 记知识库缺口。"""
    delta = {'like': 0.05, 'copy': 0.05, 'dislike': -0.10, 'reask': -0.05}.get(action, 0.0)
    if action == 'dwell':
        try:
            delta = 0.05 if float(value or 0) >= 30 else 0.0
        except ValueError:
            delta = 0.0
    top = next((e for e in (record.retrieval or []) if e.get('chunk_id')), None)
    if delta and top:
        NoteChunk.objects.filter(id=top['chunk_id']).update(
            weight=Least(Greatest(F('weight') + delta, rag.WEIGHT_MIN), rag.WEIGHT_MAX))
    if action == 'dislike' and not any(r.get('kind') == 'kb' for r in (record.references or [])):
        _upsert_gap(record)


class SuggestionsView(APIView):
    """GET /api/qa/suggestions/ —— 欢迎页个性化追问建议
    依据近期提问涉及的纪要生成；配置了 DASHSCOPE_API_KEY 时由轻量 LLM 生成，
    未配置 / 调用失败时降级为规则版（模板拼装），保证演示闭环不依赖外网。
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        cached = _cached_suggestions(user)
        if cached:
            return Response({'suggestions': cached})
        recent = list(QaRecord.objects.filter(user=user).select_related('note')[:6])
        # 通用问答记录（note 为空）不参与纪要向推荐，避免 None 崩溃
        note_records = [r for r in recent if r.note_id]
        if note_records:
            items = _llm_suggestions(note_records) or _rule_suggestions(note_records)
        elif recent:
            # 只有过自由问答（账号无已完成纪要）：通用知识向推荐，走联网通用问答
            items = list(GENERAL_SUGGESTIONS)
        else:
            # 还没提过问：优先从本人最新纪要出推荐题；无纪要则全通用
            latest = list(Note.objects.filter(uploader=user, status=Note.Status.DONE).order_by('-created_at')[:2])
            items = [f'《{n.title}》的重点是什么？' for n in latest] + DEFAULT_SUGGESTIONS if latest else list(GENERAL_SUGGESTIONS)
        # 返回候选池（10 条左右）而非固定 4 条：前端每个新对话随机抽 4 展示，
        # 保证「新开的对话推荐问题不一样、也不都围绕同一个东西」
        items = items[:10]
        # 缓存到「当天 / 未提新问题」，避免每次进页面都调模型
        latest_pk = QaRecord.objects.filter(user=user).values_list('pk', flat=True).first()
        _SUGGESTION_CACHE[user.pk] = (latest_pk or 0, timezone.localdate().isoformat(), items)
        return Response({'suggestions': items})


# 建议缓存：{user_id: (最新问答 pk, 日期, items)} —— 提了新问题或跨天自动重新生成
_SUGGESTION_CACHE: dict[int, tuple[int, str, list[str]]] = {}


def _cached_suggestions(user) -> list[str] | None:
    latest_pk = QaRecord.objects.filter(user=user).values_list('pk', flat=True).first()
    hit = _SUGGESTION_CACHE.get(user.pk)
    if hit and hit[0] == (latest_pk or 0) and hit[1] == timezone.localdate().isoformat():
        return hit[2]
    return None


DEFAULT_SUGGESTIONS = [
    '帮我总结上一节课的重点',
    '泰勒展开有哪些易错点？',
    '进程和线程的区别是什么？',
    '二叉树的四种遍历怎么背？',
    '怎么用费曼学习法复习概念？',
    '古代汉语的通假字怎么记？',
    '线性代数的秩有什么几何意义？',
    '英语长难句怎么拆分主干？',
    '质能方程 E=mc² 到底什么意思？',
    '三段论推理常犯哪些逻辑错误？',
]

# 无纪要账号（未上传任何课堂资料）的通用推荐：不预设课堂内容，走联网通用问答。
# 覆盖文/理/艺/生活等多个方向，前端随机抽 4 条，避免每个新对话都推荐同一主题
GENERAL_SUGGESTIONS = [
    '用通俗的话解释什么是机器学习',
    '帮我制定高数期末复习计划',
    '英语四级作文有哪些万能句型？',
    '什么是毕达哥拉斯定理？',
    '光合作用和呼吸作用有什么区别？',
    '中国近代史从哪一年开始算？',
    '怎么快速背下圆周率前 30 位？',
    '篮球比赛里的挡拆是什么战术？',
    '编写简历时最容易被忽略的细节？',
    '咖啡为什么能让人保持清醒？',
]


def _rule_suggestions(recent: list[QaRecord]) -> list[str]:
    """规则版个性化：最近提问的纪要 → 追问定义 / 重点问题 / 复习清单，不足 8 条用兜底补齐。"""
    out: list[str] = []
    notes: list[Note] = []
    for r in recent:
        if not any(n.id == r.note_id for n in notes):
            notes.append(r.note)

    last = recent[0]
    terms = [d.get('term') for d in (last.note.definitions or []) if d.get('term')]
    if terms:
        out.append(f'再考考我：《{last.note.title}》里的「{terms[0]}」')
    else:
        out.append(f'《{last.note.title}》这节课还有哪些重点没讲到？')

    if len(notes) >= 2:
        emphasized = notes[1].emphasized or []
        q = str(emphasized[0]).strip() if emphasized else ''
        for prefix in ('注意：', '注意:', '重点：', '重点:'):  # 剥掉常见前缀，避免「《标题》：注意：…」拗口
            if q.startswith(prefix):
                q = q[len(prefix):].strip()
        out.append(f'《{notes[1].title}》：{q}' if q else f'《{notes[1].title}》有哪些易错点？')
        out.append(f'把《{notes[0].course}》最近问过的内容串成一份复习清单')

    for s in DEFAULT_SUGGESTIONS:
        if len(out) >= 8:
            break
        if s not in out:
            out.append(s)
    return out[:8]


def _llm_suggestions(recent: list[QaRecord]) -> list[str] | None:
    """LLM 个性化追问：把近期提问 + 纪要上下文交给轻量模型，输出 8 条候选建议；失败返回 None。"""
    lines = [f'- 问题：{r.question}（纪要《{r.note.title}》/ {r.note.course}）' for r in recent[:6]]
    prompt = (
        '你是课堂学习助手。根据学生近期的提问记录，生成 8 条他接下来最可能想问的追问建议。'
        '要求：中文、口语化、每条不超过 18 字、不要与原问题重复、紧扣下面这些课程内容，'
        '且各条之间围绕不同的知识点或角度，不要都围绕同一件事。\n'
        '近期提问：\n' + '\n'.join(lines) +
        '\n只输出 JSON：{"suggestions": ["...", "...", "...", "...", "...", "...", "...", "..."]}'
    )
    data = llm.chat_json([{'role': 'user', 'content': prompt}], model=llm.MODEL_LITE, temperature=0.9)
    if not isinstance(data, dict):
        return None
    items = data.get('suggestions')
    if not isinstance(items, list):
        return None
    clean = [str(x).strip() for x in items if isinstance(x, str) and 2 <= len(x.strip()) <= 30]
    return clean[:8] if len(clean) >= 2 else None


def _resolve_ask_note(request, note_id) -> Note | None:
    """提问目标纪要：显式指定时校验归属（本人或管理员），否则取本人最新已完成纪要"""
    if note_id is not None:
        notes = Note.objects.filter(pk=note_id)
        if not request.user.is_admin_role:
            notes = notes.filter(uploader=request.user)
        note = notes.first()
        if note is None:
            raise NotFound('纪要不存在或无权访问')
        if note.status != Note.Status.DONE:
            raise ValidationError({'detail': '请等待当前纪要处理完成后再提问'})
        return note
    return Note.objects.filter(uploader=request.user, status=Note.Status.DONE).first()


def _finish_answer(answer: str, question: str) -> str:
    """回答收尾：健康建议类提问统一追加医疗免责（代码拼装，不依赖模型）。"""
    if moderation.health_advice_hit(question):
        answer += moderation.MEDICAL_DISCLAIMER
    return answer


class AskView(APIView):
    """POST /api/qa/ask/ —— 提问，一次性返回完整回答（body: {note_id?, question}）"""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        ser = AskSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data

        note = _resolve_ask_note(request, data.get('note_id'))
        session = prepare_session(request.user, data, note)
        if session.note_id:
            note = _resolve_ask_note(request, session.note_id)
        elif data.get('note_id') is None:
            # 自由对话（未选纪要且会话未绑定纪要）：不再锚定「最新纪要」——
            # 回答走全局纪要感知 + 联网通用链路，记录也不计入任何纪要的追问角标
            note = None
        images = prepare_images(data, session, request.user)
        docs = [extract_doc_text(f) for f in data.get('documents', [])]
        prep = _prepare_ask(request.user, data)
        if 'reject' in prep:
            return Response({'detail': prep['reject'],
                             'category': 'quota' if prep.get('quota') else 'blocked'}, status=status.HTTP_400_BAD_REQUEST)
        question = prep['question']
        moderation_flag = ''
        use_agent = False
        use_code = False
        collect: dict = {}

        if 'health_block' in prep:
            answer, refs, followups = prep['health_block'], [], []
            moderation_flag = 'health_block'
        elif prep['moderate'].get('verdict') == 'redirect':
            answer, refs, followups = prep['moderate']['message'], [], []
            moderation_flag = 'political'
            _audit(request.user, 'political', 'redirect', question)
        elif images:
            with closing(image_events(session, request.user, note, question, images,
                    profile_updated=prep['profile_updated'],
                    answer_suffix=moderation.MEDICAL_DISCLAIMER if moderation.health_advice_hit(question) else '')) as events:
                for event, payload in events:
                    if event == 'done':
                        response = Response(payload, status=status.HTTP_201_CREATED)
                        response['X-QA-Engine'] = 'vision'
                        return response
                    if event == 'error':
                        return Response(payload, status=status.HTTP_502_BAD_GATEWAY)
        elif docs:
            # 文档附件问答：解析文本 → 流式作答（事件流一次性接口取 done/error 帧）
            with closing(doc_events(session, request.user, note, question, docs,
                    profile_updated=prep['profile_updated'],
                    answer_suffix=moderation.MEDICAL_DISCLAIMER if moderation.health_advice_hit(question) else '')) as events:
                for event, payload in events:
                    if event == 'done':
                        response = Response(payload, status=status.HTTP_201_CREATED)
                        response['X-QA-Engine'] = 'doc'
                        return response
                    if event == 'error':
                        return Response(payload, status=status.HTTP_502_BAD_GATEWAY)
        elif rag.is_code_generation_request(question):
            # 明确的代码任务不依赖课堂材料或外部搜索结果，即使当前会话选中了纪要也直答。
            use_code = True
            history = _session_history(request.user, data.get('session_ref', ''))
            answer = rag.answer_code_request(question, history) or rag.CODE_GENERATION_UNAVAILABLE
            refs, followups = [], []
            answer = _finish_answer(answer, question)
        else:
            # 自由对话（无纪要）与寒暄闲聊固定走 legacy 通用联网检索：agent 的强项在课堂材料问答，
            # 无纪要/无证据可引用时其检索与校验容易空转修正轮次（慢且可能落到轮次上限文案）。
            use_agent = (not images and note is not None and agent_bridge.enabled()
                         and not prep.get('chitchat') and not is_upload_question(question)
                         and (data.get('note_id') is not None or session.note_id))
            if use_agent:
                result = agent_bridge.answer(request.user, note, question,
                                             history=_session_history(request.user, data.get('session_ref', '')),
                                             related=prep.get('related') or [])
                answer, refs, followups = result['answer'], result['references'], result['followups']
                tail = moderation.MEDICAL_DISCLAIMER
                if moderation.health_advice_hit(question) and '不构成医疗建议' not in answer:
                    answer += tail
            elif note is None or prep.get('chitchat') or is_upload_question(question):
                # 通用链路：元问题 → 本人纪要内容命中（跨纪要强召回）→ 上传清单 → 联网检索。
                # 自由对话也「认识」本人的全部纪要：问起纪要内容时直接作答（引用真实标题），
                hit = (rag.answer_user_notes(request.user, prep['rewrite'] or question, collect=collect)
                       if not prep.get('chitchat') else None)
                if hit is not None:
                    answer, refs, followups = hit
                else:
                    upload_qa = _answer_upload_question(request.user, question)
                    if is_meta_question(question):
                        answer, refs, followups = META_INTRO, [], []
                    elif upload_qa is not None:
                        answer, refs, followups = upload_qa
                    else:
                        # 通用问答带本会话最近几轮 + 跨会话相关历史：承接式闲聊与「之前说的」都接得住
                        hist = _session_history(request.user, data.get('session_ref', ''))
                        result = rag.answer_general(prep['rewrite'] or question, hist,
                                                    related=prep.get('related') or [])
                        if result is not None:
                            answer, refs, followups = result
                        else:
                            answer, refs, followups = rag.no_general_answer(), [], []
                answer = _finish_answer(answer, question)
            else:
                # 真 RAG：向量召回 + LLM 生成（含追问）；key 未配置 / 检索生成失败时降级演示检索
                result = rag.answer_note(note, prep['rewrite'] or question, collect=collect)
                if result is not None:
                    answer, refs, followups = result
                else:
                    answer, refs = demo_answer(note, question)
                    followups = []
                    collect = {}
                answer = _finish_answer(answer, question)

        record = save_answer(session,
            user=request.user, note=note, question=question,
            answer=answer, references=refs, followups=followups,
            question_rewrite=prep['rewrite'],
            retrieval=collect.get('retrieval', []),
            used_external=collect.get('used_external', False),
            profile_updated=prep['profile_updated'],
            moderation=moderation_flag,
        )
        if collect.get('mode') == 'no_basis':
            _upsert_gap(record)
        response = Response(QaRecordSerializer(record).data, status=status.HTTP_201_CREATED)
        response['X-QA-Engine'] = 'code' if use_code else ('agent' if use_agent else 'legacy')
        return response


def _refusal_followups(note: Note | None) -> list[str]:
    """拒答（no_basis）后的追问建议：改为从纪要自身内容确定性生成。
    此前拒答也走轻量模型自由发挥，三条几乎总是「如何上传材料 / 怎么生成纪要」同款；
    这里直接取纪要的定义与知识点拼建议，拒答时也能把用户引回课内内容。"""
    if note is None:
        return []
    out = [f'《{note.title}》这节课的重点是什么？']
    terms = [d.get('term') for d in (note.definitions or []) if d.get('term')]
    pts = [str(p.get('text', '')).strip() for p in (note.points or []) if p.get('text')]
    if terms:
        out.append(f'「{terms[0]}」是什么意思？')
    if pts:
        out.append(f'能展开讲讲「{pts[0][:14]}」吗？')
    out.append(f'根据《{note.title}》出几道练习题')
    return out[:3]


def _stream_followups(note: Note | None, question: str, answer: str) -> list[str]:
    """流式回答完成后的追问建议：轻量模型依据问题与回答节选独立生成；失败返回空（通用问答无纪要上下文）"""
    head = (f'学生刚在《{note.title}》（{note.course}）提问：「{question}」'
            if note else f'学生刚提问：「{question}」')
    prompt = (
        f'{head}，助教已作答（节选）：{answer[:400]}'
        '\n请给 3 条学生最可能接着问的追问，中文、每条不超过 16 字。'
        '只提围绕课程知识、刚才回答内容或本产品功能（上传材料 / 生成纪要 / 出题练习）的问题；'
        '作业提交、成绩查询、截止时间等本产品没有的功能不要提。'
        '只输出 JSON：{"followups": ["...", "...", "..."]}'
    )
    data = llm.chat_json([{'role': 'user', 'content': prompt}], model=llm.MODEL_LITE, temperature=0.7)
    if not isinstance(data, dict) or not isinstance(data.get('followups'), list):
        return []
    return [str(x).strip() for x in data['followups']
            if isinstance(x, str) and 2 <= len(x.strip()) <= 20][:3]


def _sse(event: str, payload: dict) -> str:
    """SSE 帧：event + data 两行，空行结尾（ensure_ascii=False 保住中文可读性）"""
    return f'event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n'


class AskStreamView(APIView):
    """POST /api/qa/ask/stream/ —— SSE 流式提问（text/event-stream）
    事件流：delta（回答增量）→ done（完整问答记录，含引用与追问）；
    安全拦截时下发 blocked（违规）或按正常回答流下发引导 / 安全警告（moderation 标记随 done 带回）。
    真流式：向量召回后 qwen-plus 逐 token 生成；RAG 不可用时降级演示检索一次性下发；
    流中断时以已生成内容收尾（无引用），保证前端总能拿到 done 记录入库。
    Agent 事件：status / delta / replace → done（已入库的完整问答记录）。
    replace 覆盖临时答案，只有最终答案入库；保留通用问答及 session_ref。
    AGENT_ENABLED=0 或缺少包/模型 key 时沿用旧 RAG 路径。
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        ser = AskSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        note = _resolve_ask_note(request, data.get('note_id'))
        session = prepare_session(request.user, data, note)
        if session.note_id:
            note = _resolve_ask_note(request, session.note_id)
        elif data.get('note_id') is None:
            # 自由对话（未选纪要且会话未绑定纪要）：不再锚定「最新纪要」——
            # 回答走全局纪要感知 + 联网通用链路，记录也不计入任何纪要的追问角标
            note = None
        images = prepare_images(data, session, request.user)
        docs = [extract_doc_text(f) for f in data.get('documents', [])]
        user = request.user
        # 引擎路由在 sse() 内 _prepare_ask 之后最终决定（改写步骤会判定寒暄闲聊）；
        # 下面先用零成本正则快判预置，供响应头在流开始前引用
        question_text = str(data.get('question') or '')
        # agent 只服务「显式绑定纪要」的会话：自由对话即便被 _resolve_ask_note 兜底到
        # 最新纪要，也不让 agent 接管——无目标纪要的常规问题会空转烧预算（线上实测）
        explicit_note = data.get('note_id') is not None or bool(session.note_id)
        # 流前响应头用预判：元问题/「我上传了…」也要算进 legacy，避免头标 agent 实跑 legacy
        general = (not explicit_note or is_chitchat(question_text)
                   or is_meta_question(question_text) or is_upload_question(question_text)
                   or _is_usage_question(question_text))
        code_request = not images and not docs and rag.is_code_generation_request(question_text)
        filegen_request = not images and not docs and _filegen_kind(question_text) is not None
        use_agent = not images and not docs and not general and not code_request and agent_bridge.enabled()

        def sse():
            nonlocal use_agent, general, code_request
            # 断流兜底预置：首帧前就断开时，except 里引用这些变量不至于 NameError
            question = rag_question = ''
            buf, refs = '', []
            extra: dict = {}
            moderation_flag = ''
            prep: dict = {}
            code_task = False
            filegen_kind = None
            try:
                prep = _prepare_ask(user, data)
                if 'reject' in prep:
                    yield _sse('blocked', {'category': 'quota' if prep.get('quota') else 'blocked', 'message': prep['reject']})
                    return
                question = prep['question']
                rag_question = prep['rewrite'] or question
                general = note is None or bool(prep.get('chitchat')) or is_upload_question(question)
                code_task = not images and not docs and rag.is_code_generation_request(question)
                code_request = code_task
                filegen_kind = None if images or docs else _filegen_kind(question)
                use_agent = (not images and not docs and explicit_note and not general and not code_task
                             and agent_bridge.enabled())
                buf, refs = '', []
                extra = {}
                moderation_flag = ''

                if 'health_block' in prep:
                    buf = prep['health_block']
                    moderation_flag = 'health_block'
                    yield _sse('delta', {'text': buf})
                elif prep['moderate'].get('verdict') == 'redirect':
                    buf = prep['moderate']['message']
                    moderation_flag = 'political'
                    _audit(user, 'political', 'redirect', question)
                    yield _sse('delta', {'text': buf})
                elif images:
                    with closing(image_events(session, user, note, question, images,
                            profile_updated=prep['profile_updated'],
                            answer_suffix=moderation.MEDICAL_DISCLAIMER if moderation.health_advice_hit(question) else '')) as events:
                        for event, payload in events:
                            yield _sse(event, payload)
                    return
                elif docs:
                    # 文档附件问答：解析文本 → 流式作答（与图片视觉链路同构）
                    with closing(doc_events(session, user, note, question, docs,
                            profile_updated=prep['profile_updated'],
                            answer_suffix=moderation.MEDICAL_DISCLAIMER if moderation.health_advice_hit(question) else '')) as events:
                        for event, payload in events:
                            yield _sse(event, payload)
                    return
                elif filegen_kind:
                    # 文件生成意图（千问/豆包式）：问题里带「生成/做一份 … PPT/文档/提纲」等
                    # → 综合绑定纪要（若有）+ 需求描述产出文件，回答气泡附下载卡片（done.file）
                    filegen_gate = membership.filegen_gate(user)
                    if filegen_gate:
                        yield _sse('blocked', {'category': 'quota', 'message': filegen_gate})
                        return
                    yield _sse('status', {'stage': 'generating'})
                    try:
                        from study.generator import generate_export_file
                        payload, filename, summary = generate_export_file(
                            user, filegen_kind,
                            note_id=(note.pk if note else None) or data.get('note_id') or None,
                            topic=question, question=question)
                    except ValueError as exc:
                        buf = str(exc)
                        yield _sse('replace', {'text': ''})
                        yield _sse('delta', {'text': buf})
                    else:
                        from study.models import GeneratedFile
                        gf = GeneratedFile.objects.create(
                            user=user, filename=filename, kind=filegen_kind, content=payload)
                        buf = moderation.mask_stream_delta(summary)
                        yield _sse('delta', {'text': buf})
                        extra['file'] = {'id': gf.pk, 'name': filename, 'kind': filegen_kind}
                elif code_task:
                    history = _session_history(user, data.get('session_ref', ''))
                    for event in rag.answer_code_stream(question, history):
                        if event['type'] == 'delta':
                            text = moderation.mask_stream_delta(event['text'])
                            buf += text
                            yield _sse('delta', {'text': text})
                        elif event['type'] == 'error':
                            buf = rag.CODE_GENERATION_UNAVAILABLE
                            yield _sse('replace', {'text': ''})
                            yield _sse('delta', {'text': buf})
                            break
                elif use_agent:
                    with closing(agent_bridge.stream(user, note, question,
                                                     history=_session_history(user, data.get('session_ref', '')),
                                                     related=prep.get('related') or [])) as events:
                        for event in events:
                            if event['event'] == 'delta':
                                buf += event['data'].get('text', '')
                            elif event['event'] == 'replace':
                                # 桥接层已吞掉修正轮的中间 replace：这里只会在结束时收到权威全文
                                buf = event['data'].get('text', '')
                            elif event['event'] == 'done':
                                extra = dict(event['data'])
                                break
                            yield _sse(event['event'], event['data'])
                    buf = extra.get('answer') or buf or agent_bridge.UNAVAILABLE
                    refs = extra.get('references') or []
                    tail = moderation.MEDICAL_DISCLAIMER
                    if moderation.health_advice_hit(question) and '不构成医疗建议' not in buf:
                        buf += tail
                        yield _sse('delta', {'text': tail})
                else:
                    if general and (is_meta_question(question) or _is_usage_question(question)):
                        # 元问题 / 系统使用类问题：以产品使用手册为据作答（比固定介绍更具体），
                        # 模型不可用时降级到固定介绍文案
                        grounded = _answer_usage_question(user, question)
                        buf = grounded or META_INTRO
                        yield _sse('delta', {'text': buf})
                    else:
                        user_hit = False
                        if general and not code_task and not prep.get('chitchat'):
                            # 自由对话先跨纪要强召回：问起本人纪要的内容即用纪要作答（引用真实标题），
                            # 未命中交回通用链路——不强行围绕纪要回答
                            hit_gen = rag.user_notes_stream(user, rag_question)
                            if hit_gen is not None:
                                try:
                                    for ev in hit_gen:
                                        if ev['type'] == 'delta':
                                            text = moderation.mask_stream_delta(ev['text'])
                                            buf += text
                                            yield _sse('delta', {'text': text})
                                        elif ev['type'] == 'end':
                                            refs = ev.get('refs') or []
                                            extra = {k: ev[k] for k in ('retrieval', 'used_external', 'mode') if k in ev}
                                            break
                                        else:  # error：已有增量就地收尾，否则交回通用链路
                                            break
                                except Exception:
                                    pass
                                user_hit = bool(buf.strip())
                        if not user_hit:
                            upload_qa = _answer_upload_question(user, question) if general else None
                            if upload_qa is not None:
                                buf = upload_qa[0]
                                yield _sse('delta', {'text': buf})
                            else:
                                try:
                                    if general:
                                        # 通用问答带本会话最近几轮 + 跨会话相关历史
                                        hist = _session_history(user, data.get('session_ref', ''))
                                        gen = rag.answer_stream_general(rag_question, hist,
                                                                        related=prep.get('related') or [])
                                    else:
                                        gen = rag.answer_stream(note, rag_question)
                                    for ev in gen:
                                        if ev['type'] == 'delta':
                                            text = moderation.mask_stream_delta(ev['text'])
                                            buf += text
                                            yield _sse('delta', {'text': text})
                                        elif ev['type'] == 'end':
                                            refs = ev.get('refs') or []
                                            extra = {k: ev[k] for k in ('retrieval', 'used_external', 'mode') if k in ev}
                                            break
                                        else:  # error：已有增量则就地收尾，否则走演示降级
                                            break
                                except Exception:
                                    pass  # 流中断：以已生成内容收尾
                    if not buf:
                        if general:
                            buf = rag.no_general_answer()
                            yield _sse('delta', {'text': buf})
                        else:
                            buf, refs = demo_answer(note, question)
                            yield _sse('delta', {'text': buf})
                    tail = moderation.MEDICAL_DISCLAIMER
                    if moderation.health_advice_hit(question) and '不构成医疗建议' not in buf:
                        buf += tail
                        yield _sse('delta', {'text': tail})

                if moderation_flag or code_task:
                    followups = []
                elif extra.get('file'):
                    followups = []
                elif extra.get('mode') == 'no_basis':
                    followups = _refusal_followups(note)
                else:
                    followups = list(extra.get('followups') or []) or _stream_followups(note, question, buf)
                record = save_answer(session,
                    user=user, note=note, question=question,
                    answer=buf, references=refs, followups=followups,
                    question_rewrite=prep['rewrite'],
                    retrieval=extra.get('retrieval', []),
                    used_external=extra.get('used_external', False),
                    profile_updated=prep['profile_updated'],
                    moderation=moderation_flag,
                )
                if extra.get('mode') == 'no_basis':
                    _upsert_gap(record)
                done_payload = QaRecordSerializer(record).data
                if extra.get('file'):
                    done_payload['file'] = extra['file']
                yield _sse('done', done_payload)
            except GeneratorExit:
                # 客户端中途断开（停止生成 / 刷新 / 关闭页面）：以已生成内容收尾入库，
                # 回到会话或刷新后仍能看到这部分回答，而不是整条丢失
                if buf.strip() and question:
                    try:
                        record = save_answer(session,
                            user=user, note=note, question=question,
                            answer=buf, references=refs, followups=[],
                            question_rewrite=prep.get('rewrite', ''),
                            retrieval=extra.get('retrieval', []),
                            used_external=extra.get('used_external', False),
                            profile_updated=prep.get('profile_updated', False),
                            moderation=moderation_flag,
                        )
                        if extra.get('mode') == 'no_basis':
                            _upsert_gap(record)
                    except Exception:
                        pass  # 断流收尾入库失败不影响连接关闭
                raise

        resp = StreamingHttpResponse(sse(), content_type='text/event-stream')
        resp['Cache-Control'] = 'no-cache'
        resp['X-Accel-Buffering'] = 'no'
        resp['X-QA-Engine'] = ('vision' if images else ('doc' if docs else
            ('code' if code_request else ('agent' if use_agent else 'legacy'))))
        return resp


class QaListView(ListAPIView):
    """GET /api/qa/ —— 我的问答历史（?search=&note=，note 为纪要 id 时只取该课的追问）"""

    serializer_class = QaRecordSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        # 两条过滤分支统一倒序（新→旧，-id 兜底同秒稳定序）：前端恢复会话时统一
        # reverse 成正序上屏（旧→新）。此前 session 分支是升序、note 分支是倒序，
        # 前端一视同仁 reverse 后自由对话恢复就成了新消息在上（2026-10-26 用户反馈）
        qs = QaRecord.objects.filter(user=self.request.user).select_related('note').order_by('-created_at', '-id')
        note_id = self.request.query_params.get('note')
        if note_id:
            qs = qs.filter(note_id=note_id)
        # 按前端自由对话会话拉历史（刷新后恢复会话消息）
        session = (self.request.query_params.get('session') or '').strip()
        if session:
            qs = qs.filter(session_ref=session)
        keyword = (self.request.query_params.get('search') or '').strip()
        if keyword:
            qs = qs.filter(question__icontains=keyword)
        return qs


class QaLikeView(APIView):
    """POST /api/qa/{id}/like/ —— 点赞 / 取消点赞"""

    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        record = QaRecord.objects.filter(pk=pk, user=request.user).first()
        if record is None:
            return Response({'detail': '记录不存在'}, status=status.HTTP_404_NOT_FOUND)
        record.liked = not record.liked
        record.save(update_fields=['liked'])
        return Response(QaRecordSerializer(record).data)


class QaRollbackView(APIView):
    """POST /api/qa/rollback/ —— 会话回滚（Claude 式 rewind）：删除本会话中
    锚点问答及其后的全部记录，前端本地同步截断并把原问题填回输入框。
    record_id 取锚点回答的记录 id；id 单调递增，id__gte 即覆盖其后的追问。"""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        ensure_not_demo(request.user)
        session_ref = str(request.data.get('session_ref') or '').strip()
        try:
            record_id = int(request.data.get('record_id'))
        except (TypeError, ValueError):
            return Response({'detail': '无效的 record_id'}, status=status.HTTP_400_BAD_REQUEST)
        if not session_ref:
            return Response({'detail': '缺少 session_ref'}, status=status.HTTP_400_BAD_REQUEST)
        # 只删本人会话内的记录；反馈流水随外键级联清除
        qs = QaRecord.objects.filter(user=request.user, session_ref=session_ref, id__gte=record_id)
        deleted = qs.count()
        qs.delete()
        return Response({'deleted': deleted})


class QaFeedbackView(APIView):
    """POST /api/qa/{id}/feedback/ —— 按消息反馈埋点（like/dislike/copy/reask/dwell）
    写 QaFeedback 流水；like/dislike 同步 QaRecord.liked；并驱动片段权重升降（数据进化）。"""

    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        record = QaRecord.objects.filter(pk=pk, user=request.user).first()
        if record is None:
            return Response({'detail': '记录不存在'}, status=status.HTTP_404_NOT_FOUND)
        action = str(request.data.get('action') or '')
        if action not in QaFeedback.Action.values:
            return Response({'detail': '无效的反馈类型'}, status=status.HTTP_400_BAD_REQUEST)
        value = str(request.data.get('value') or '')[:200]
        QaFeedback.objects.create(user=request.user, record=record, action=action, value=value)
        if action in ('like', 'dislike'):
            record.liked = action == 'like'
            record.save(update_fields=['liked'])
        _evolve_weights(record, action, value)
        return Response({'action': action, 'liked': record.liked})


class AdminQaListView(ListAPIView):
    """GET /api/admin/qa/ —— 全部问答记录（?search=）"""

    queryset = QaRecord.objects.select_related('user', 'note')
    serializer_class = QaRecordSerializer
    permission_classes = [IsAuthenticated, IsAdminRole]

    def get_queryset(self):
        qs = super().get_queryset()
        keyword = (self.request.query_params.get('search') or '').strip()
        if keyword:
            qs = qs.filter(question__icontains=keyword)
        return qs


class AdminQaBatchDeleteView(APIView):
    """POST /api/admin/qa/batch_delete/ —— 批量删除问答记录（body: {ids: [...]}）
    名下反馈流水随 CASCADE 一并清除；返回实际删除条数。"""

    permission_classes = [IsAuthenticated, IsAdminRole]

    def post(self, request):
        ensure_not_demo(request.user)
        ids = request.data.get('ids')
        if not isinstance(ids, list) or not ids:
            return Response({'detail': '请先勾选要删除的记录'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            id_list = [int(x) for x in ids]
        except (TypeError, ValueError):
            return Response({'detail': '记录标识有误'}, status=status.HTTP_400_BAD_REQUEST)
        qs = QaRecord.objects.filter(pk__in=id_list)
        deleted = qs.count()
        qs.delete()
        return Response({'detail': f'已删除 {deleted} 条问答记录', 'deleted': deleted})

