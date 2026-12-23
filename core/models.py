import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.models import User
from django.db import models
from django.db.models import Q
from django.utils import timezone


def trial_end():
    return timezone.now() + timedelta(days=settings.TRIAL_DAYS)


def draft_expiry():
    return timezone.now() + timedelta(hours=settings.DRAFT_HOURS)


class Account(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="account")
    until = models.DateTimeField(default=trial_end)
    trial = models.BooleanField(default=True)
    tokens = models.PositiveIntegerField(default=0)
    held_tokens = models.PositiveIntegerField(default=0)
    created = models.DateTimeField(auto_now_add=True)
    display_name = models.CharField(max_length=80, blank=True)
    last_activity = models.DateTimeField(default=timezone.now)
    active_connection = models.ForeignKey(
        "Connection", null=True, on_delete=models.SET_NULL, related_name="active_for"
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(held_tokens__lte=models.F("tokens")), name="held_within_balance"
            )
        ]

    @property
    def available_tokens(self):
        return self.tokens - self.held_tokens

    @property
    def allowed(self):
        return self.user.is_active and (self.user.is_superuser or self.until > timezone.now())


class Challenge(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created = models.DateTimeField(auto_now_add=True, db_index=True)
    number_hash = models.CharField(max_length=64, db_index=True)
    ip_hash = models.CharField(max_length=64, db_index=True)
    proof = models.CharField(max_length=64, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    action = models.CharField(max_length=12)
    used = models.BooleanField(default=False)
    documents = models.JSONField(default=dict)


class Acceptance(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    document = models.CharField(max_length=40)
    version = models.CharField(max_length=64)
    content = models.TextField()
    accepted = models.DateTimeField(auto_now_add=True)
    challenge = models.UUIDField()
    source = models.CharField(max_length=64)
    via = models.CharField(default="sms", max_length=16)


class Limit(models.Model):
    key = models.CharField(max_length=64, primary_key=True)
    count = models.IntegerField(default=0)
    expires = models.DateTimeField(db_index=True)


class Configuration(models.Model):
    # Mutable settings never go to templates unfiltered.
    key = models.CharField(primary_key=True, max_length=32)
    value = models.BinaryField()
    changed = models.DateTimeField(auto_now=True)


class Connection(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="connections")
    company = models.PositiveBigIntegerField()
    title = models.CharField(max_length=180)
    mode = models.CharField(max_length=16)
    credential = models.BinaryField(default=bytes)
    permissions = models.JSONField(default=dict)
    state = models.CharField(max_length=18, default="active")
    created = models.DateTimeField(auto_now_add=True)
    checked = models.DateTimeField(auto_now=True)
    generation = models.PositiveIntegerField(default=1)
    actor = models.CharField(max_length=24, blank=True)
    application = models.CharField(max_length=24, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "company"], name="user_company"),
            models.UniqueConstraint(
                fields=["company", "application"],
                condition=Q(mode="market", state="active"),
                name="one_active_install",
            ),
        ]


class Installation(models.Model):
    company = models.PositiveBigIntegerField(primary_key=True)
    generation = models.PositiveIntegerField(default=0)
    status = models.CharField(default="", max_length=24)
    updated = models.DateTimeField(auto_now=True)


class MarketIntent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    data = models.BinaryField()
    created = models.DateTimeField(auto_now_add=True)
    used = models.BooleanField(default=False)


class Run(models.Model):
    class State(models.TextChoices):
        PREPARING = "preparing", "Ожидает сверки"
        READING = "reading", "Читаем каталог"
        REVIEW = "review", "На проверке"
        QUEUED = "queued", "В очереди"
        RUNNING = "running", "Выполняется"
        DONE = "done", "Готово"
        PARTIAL = "partial", "Частично"
        FAILED = "failed", "Ошибка"
        UNCERTAIN = "uncertain", "Требует сверки"
        CANCELLED = "cancelled", "Отменено"
        EXPIRED = "expired", "Черновик удалён"

    class Kind(models.TextChoices):
        PRICE = "price", "Обновление цен"
        RECEIPT = "receipt", "Приёмка"
        ROLLBACK = "rollback", "Откат операции"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="runs")
    connection = models.ForeignKey(Connection, on_delete=models.PROTECT, related_name="runs")
    generation = models.PositiveIntegerField()
    branch = models.CharField(max_length=180)
    company = models.PositiveBigIntegerField()
    kind = models.CharField(max_length=12, choices=Kind.choices)
    rollback_of = models.ForeignKey("self", on_delete=models.SET_NULL, null=True, related_name="rollbacks")
    state = models.CharField(max_length=20, choices=State.choices, default=State.PREPARING, db_index=True)
    filename = models.CharField(max_length=160)
    file_hash = models.CharField(max_length=64, blank=True)
    size = models.PositiveIntegerField(default=0)
    revision = models.PositiveIntegerField(default=1)
    warehouse = models.PositiveBigIntegerField(null=True)
    warehouse_name = models.CharField(max_length=160, blank=True)
    invoice = models.CharField(max_length=100, blank=True)
    document = models.CharField(max_length=32, blank=True)
    submitting = models.BooleanField(default=False)
    receipt_removed = models.BooleanField(default=False)
    rollback_meta = models.JSONField(default=dict)
    fingerprint = models.CharField(max_length=64, blank=True, db_index=True)
    pricing = models.JSONField(default=dict)
    indexed = models.BooleanField(default=False)
    ai_mode = models.BooleanField(default=False)
    ai_status = models.CharField(max_length=16, blank=True)
    ai_reserved = models.PositiveIntegerField(default=0)
    ai_charged = models.PositiveIntegerField(default=0)
    write_fields = models.JSONField(default=list)
    storages = models.JSONField(default=list)
    selection = models.JSONField(default=dict)
    notes = models.JSONField(default=list)
    stats = models.JSONField(default=dict)
    total = models.PositiveIntegerField(default=0)
    processed = models.PositiveIntegerField(default=0)
    succeeded = models.PositiveIntegerField(default=0)
    failed = models.PositiveIntegerField(default=0)
    message = models.CharField(max_length=400, blank=True)
    stop = models.BooleanField(default=False)
    created = models.DateTimeField(auto_now_add=True, db_index=True)
    started = models.DateTimeField(null=True)
    updated = models.DateTimeField(default=timezone.now)
    expires = models.DateTimeField(default=draft_expiry)
    finished = models.DateTimeField(null=True)

    class Meta:
        ordering = ["-created"]
        constraints = [
            models.UniqueConstraint(
                fields=["company"],
                condition=Q(state__in=["queued", "running"]),
                name="one_writer_per_branch",
            ),
            models.UniqueConstraint(
                fields=["rollback_of"],
                condition=Q(state__in=["preparing", "reading", "review", "queued", "running", "done"]),
                name="one_active_or_completed_rollback",
            ),
        ]
        indexes = [
            models.Index(fields=["user", "-created"]),
            models.Index(fields=["company", "kind", "file_hash"]),
        ]

    @property
    def active(self):
        return self.state in {"preparing", "reading", "queued", "running"}

    @property
    def can_reverse(self):
        if not self.finished or not self.started or not self.succeeded:
            return False
        return self.kind == "price" or (
            self.kind == "receipt" and self.state == "done" and bool(self.document)
        )

    @property
    def progress(self):
        if not self.total:
            return 0
        return min(100, int(100 * self.processed / self.total))


