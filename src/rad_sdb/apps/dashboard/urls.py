"""URL routing for the Motion-style UDIP dashboard."""

from __future__ import annotations

from django.conf import settings
from django.urls import path, re_path
from django.views.static import serve

from . import project_views, views

urlpatterns = [
    path("", views.home, name="home"),
    path("connections/", views.connections_wizard, name="connections_wizard"),
    path("sources/new/", views.source_create, name="source_create"),
    path("sources/<str:source_id>/", views.source_detail, name="source_detail"),
    path("sources/<str:source_id>/delete/", views.source_delete, name="source_delete"),
    path("sources/<str:source_id>/scan/", views.source_scan, name="source_scan"),
    path("sources/<str:source_id>/test/", views.source_test, name="source_test"),
    path(
        "sources/<str:source_id>/activate/<str:snapshot_id>/",
        views.snapshot_activate,
        name="snapshot_activate",
    ),
    path("sources/<str:source_id>/diff/", views.diff_view, name="diff_view"),
    path("sources/<str:source_id>/match/", views.run_match, name="run_match"),
    path("snapshots/<str:snapshot_id>/catalog/", views.catalog_view, name="catalog_view"),
    path("snapshots/<str:snapshot_id>/graph/", views.graph_view, name="graph_view"),
    path("models/", views.models_view, name="models_view"),
    path("review/", views.review_view, name="review_view"),
    path("review/<str:candidate_id>/decide/", views.review_decide, name="review_decide"),
    path("overview/", views.overview_view, name="overview_view"),
    path("runs/", views.runs_view, name="runs_view"),
    path("chat/", views.chat_view, name="chat_view"),
    path("ai/", views.ai_providers_view, name="ai_providers_view"),
    path("mcp/", views.mcp_view, name="mcp_view"),
    path("projects/", project_views.projects_list_view, name="projects_list"),
    path("projects/new/", project_views.project_wizard_view, name="project_wizard"),
    path("projects/<str:project_id>/", project_views.project_detail_view, name="project_detail"),
    path("projects/<str:project_id>/update/", project_views.project_update_action, name="project_update"),
    path("projects/<str:project_id>/permissions/", project_views.project_permissions_action, name="project_permissions"),
    path("projects/<str:project_id>/ai/", project_views.project_ai_action, name="project_ai"),
    path("projects/<str:project_id>/ai/models/", project_views.project_ai_models_api, name="project_ai_models"),
    path("projects/<str:project_id>/keys/", project_views.project_key_action, name="project_keys"),
    path("projects/<str:project_id>/status/", project_views.project_status_action, name="project_status"),
    path("projects/<str:project_id>/test-chat/", project_views.project_test_chat_action, name="project_test_chat"),
    path("projects/<str:project_id>/chat/history/", project_views.project_chat_history_api, name="project_chat_history"),
    path("projects/<str:project_id>/chat/send/", project_views.project_chat_send_api, name="project_chat_send"),
    path("projects/<str:project_id>/chat/clear/", project_views.project_chat_clear_api, name="project_chat_clear"),
    path("projects/<str:project_id>/roles/", project_views.project_role_action, name="project_role_action"),
    path("projects/<str:project_id>/scan/", project_views.project_scan_action, name="project_scan"),
    path("projects/<str:project_id>/logs/export/", project_views.project_logs_export, name="project_logs_export"),
    path("integrations/", project_views.integrations_view, name="integrations_view"),
    path("integrations/test/", project_views.integrations_test_action, name="integrations_test"),
    path("ai/update/", views.ai_providers_update, name="ai_providers_update"),
    path("ai/test/", views.ai_providers_test, name="ai_providers_test"),
    path("ai/failover/", views.ai_failover_update, name="ai_failover_update"),
    path(
        "ai/connections/<str:provider>/delete/",
        views.ai_connection_delete,
        name="ai_connection_delete",
    ),
    path("settings/", views.settings_view, name="settings_view"),
    path("api/search/", views.command_search, name="command_search"),
    path("api/chat/", views.chat_ask_api, name="chat_ask_api"),
    path("api/chat/snapshots/", views.chat_snapshots_api, name="chat_snapshots_api"),
    path("api/chat/memory/", views.chat_memory_api, name="chat_memory_api"),
    path("api/chat/memory/clear/", views.chat_memory_clear_api, name="chat_memory_clear_api"),
    path("api/chat/threads/", views.chat_threads_api, name="chat_threads_api"),
    path("api/chat/threads/<str:session_id>/", views.chat_thread_detail_api, name="chat_thread_detail_api"),
    path("api/ai/models/", views.ai_models_api, name="ai_models_api"),
    path("api/mcp/call/", views.mcp_call_api, name="mcp_call_api"),
    re_path(
        r"^static/(?P<path>.*)$",
        serve,
        {"document_root": str(settings.BASE_DIR / "static")},
    ),
]
