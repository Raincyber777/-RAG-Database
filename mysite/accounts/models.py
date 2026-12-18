"""
账号模型：自定义用户（Django AbstractUser 扩展）+ 注册验证码
分权模型与两端前端约定一致：
  role —— user 普通用户 / admin 管理员 / super 超级管理员
  status —— active 正常 / disabled 已停用（仅禁止登录，数据保留）
统一登录：所有角色共用用户端首页登录表单，登录后由前端按角色分流
（普通用户进用户端；管理员先进入管理端工作台）
"""
from django.contrib.auth.models import AbstractUser
from django.db import models
from django.utils import timezone


class User(AbstractUser):
    class Role(models.TextChoices):
        USER = 'user', '普通用户'
        ADMIN = 'admin', '管理员'
        SUPER = 'super', '超级管理员'

    class Status(models.TextChoices):
        ACTIVE = 'active', '正常'
        DISABLED = 'disabled', '已停用'

    # AbstractUser 自带的 email 不唯一，这里覆写为唯一（注册 / 登录均使用）
    email = models.EmailField('邮箱', unique=True)
    phone = models.CharField('手机号', max_length=11, unique=True)
    role = models.CharField('角色', max_length=10, choices=Role.choices, default=Role.USER)
    status = models.CharField('状态', max_length=10, choices=Status.choices, default=Status.ACTIVE)
    # 会员体系（虚拟付费演示）：管理员角色天然全功能不受限；到期时间空 = 永久会员
    is_vip = models.BooleanField('会员', default=False)
    vip_expire_at = models.DateTimeField('会员到期时间', null=True, blank=True)
    avatar = models.ImageField('头像', upload_to='avatars/', blank=True, null=True)
    created_at = models.DateTimeField('注册时间', auto_now_add=True)

    class Meta:
        db_table = 'accounts_user'
        verbose_name = '账号'
        verbose_name_plural = verbose_name
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.username}（{self.get_role_display()}）'

    @property
    def is_admin_role(self) -> bool:
        return self.role in (self.Role.ADMIN, self.Role.SUPER)

    @property
    def is_vip_active(self) -> bool:
        """会员是否生效中：已开通且未过期（过期自动降级为免费档）"""
        return bool(self.is_vip) and (self.vip_expire_at is None or self.vip_expire_at >= timezone.now())


class VerificationCode(models.Model):
    """验证码：注册 / 更换手机号 / 更换邮箱共用，按用途分开限流与消费，同一目标重发即作废旧码"""

    class Channel(models.TextChoices):
        EMAIL = 'email', '邮箱'
        PHONE = 'phone', '手机号'

    class Purpose(models.TextChoices):
        REGISTER = 'register', '注册'
        CHANGE_PHONE = 'change_phone', '更换手机号'
        CHANGE_EMAIL = 'change_email', '更换邮箱'
        RESET_PASSWORD = 'reset_password', '重置密码'

    channel = models.CharField('发送通道', max_length=10, choices=Channel.choices, db_index=True)
    target = models.CharField('接收目标（邮箱统一小写）', max_length=254)
    purpose = models.CharField('用途', max_length=15, choices=Purpose.choices, default=Purpose.REGISTER)
    code = models.CharField('6 位验证码', max_length=6)
    attempts = models.PositiveSmallIntegerField('已错误尝试次数', default=0)
    used = models.BooleanField('已使用', default=False)
    created_at = models.DateTimeField('发送时间', auto_now_add=True)
    expires_at = models.DateTimeField('过期时间')

    class Meta:
        db_table = 'accounts_verification_code'
        verbose_name = '验证码'
        verbose_name_plural = verbose_name
        ordering = ['-created_at']
        indexes = [models.Index(fields=['channel', 'target', 'purpose'])]

    def __str__(self):
        return f'{self.get_channel_display()} → {self.target}'

    @property
    def is_expired(self) -> bool:
        return timezone.now() >= self.expires_at

    @property
    def is_exhausted(self) -> bool:
        return self.attempts >= 5