class Draft(models.Model):
    run = models.OneToOneField(Run, on_delete=models.CASCADE, primary_key=True, related_name="draft")
    workbook = models.BinaryField()
    reference = models.BinaryField(default=bytes)


class Line(models.Model):
    run = models.ForeignKey(Run, on_delete=models.CASCADE, related_name="lines")
    sheet = models.CharField(max_length=80)
    row = models.PositiveIntegerField()
    seq = models.PositiveIntegerField()
    group = models.CharField(max_length=18)
    selected = models.BooleanField(default=False)
    excluded = models.BooleanField(default=False)
    method = models.CharField(max_length=16, blank=True)
    good = models.PositiveBigIntegerField(null=True)
    title = models.CharField(max_length=250, blank=True)
    source = models.JSONField(default=dict)
    candidates = models.JSONField(default=list)
    before = models.JSONField(default=dict)
    after = models.JSONField(default=dict)
    observed = models.JSONField(default=dict)
    new_item = models.JSONField(default=dict)
    manual_values = models.JSONField(default=dict)
    note = models.CharField(max_length=400, blank=True)
    state = models.CharField(max_length=16, default="review")
    changed = models.DateTimeField(null=True)
    created_good = models.BooleanField(default=False)
    ai_used = models.BooleanField(default=False)

    class Meta:
        ordering = ["seq"]
        constraints = [models.UniqueConstraint(fields=["run", "seq"], name="line_order")]
        indexes = [
            models.Index(fields=["run", "group"]),
            models.Index(fields=["run", "selected", "state"]),
            models.Index(fields=["run", "good"]),
        ]


class Payment(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="payments")
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created = models.DateTimeField(auto_now_add=True)
    amount = models.PositiveIntegerField()
    method = models.CharField(max_length=16, default="yoomoney_stub")
    start = models.DateTimeField()
    end = models.DateTimeField()
    request_id = models.UUIDField(unique=True)


class Event(models.Model):
    created = models.DateTimeField(auto_now_add=True, db_index=True)
    user = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name="events")
    run = models.ForeignKey(Run, null=True, on_delete=models.SET_NULL)
    code = models.CharField(max_length=64, db_index=True)
    level = models.CharField(max_length=12, default="info")
    details = models.CharField(max_length=400, blank=True)

    class Meta:
        ordering = ["-created", "-id"]


