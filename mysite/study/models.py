"""学习中心：每周课表、AI 学习计划。规划工具经 qa.agent_bridge 读取这些数据。"""
from django.conf import settings
from django.db import models


class TimetableSlot(models.Model):
    """每周固定课程安排（规划器排任务时避开上课时间、衔接在课程前后）。"""

    class Weekday(models.IntegerChoices):
        MON = 1, '周一'
        TUE = 2, '周二'
        WED = 3, '周三'
        THU = 4, '周四'
        FRI = 5, '周五'
        SAT = 6, '周六'
        SUN = 7, '周日'

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name='用户',
        on_delete=models.CASCADE, related_name='timetable_slots')
    weekday = models.SmallIntegerField('星期', choices=Weekday.choices, db_index=True)
    start_time = models.TimeField('开始时间')
    end_time = models.TimeField('结束时间')
    course = models.CharField('课程名', max_length=100)
    location = models.CharField('地点', max_length=100, blank=True, default='')
    created_at = models.DateTimeField('创建时间', auto_now_add=True)

    class Meta:
        verbose_name = '课表时段'
        verbose_name_plural = verbose_name
        ordering = ['weekday', 'start_time']
        indexes = [models.Index(fields=['user', 'weekday'])]

    def __str__(self):
        return f'{self.user_id} 周{self.weekday} {self.start_time:%H:%M} {self.course}'


class TimetableGrid(models.Model):
    """自由表格课表：每用户一份大表格（表头 + 行列可增删），Excel 导入后整表存储。

    grid = {'headers': ['时间', '周一', ...], 'rows': [['第1节 08:00', '高数', ...], ...]}
    规划器读取时把网格整表交给 AI 自行理解，不再依赖固定列语义。
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, verbose_name='用户',
        on_delete=models.CASCADE, related_name='timetable_grid')
    grid = models.JSONField('表格数据', default=dict)
    updated_at = models.DateTimeField('更新时间', auto_now=True)

    class Meta:
        verbose_name = '课表网格'
        verbose_name_plural = verbose_name

    def __str__(self):
        return f'{self.user_id} 课表网格 {self.updated_at:%m-%d %H:%M}'


class GridBackup(models.Model):
    """课表网格备份：命名存档，可随时使用（覆盖当前课表）/重命名/删除。"""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name='用户',
        on_delete=models.CASCADE, related_name='grid_backups')
    name = models.CharField('备份名称', max_length=60)
    grid = models.JSONField('表格数据', default=dict)
    content_hash = models.CharField('内容指纹', max_length=64, db_index=True)
    created_at = models.DateTimeField('备份时间', auto_now_add=True)

    class Meta:
        verbose_name = '课表备份'
        verbose_name_plural = verbose_name
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.user_id} {self.name}'


class GeneratedFile(models.Model):
    """问答内 AI 生成的文件：回答气泡带下载卡片，文件本体存库（小体量文本文件）。"""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name='用户',
        on_delete=models.CASCADE, related_name='generated_files')
    filename = models.CharField('文件名', max_length=200)
    kind = models.CharField('类型', max_length=20)
    content = models.BinaryField('文件内容')
    created_at = models.DateTimeField('生成时间', auto_now_add=True)

    class Meta:
        verbose_name = 'AI 生成文件'
        verbose_name_plural = verbose_name
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.user_id} {self.filename}'


class StudyPlan(models.Model):
    """AI 生成学习计划：days 结构由规划器工具产出，basis 留存生成时数据快照供前端展示依据。"""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name='用户',
        on_delete=models.CASCADE, related_name='study_plans')
    summary = models.CharField('计划总述', max_length=200, blank=True, default='')
    days = models.JSONField('每日计划', default=list)
    basis = models.JSONField('生成依据快照', default=dict, blank=True)
    created_at = models.DateTimeField('生成时间', auto_now_add=True)

    class Meta:
        verbose_name = '学习计划'
        verbose_name_plural = verbose_name
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.user_id} {self.created_at:%m-%d %H:%M} {self.summary[:20]}'
