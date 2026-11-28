from django.contrib import admin

from .models import StudyPlan, TimetableSlot


@admin.register(TimetableSlot)
class TimetableSlotAdmin(admin.ModelAdmin):
    list_display = ['id', 'user', 'weekday', 'start_time', 'end_time', 'course', 'location']
    list_filter = ['weekday']
    search_fields = ['user__username', 'course']


@admin.register(StudyPlan)
class StudyPlanAdmin(admin.ModelAdmin):
    list_display = ['id', 'user', 'summary', 'created_at']
    search_fields = ['user__username', 'summary']
