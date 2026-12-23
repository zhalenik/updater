from django import template
from django.utils.html import format_html

register = template.Library()


@register.simple_tag
def icon(name, size=20):
    return format_html(
        '<svg width="{}" height="{}" class="icon" aria-hidden="true"><use href="#i-{}"></use></svg>',
        size,
        size,
        name,
    )


@register.filter
def status(value):
    return {
        "user.login": "Вход",
        "user.logout": "Выход",
        "user.registered": "Регистрация",
        "connection.active": "Филиал подключён",
        "connection.disabled": "Филиал отключён",
        "connection.checked": "Доступ проверен",
        "connection.error": "Ошибка подключения",
        "run.upload": "Загрузка файла",
        "upload.invalid": "Ошибка чтения",
        "run.review": "Сверка",
        "run.queued": "Запуск",
        "run.done": "Готово",
        "run.failed": "Ошибка",
        "run.uncertain": "Нужна проверка",
        "run.cancelled": "Отмена",
        "run.partial": "Частично",
        "run.expired": "Срок истёк",
        "support.message": "Обращение",
        "support.reply": "Ответ",
        "support.bot": "Ответ AI-помощника",
        "support.handoff": "Вызов сотрудника",
        "support.take": "Сотрудник подключился",
        "configuration.ai": "Бюджет AI",
        "ai.support.error": "Ошибка AI в поддержке",
        "ai.consent": "Передача документа в AI",
        "ai.ready": "Таблица распознана",
        "ai.restore": "Возврат к Excel",
        "ai.document.error": "Ошибка AI при разборе",
        "tokens.order": "Заявка на токены",
        "tokens.withdraw": "Заявка отозвана",
        "tokens.hold": "Резерв токенов",
        "tokens.settle": "Расчёт за запуск",
        "tokens.credit": "Пополнение токенов",
        "admin.tokens.grant": "Выданы токены",
        "admin.tokens.decline": "Заявка на токены отклонена",
        "support.close": "Обращение закрыто",
        "sms.sent": "Запрос SMS",
        "sms.error": "Ошибка SMS",
        "smtp.sent": "Письмо отправлено",
        "smtp.error": "Ошибка SMTP",
        "labels.catalog": "Загрузка каталога",
        "labels.error": "Ошибка загрузки каталога",
        "labels.export": "Экспорт ценников",
        "labels.save": "Шаблон сохранён",
        "labels.delete": "Шаблон удалён",
        "run.index": "Индексация цен",
        "run.fields": "Выбор полей обновления",
        "run.pricing": "Расчёт цены продажи",
        "billing.simulated": "Продление",
        "branch.selected": "Выбор филиала",
        "market.frozen": "Заморозка",
        "market.uninstalled": "Отключение",
        "system.error": "Ошибка приложения",
    }.get(value, value)
