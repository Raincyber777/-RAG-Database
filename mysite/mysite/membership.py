"""会员与配额门禁（虚拟付费演示，不接真实支付）：
- 管理员 / 超管角色全功能不受限（两端共用同一账号体系，管理员登录用户端也不收费）；
- 普通用户分两档：免费档有月度配额（问答 / 纪要生成），会员档不受限；
- 配额按自然月计数，直接数 QaRecord / Note 的当月条数，不建新表；
- 所有判定纯正则/计数零 LLM 成本，异常 fail-open 放行（不影响正常使用）。
额度上限可用环境变量覆盖（RAG_FREE_QA_MONTHLY / RAG_FREE_NOTES_MONTHLY）。
"""
import os

from django.utils import timezone

FREE_QA_MONTHLY = int(os.environ.get('RAG_FREE_QA_MONTHLY', '20'))
FREE_NOTES_MONTHLY = int(os.environ.get('RAG_FREE_NOTES_MONTHLY', '3'))

QUOTA_QA_MESSAGE = (
    '本月免费问答额度已用完（{used}/{limit}）。开通会员即可解锁无限次智能问答，'
    '在「个人设置 → 会员中心」办理，管理员账号不受限。'
)
QUOTA_NOTES_MESSAGE = (
    '本月免费纪要额度已用完（{used}/{limit}）。开通会员即可解锁无限纪要生成，'
    '在「个人设置 → 会员中心」办理，管理员账号不受限。'
)
VIP_VIDEO_MESSAGE = (
    '视频纪要是会员专属功能（抽帧与图像理解的算力成本最高）。'
    '开通会员即可解锁，在「个人设置 → 会员中心」办理；免费档仍支持录音 / 图片 / 文档。'
)
VIP_FILEGEN_MESSAGE = (
    'PPT / 文档 / 提纲生成是会员专属功能。开通会员即可解锁，'
    '在「个人设置 → 会员中心」办理。'
)
VIP_PLANNER_MESSAGE = 'AI 学习规划是会员专属功能，开通会员即可生成个性化学习计划（在「个人设置 → 会员中心」办理）。'


def _month_start():
    return timezone.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def plan(user) -> str:
    """当前账号档位：admin（管理员/超管，全功能不受限）/ vip / free"""
    if user.is_authenticated and user.is_admin_role:
        return 'admin'
    return 'vip' if user.is_vip_active else 'free'


def vip_active(user) -> bool:
    """会员档或管理员档：专属功能放行"""
    return plan(user) in ('vip', 'admin')


def unlimited(user) -> bool:
    """配额不受限（管理员档 + 会员档）"""
    return plan(user) in ('vip', 'admin')


def qa_used(user) -> int:
    return user.qa_records.filter(created_at__gte=_month_start()).count()


def notes_used(user) -> int:
    return user.notes.filter(created_at__gte=_month_start()).count()


def qa_quota_gate(user) -> str | None:
    """智能问答门禁：None = 放行；返回文案 = 本月免费额度已用完（引导开通会员）"""
    if unlimited(user):
        return None
    used = qa_used(user)
    if used < FREE_QA_MONTHLY:
        return None
    return QUOTA_QA_MESSAGE.format(used=used, limit=FREE_QA_MONTHLY)


def notes_gate(user, is_video: bool = False) -> str | None:
    """纪要生成门禁：视频纪要会员专属；免费档月度配额"""
    if unlimited(user):
        return None
    if is_video:
        return VIP_VIDEO_MESSAGE
    used = notes_used(user)
    if used < FREE_NOTES_MONTHLY:
        return None
    return QUOTA_NOTES_MESSAGE.format(used=used, limit=FREE_NOTES_MONTHLY)


def filegen_gate(user) -> str | None:
    """文件生成门禁（PPT / 文档 / 提纲）：会员专属"""
    if vip_active(user):
        return None
    return VIP_FILEGEN_MESSAGE


def planner_gate(user) -> str | None:
    """AI 学习规划门禁：会员专属"""
    if vip_active(user):
        return None
    return VIP_PLANNER_MESSAGE


def status_payload(user) -> dict:
    """会员中心 / 设置页数据：档位 + 当月配额使用情况（limit=0 表示不受限）"""
    p = plan(user)
    unlimited_qa = p in ('vip', 'admin')
    return {
        'plan': p,
        'vip_active': p == 'vip',
        'is_admin': p == 'admin',
        'vip_expire_at': user.vip_expire_at.strftime('%Y-%m-%d') if p == 'vip' and user.vip_expire_at else None,
        'qa_used': qa_used(user),
        'qa_limit': 0 if unlimited_qa else FREE_QA_MONTHLY,
        'notes_used': notes_used(user),
        'notes_limit': 0 if unlimited_qa else FREE_NOTES_MONTHLY,
    }
