"""学习中心路由：/api/study/*（前缀在本文件内，与各 app 路由组织约定一致）"""
from django.urls import path

from . import views

urlpatterns = [
    path('study/timetable/', views.TimetableListCreateView.as_view()),
    path('study/timetable/<int:pk>/', views.TimetableSlotView.as_view()),
    path('study/timetable/grid/', views.TimetableView.as_view()),
    path('study/timetable/import/', views.TimetableImportView.as_view()),
    path('study/timetable/backups/', views.GridBackupListCreateView.as_view()),
    path('study/timetable/backups/<int:pk>/use/', views.GridBackupUseView.as_view()),
    path('study/timetable/backups/<int:pk>/', views.GridBackupDetailView.as_view()),
    path('study/export/<int:pk>/download/', views.GeneratedFileDownloadView.as_view()),
    path('study/export/', views.StudyExportView.as_view()),
    path('study/profile/', views.StudyProfileView.as_view()),
    path('study/plan/', views.StudyPlanListCreateView.as_view()),
    path('study/plan/<int:pk>/', views.StudyPlanDetailView.as_view()),
    path('study/export/', views.StudyExportView.as_view()),
]
