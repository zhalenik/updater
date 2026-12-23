from django.urls import path

from . import (
    archive,
    connections,
    identity,
    imports,
    labels,
    market,
    printcatalog,
    source,
    staff,
    support,
    views,
)

handler400 = "core.security.invalid"
handler403 = "core.security.forbidden"
handler404 = "core.security.not_found"
handler500 = "core.security.internal"

urlpatterns = [
    path("", views.landing, name="landing"),
    path("health/", views.health, name="health"),
    path("ready/", views.ready, name="ready"),
    path("login/", identity.entry, {"action": "login"}, name="login"),
    path("register/", identity.entry, {"action": "register"}, name="register"),
    path("logout/", identity.signout, name="logout"),
    path("legal/<str:kind>/", identity.legal, name="legal"),
    path("app/", views.home, name="home"),
    path("app/receipt/", views.home, {"kind": "receipt"}, name="receipt"),
    path("app/labels/", labels.labels, name="catalog_labels"),
    path("api/labels/catalog/", printcatalog.refresh, name="label_catalog"),
    path("api/labels/status/", printcatalog.status, name="label_status"),
    path("api/labels/templates/", labels.templates, name="label_templates"),
    path("api/labels/preview/", labels.preview, name="label_preview"),
    path("app/history/", views.history, name="history"),
    path("app/runs/<uuid:job>/", views.detail, name="run"),
    path("app/runs/<uuid:job>/export/", imports.export, name="export"),
    path("app/runs/<uuid:job>/original/", archive.file, name="original"),
    path("app/runs/<uuid:job>/labels/", labels.labels, name="labels"),
    path("example/<str:kind>/", imports.example, name="example"),
    path("api/upload/", imports.upload, name="upload"),
    path("api/runs/<uuid:job>/", imports.state, name="state"),
    path("api/runs/<uuid:job>/source/", source.source, name="source"),
    path("api/runs/<uuid:job>/search/", imports.find_goods, name="search"),
    path("api/runs/<uuid:job>/edit/", imports.revise, name="edit"),
    path("api/runs/<uuid:job>/launch/", imports.launch, name="launch"),
    path("api/runs/<uuid:job>/cancel/", imports.cancel, name="cancel"),
    path("app/connections/", connections.connections, name="connections"),
    path("app/branch/", connections.choose_branch, name="choose"),
    path("yclients/marketplace/connect", market.begin, name="market"),
    path("yclients/marketplace/confirm/", market.confirm, name="market_confirm"),
    path("webhook/yclients/marketplace", market.webhook, name="webhook"),
    path("app/billing/", views.billing, name="billing"),
    path("app/profile/", views.profile, name="profile"),
    path("app/support/", support.inbox, name="support"),
    path("app/support/<uuid:ticket>/", support.thread, name="ticket"),
    path("system/", staff.system, name="overview"),
    path("system/settings/save/", staff.configure, name="configure"),
    path("system/users/<int:pk>/", staff.manage_user, name="manage_user"),
    path("system/tickets/<uuid:ticket>/", support.thread, {"staff": True}, name="staff_ticket"),
    path("system/<str:section>/", staff.system, name="system"),
]