class Ticket(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="tickets")
    subject = models.CharField(max_length=110)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(default=timezone.now, db_index=True)
    closed = models.BooleanField(default=False)
    unread_user = models.BooleanField(default=False)
    unread_team = models.BooleanField(default=True)
    route = models.CharField(max_length=16, default="team", db_index=True)
    bot_started = models.DateTimeField(null=True)
    bot_reason = models.CharField(max_length=100, blank=True)
    ai_consent = models.DateTimeField(null=True)

    run = models.ForeignKey(Run, on_delete=models.SET_NULL, null=True)

    class Meta:
        ordering = ["-updated"]

    @property
    def waiting_bot(self):
        return not self.closed and self.route in {"pending", "responding"}

    @property
    def bot(self):
        return self.waiting_bot or (not self.closed and self.route == "answered")


class Message(models.Model):
    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="messages")
    author = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    body = models.TextField()
    staff = models.BooleanField(default=False)
    assistant = models.BooleanField(default=False)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]


class Mail(models.Model):
    message = models.OneToOneField(Message, on_delete=models.CASCADE)
    state = models.CharField(max_length=16, default="queued")
    attempts = models.PositiveSmallIntegerField(default=0)
    due = models.DateTimeField(default=timezone.now)
    sent = models.DateTimeField(null=True)


class Heartbeat(models.Model):
    name = models.CharField(max_length=32, primary_key=True)
    at = models.DateTimeField(default=timezone.now)


class ApiSlot(models.Model):
    name = models.CharField(max_length=24, primary_key=True)
    available = models.DateTimeField(default=timezone.now)


class FilePolicy(models.Model):
    days = models.PositiveSmallIntegerField(default=365)
    megabytes = models.PositiveSmallIntegerField(default=12)
    changed = models.DateTimeField(auto_now=True)


class Original(models.Model):
    run = models.OneToOneField(Run, on_delete=models.CASCADE, primary_key=True, related_name="original")
    ciphertext = models.BinaryField()
    expires = models.DateTimeField(db_index=True)


class LabelTemplate(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="label_templates")
    name = models.CharField(max_length=60)
    content = models.JSONField(default=dict)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated"]
        constraints = [models.UniqueConstraint(fields=["user", "name"], name="template_by_name")]


class PrintCatalog(models.Model):
    connection = models.OneToOneField(Connection, on_delete=models.CASCADE, primary_key=True)
    generation = models.PositiveIntegerField()
    token = models.UUIDField(default=uuid.uuid4, unique=True)
    state = models.CharField(max_length=12, default="queued", db_index=True)
    message = models.CharField(max_length=200, blank=True)
    snapshot = models.BinaryField(default=bytes)
    updated = models.DateTimeField(default=timezone.now)
    expires = models.DateTimeField(default=draft_expiry, db_index=True)


class AIConfig(models.Model):
    support = models.BooleanField(default=True)
    documents = models.BooleanField(default=False)
    day_cents = models.PositiveIntegerField(default=8)
    month_cents = models.PositiveIntegerField(default=50)
    changed = models.DateTimeField(auto_now=True)


class AIRequest(models.Model):
    created = models.DateTimeField(default=timezone.now, db_index=True)
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="ai_requests")
    run = models.ForeignKey(Run, on_delete=models.SET_NULL, null=True)
    kind = models.CharField(max_length=12, db_index=True)
    state = models.CharField(max_length=12, default="reserved")
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    # Upper estimate at peak prices, in millionths of a US dollar.
    units = models.PositiveIntegerField()
    duration_ms = models.PositiveIntegerField(default=0)


class TokenOrder(models.Model):
    """Test checkout. Only a separate owner action can credit the account."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="token_orders")
    created = models.DateTimeField(auto_now_add=True)
    amount = models.PositiveIntegerField()
    state = models.CharField(default="pending", max_length=12)
    decided = models.DateTimeField(null=True)

    class Meta:
        ordering = ["-created"]
        constraints = [
            models.UniqueConstraint(
                fields=["user"], condition=Q(state="pending"), name="one_token_request"
            ),
            models.CheckConstraint(condition=Q(amount__gt=0, amount__lte=100000), name="token_order_range"),
        ]


class TokenEntry(models.Model):
    """One credit per checkout, one debit per confirmed run, retained after history expiry."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="token_entries")
    actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="+")
    run = models.OneToOneField(Run, on_delete=models.SET_NULL, null=True)
    order = models.OneToOneField(TokenOrder, on_delete=models.SET_NULL, null=True)
    created = models.DateTimeField(auto_now_add=True)
    delta = models.IntegerField()
    balance = models.PositiveIntegerField()

    class Meta:
        ordering = ["-created"]
        constraints = [
            models.CheckConstraint(condition=~Q(delta=0), name="nonzero_token_entry"),
        ]
