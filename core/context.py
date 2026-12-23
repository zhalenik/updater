from django.conf import settings
from django.utils import timezone

from .models import Account, Connection, Ticket


def shared(request):
    result = {
        "version": settings.VERSION,
        "trial_days": settings.TRIAL_DAYS,
        "price": settings.MONTHLY_PRICE,
        "support_email": settings.SUPPORT_EMAIL,
        "host": settings.PUBLIC_HOST,
        "year": timezone.localdate().year,
    }
    if request.path in ("/", "/app/", "/app/receipt/", "/system/settings/"):
        from .archive import policy

        result["file_policy"] = policy()
    if getattr(request, "user", None) and request.user.is_authenticated:
        account = Account.objects.select_related("user").filter(user=request.user).first()
        if not account:
            return result
        request.user.account = account
        if settings.AI_ENABLED:
            from .deepseek import config

            ai = config()
            result["support_ai"] = bool(ai.support and ai.day_cents and ai.month_cents)
            result["document_ai"] = bool(ai.documents and ai.day_cents and ai.month_cents)
        all_branches = list(
            Connection.objects.filter(user=request.user, state="active")
            .defer("credential")
            .order_by("title")
        )
        current = next((c for c in all_branches if c.pk == account.active_connection_id), None)
        result.update(
            account=account,
            all_branches=all_branches,
            branch=current,
            actor_name=account.display_name or request.user.username,
            unread=Ticket.objects.filter(user=request.user, unread_user=True).count(),
        )
        if request.user.is_superuser:
            result["staff_unread"] = Ticket.objects.filter(unread_team=True).count()
    return result
