import pytest
from datetime import datetime
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

from django.urls import reverse
from django.utils import timezone

from core.models import (
    CRMRole,
    EventCommunication,
    EventDocument,
    EventExpense,
    ExpenseCategory,
    EventOutcome,
    EventRisk,
    EventTask,
    EventTimelineItem,
    EventVendor,
    TeamMemberProfile,
    Vendor,
)


def login_user(client, django_user_model, **profile_flags):
    user = django_user_model.objects.create_user(username="workflow_user", password="TestPass123!")
    defaults = {
        "role": CRMRole.PROJECT_MANAGER,
        "can_view_finance": False,
        "can_view_clients": True,
        "can_view_analytics": False,
        "can_manage_system": False,
    }
    defaults.update(profile_flags)
    TeamMemberProfile.objects.create(user=user, **defaults)
    client.force_login(user)
    return user


@pytest.mark.django_db
def test_nested_task_create_opens_task_with_event_context(client, django_user_model, crm_objects):
    """Создание задачи открывает её карточку с возвратом в мероприятие."""
    login_user(client, django_user_model)
    event = crm_objects["event"]
    catering_category = ExpenseCategory.objects.create(name="Кейтеринг")

    response = client.post(
        f"{reverse('core:event_task_create', kwargs={'event_pk': event.pk})}?return_tab=tasks",
        {
            "title": "Проверить монтаж",
            "description": "Контрольный созвон с площадкой",
            "deadline_offset_days": "0",
            "status": EventTask.Status.TODO,
            "return_tab": "tasks",
        },
    )
    task = event.tasks.get(title="Проверить монтаж")

    assert task.event == event
    assert response.status_code == 302
    assert response.url == f"{reverse('core:task_detail', kwargs={'pk': task.pk})}?return_tab=tasks"


@pytest.mark.django_db
def test_nested_task_update_returns_to_tasks_tab(client, django_user_model, crm_objects):
    """Редактирование задачи из карточки мероприятия возвращает на вкладку задач."""
    login_user(client, django_user_model)
    task = crm_objects["task"]

    response = client.post(
        f"{reverse('core:task_update', kwargs={'pk': task.pk})}?return_tab=tasks",
        {
            "event": task.event.pk,
            "title": "Подготовить обновлённый бриф",
            "description": "Обновить вводные по проекту",
            "deadline_offset_days": "0",
            "status": EventTask.Status.IN_PROGRESS,
            "return_tab": "tasks",
        },
    )
    task.refresh_from_db()

    assert task.title == "Подготовить обновлённый бриф"
    assert task.status == EventTask.Status.IN_PROGRESS
    assert response.status_code == 302
    assert response.url == f"{reverse('core:event_detail', kwargs={'pk': task.event.pk})}?tab=tasks#event-tabs"


@pytest.mark.django_db
def test_nested_timeline_create_returns_to_timeline_tab(client, django_user_model, crm_objects):
    """Создание блока тайминга из карточки мероприятия возвращает на вкладку тайминга."""
    login_user(client, django_user_model)
    event = crm_objects["event"]

    response = client.post(
        f"{reverse('core:event_timeline_create', kwargs={'event_pk': event.pk})}?return_tab=timeline",
        {
            "event": event.pk,
            "time": "10:30",
            "block": "Регистрация гостей",
            "description": "Встреча гостей и выдача бейджей",
            "responsible": "Координатор",
            "return_tab": "timeline",
        },
    )
    item = event.timeline_items.get(block="Регистрация гостей")

    assert item.event == event
    assert item.time.strftime("%H:%M") == "10:30"
    assert item.responsible == "Координатор"
    assert response.status_code == 302
    assert response.url == f"{reverse('core:event_detail', kwargs={'pk': event.pk})}?tab=timeline#event-tabs"


@pytest.mark.django_db
def test_nested_timeline_update_returns_to_timeline_tab(client, django_user_model, crm_objects):
    """Редактирование блока тайминга возвращает на вкладку тайминга."""
    login_user(client, django_user_model)
    item = EventTimelineItem.objects.create(
        event=crm_objects["event"],
        time="09:00",
        block="Сбор команды",
        description="Подготовка площадки",
        responsible="Продюсер",
    )

    response = client.post(
        f"{reverse('core:event_timeline_update', kwargs={'pk': item.pk})}?return_tab=timeline",
        {
            "event": item.event.pk,
            "time": "11:15",
            "block": "Открытие",
            "description": "Приветственное слово",
            "responsible": "Ведущий",
            "return_tab": "timeline",
        },
    )
    item.refresh_from_db()

    assert item.time.strftime("%H:%M") == "11:15"
    assert item.block == "Открытие"
    assert item.description == "Приветственное слово"
    assert response.status_code == 302
    assert response.url == f"{reverse('core:event_detail', kwargs={'pk': item.event.pk})}?tab=timeline#event-tabs"


@pytest.mark.django_db
def test_timeline_delete_returns_to_timeline_tab(client, django_user_model, crm_objects):
    """Удаление блока тайминга возвращает на вкладку тайминга."""
    login_user(client, django_user_model, can_manage_system=True)
    item = EventTimelineItem.objects.create(
        event=crm_objects["event"],
        time="09:00",
        block="Сбор команды",
    )

    response = client.post(
        reverse("core:event_timeline_delete", kwargs={"pk": item.pk}),
    )

    assert not EventTimelineItem.objects.filter(pk=item.pk).exists()
    assert response.status_code == 302
    assert response.url == f"{reverse('core:event_detail', kwargs={'pk': crm_objects['event'].pk})}?tab=timeline#event-tabs"


@pytest.mark.django_db
def test_task_delete_returns_to_tasks_tab_for_event_manager(client, django_user_model, crm_objects):
    """Пользователь с системным правом может удалить задачу и вернуться на вкладку задач."""
    login_user(client, django_user_model, can_manage_system=True)
    task = crm_objects["task"]

    response = client.post(
        f"{reverse('core:task_delete', kwargs={'pk': task.pk})}?return_tab=tasks",
    )

    assert not EventTask.objects.filter(pk=task.pk).exists()
    assert response.status_code == 302
    assert response.url == f"{reverse('core:event_detail', kwargs={'pk': task.event.pk})}?tab=tasks#event-tabs"


@pytest.mark.django_db
def test_nested_risk_create_returns_to_risks_tab(client, django_user_model, crm_objects):
    """Создание риска из карточки мероприятия возвращает на вкладку рисков."""
    login_user(client, django_user_model)
    event = crm_objects["event"]

    response = client.post(
        f"{reverse('core:event_risk_create', kwargs={'event_pk': event.pk})}?return_tab=risks",
        {
            "event": event.pk,
            "description": "Площадка может задержать монтаж",
            "probability": EventRisk.Probability.HIGH,
            "plan_b": "Перенести монтаж на резервную площадку",
            "return_tab": "risks",
        },
    )
    risk = event.risks.get(description="Площадка может задержать монтаж")

    assert risk.event == event
    assert risk.probability == EventRisk.Probability.HIGH
    assert risk.plan_b == "Перенести монтаж на резервную площадку"
    assert response.status_code == 302
    assert response.url == f"{reverse('core:event_detail', kwargs={'pk': event.pk})}?tab=risks#event-tabs"


@pytest.mark.django_db
def test_nested_risk_update_returns_to_risks_tab(client, django_user_model, crm_objects):
    """Редактирование риска из карточки мероприятия возвращает на вкладку рисков."""
    login_user(client, django_user_model)
    risk = EventRisk.objects.create(
        event=crm_objects["event"],
        description="Сбой доставки оборудования",
        probability=EventRisk.Probability.MEDIUM,
        plan_b="Подготовить резервный транспорт",
    )

    response = client.post(
        f"{reverse('core:event_risk_update', kwargs={'pk': risk.pk})}?return_tab=risks",
        {
            "event": risk.event.pk,
            "description": "Сбой доставки обновлённого оборудования",
            "probability": EventRisk.Probability.LOW,
            "plan_b": "Использовать локального поставщика",
            "return_tab": "risks",
        },
    )
    risk.refresh_from_db()

    assert risk.description == "Сбой доставки обновлённого оборудования"
    assert risk.probability == EventRisk.Probability.LOW
    assert risk.plan_b == "Использовать локального поставщика"
    assert response.status_code == 302
    assert response.url == f"{reverse('core:event_detail', kwargs={'pk': risk.event.pk})}?tab=risks#event-tabs"


@pytest.mark.django_db
def test_risk_delete_returns_to_risks_tab(client, django_user_model, crm_objects):
    """Удаление риска возвращает системного пользователя на вкладку рисков."""
    user = django_user_model.objects.create_user(username="risk_admin", password="TestPass123!")
    TeamMemberProfile.objects.create(
        user=user,
        role=CRMRole.ADMIN,
        can_manage_events=True,
        can_manage_system=True,
    )
    client.force_login(user)
    risk = EventRisk.objects.create(
        event=crm_objects["event"],
        description="Удаляемый риск",
        probability=EventRisk.Probability.LOW,
    )

    response = client.post(reverse("core:event_risk_delete", kwargs={"pk": risk.pk}))

    assert not EventRisk.objects.filter(pk=risk.pk).exists()
    assert response.status_code == 302
    assert response.url == f"{reverse('core:event_detail', kwargs={'pk': crm_objects['event'].pk})}?tab=risks#event-tabs"


@pytest.mark.django_db
def test_nested_outcome_create_returns_to_outcome_tab(client, django_user_model, crm_objects):
    """Создание итогов из карточки мероприятия возвращает на вкладку итогов."""
    login_user(client, django_user_model, can_view_finance=True)
    event = crm_objects["event"]

    response = client.post(
        f"{reverse('core:event_outcome_create', kwargs={'event_pk': event.pk})}?return_tab=outcome",
        {
            "event": event.pk,
            "client_feedback": "Клиент отметил точную организацию программы",
            "final_profit": "125000.00",
            "lessons_learned": "Закладывать больше времени на монтаж",
            "media_links": "https://example.com/event-media",
            "project_rating": "5",
            "return_tab": "outcome",
        },
    )
    outcome = event.outcome

    assert outcome.event == event
    assert outcome.final_profit == Decimal("125000.00")
    assert outcome.project_rating == 5
    assert response.status_code == 302
    assert response.url == f"{reverse('core:event_detail', kwargs={'pk': event.pk})}?tab=outcome#event-tabs"


@pytest.mark.django_db
def test_nested_outcome_update_returns_to_outcome_tab(client, django_user_model, crm_objects):
    """Мероприятие закреплено, сохранение и отмена возвращают во вкладку итогов с фильтрами."""
    login_user(client, django_user_model, can_view_finance=True)
    event = crm_objects["event"]
    other_event = type(event).objects.create(client=event.client, date=event.date)
    outcome = EventOutcome.objects.create(
        event=event,
        client_feedback="Хорошая работа",
        final_profit=90000,
        lessons_learned="Согласовывать тайминг заранее",
        project_rating=4,
    )
    url = reverse("core:event_outcome_update", args=[outcome.pk])
    filters = "task_filter=overdue"
    expected_return = f"{reverse('core:event_detail', args=[event.pk])}?tab=outcome&{filters}#event-tabs"
    response = client.get(url, {"event_filters": filters})
    assert response.context["form"].fields["event"].disabled
    assert response.context["cancel_url"] == expected_return

    response = client.post(
        url,
        {
            "event": other_event.pk,
            "client_feedback": "Клиент рекомендовал нас партнёрам",
            "final_profit": "110000.00",
            "lessons_learned": "Сохранить текущий процесс согласований",
            "media_links": "https://example.com/final-materials",
            "project_rating": "5",
            "event_filters": filters,
            "return_tab": "tasks",
        },
    )
    outcome.refresh_from_db()

    assert outcome.event_id == event.pk
    assert outcome.client_feedback == "Клиент рекомендовал нас партнёрам"
    assert outcome.final_profit == Decimal("110000.00")
    assert outcome.project_rating == 5
    assert response.status_code == 302
    assert response.url == expected_return


@pytest.mark.django_db
def test_outcome_delete_returns_to_outcome_tab(client, django_user_model, crm_objects):
    """Удаление итогов возвращает системного пользователя на вкладку итогов."""
    user = django_user_model.objects.create_user(username="outcome_admin", password="TestPass123!")
    TeamMemberProfile.objects.create(
        user=user,
        role=CRMRole.ADMIN,
        can_manage_events=True,
        can_manage_system=True,
    )
    client.force_login(user)
    outcome = EventOutcome.objects.create(event=crm_objects["event"], project_rating=4)

    url = reverse("core:event_outcome_delete", args=[outcome.pk])
    filters = "task_filter=overdue"
    expected_return = f"{reverse('core:event_detail', args=[outcome.event_id])}?tab=outcome&{filters}#event-tabs"
    confirmation = client.get(url, {"event_filters": filters})
    assert confirmation.context["cancel_url"] == expected_return
    assert EventOutcome.objects.filter(pk=outcome.pk).exists()

    response = client.post(url, {"event_filters": filters})
    assert not EventOutcome.objects.filter(pk=outcome.pk).exists()
    assert response.status_code == 302
    assert response.url == expected_return


@pytest.mark.django_db
def test_outcome_shows_web_links_separately_and_preserves_notes(client, django_user_model, crm_objects):
    login_user(client, django_user_model)
    event = crm_objects["event"]
    EventOutcome.objects.create(
        event=event,
        client_feedback="Отметили площадку\nПоблагодарили команду",
        media_links=(
            "https://example.com/photos?album=1&team=2\n\n"
            "  http://example.com/video\n"
            " ftp://example.com/old\n"
            "Съёмка <у подрядчика>"
        ),
    )

    response = client.get(reverse("core:event_detail", args=[event.pk]), {"tab": "outcome"})

    assert response.status_code == 200
    html = response.content.decode()
    assert 'href="https://example.com/photos?album=1&amp;team=2"' in html
    assert 'href="http://example.com/video"' in html
    assert 'href="ftp://example.com/old"' not in html
    assert "ftp://example.com/old</li>" in html
    assert "Съёмка &lt;у подрядчика&gt;" in html
    assert "Отметили площадку<br>Поблагодарили команду" in html


@pytest.mark.django_db
def test_task_status_quick_action_updates_status_and_returns_to_tasks_tab(client, django_user_model, crm_objects):
    """Быстрое действие карточки меняет статус задачи и возвращает на вкладку задач."""
    login_user(client, django_user_model)
    task = crm_objects["task"]

    response = client.post(
        reverse("core:task_status_update", kwargs={"pk": task.pk}),
        {"status": EventTask.Status.IN_PROGRESS},
    )
    task.refresh_from_db()

    assert task.status == EventTask.Status.IN_PROGRESS
    assert response.status_code == 302
    assert response.url == f"{reverse('core:event_detail', kwargs={'pk': task.event.pk})}?tab=tasks#event-tabs"


@pytest.mark.django_db
def test_task_status_quick_action_ignores_invalid_status(client, django_user_model, crm_objects):
    """Невалидный быстрый статус не меняет задачу."""
    login_user(client, django_user_model)
    task = crm_objects["task"]
    original_status = task.status

    response = client.post(
        reverse("core:task_status_update", kwargs={"pk": task.pk}),
        {"status": "not_a_real_status"},
    )
    task.refresh_from_db()

    assert task.status == original_status
    assert response.status_code == 302
    assert response.url == f"{reverse('core:event_detail', kwargs={'pk': task.event.pk})}?tab=tasks#event-tabs"


@pytest.mark.django_db
def test_event_vendor_status_quick_action_updates_status_and_returns_to_vendors_tab(
    client,
    django_user_model,
    crm_objects,
):
    """Быстрое действие карточки меняет статус подрядчика и возвращает на вкладку подрядчиков."""
    login_user(client, django_user_model)
    assignment = crm_objects["event_vendor"]

    response = client.post(
        reverse("core:event_vendor_status_update", kwargs={"pk": assignment.pk}),
        {"status": EventVendor.Status.APPROVED},
    )
    assignment.refresh_from_db()

    assert assignment.status == EventVendor.Status.APPROVED
    assert response.status_code == 302
    assert response.url == f"{reverse('core:event_detail', kwargs={'pk': assignment.event.pk})}?tab=vendors#event-tabs"


@pytest.mark.django_db
def test_event_vendor_status_quick_action_ignores_invalid_status(client, django_user_model, crm_objects):
    """Невалидный быстрый статус не меняет назначение подрядчика."""
    login_user(client, django_user_model)
    assignment = crm_objects["event_vendor"]
    original_status = assignment.status

    response = client.post(
        reverse("core:event_vendor_status_update", kwargs={"pk": assignment.pk}),
        {"status": "not_a_real_status"},
    )
    assignment.refresh_from_db()

    assert assignment.status == original_status
    assert response.status_code == 302
    assert response.url == f"{reverse('core:event_detail', kwargs={'pk': assignment.event.pk})}?tab=vendors#event-tabs"


@pytest.mark.django_db
def test_nested_expense_create_returns_to_expenses_tab(client, django_user_model, crm_objects):
    """Создание расхода из карточки мероприятия возвращает на вкладку расходов."""
    login_user(client, django_user_model, can_view_finance=True)
    event = crm_objects["event"]
    catering_category = ExpenseCategory.objects.create(name="Кейтеринг")

    response = client.post(
        f"{reverse('core:event_expense_create', kwargs={'event_pk': event.pk})}?return_tab=expenses",
        {
            "category": catering_category.pk,
            "vendor_name": "Food Team",
            "amount": "45000.00",
            "paid_amount": "15000.00",
            "payment_status": EventExpense.PaymentStatus.PARTIAL,
            "return_tab": "expenses",
        },
    )
    expense = event.expenses.get(category__name="Кейтеринг")

    assert expense.event == event
    assert expense.amount == Decimal("45000.00")
    assert expense.paid_amount == Decimal("15000.00")
    assert response.status_code == 302
    assert response.url == f"{reverse('core:event_detail', kwargs={'pk': event.pk})}?tab=expenses#event-tabs"


@pytest.mark.django_db
def test_nested_expense_update_returns_to_expenses_tab(client, django_user_model, crm_objects):
    """Редактирование расхода из карточки мероприятия возвращает на вкладку расходов."""
    login_user(client, django_user_model, can_view_finance=True)
    expense = crm_objects["expense"]
    updated_category = ExpenseCategory.objects.create(name="Площадка обновлена")

    response = client.post(
        f"{reverse('core:event_expense_update', kwargs={'pk': expense.pk})}?return_tab=expenses",
        {
            "event": expense.event.pk,
            "category": updated_category.pk,
            "vendor_name": "Venue Team",
            "amount": "65000.00",
            "paid_amount": "25000.00",
            "payment_status": EventExpense.PaymentStatus.PAID,
            "return_tab": "expenses",
        },
    )
    expense.refresh_from_db()

    assert expense.category.name == "Площадка обновлена"
    assert expense.amount == Decimal("65000.00")
    assert expense.paid_amount == Decimal("25000.00")
    assert expense.payment_status == EventExpense.PaymentStatus.PARTIAL
    assert response.status_code == 302
    assert response.url == f"{reverse('core:event_detail', kwargs={'pk': expense.event.pk})}?tab=expenses#event-tabs"


@pytest.mark.django_db
def test_duplicate_expense_requires_confirmation_for_same_vendor(client, django_user_model, crm_objects):
    """Повторный расход для того же подрядчика требует отдельного подтверждения."""
    login_user(client, django_user_model, can_view_finance=True)
    event = crm_objects["event"]
    event_vendor = crm_objects["event_vendor"]
    category = ExpenseCategory.objects.create(name="Техника")
    EventExpense.objects.create(
        event=event,
        category=category,
        vendor_assignment=event_vendor,
        amount=Decimal("50000.00"),
    )
    create_url = f"{reverse('core:event_expense_create', kwargs={'event_pk': event.pk})}?return_tab=expenses"
    payload = {
        "category": category.pk,
        "vendor_assignment": event_vendor.pk,
        "amount": "60000.00",
        "paid_amount": "0",
        "payment_status": EventExpense.PaymentStatus.PLANNED,
        "return_tab": "expenses",
    }

    response = client.post(create_url, payload)

    assert response.status_code == 200
    assert response.context["form"].show_duplicate_warning is True
    assert event.expenses.filter(vendor_assignment=event_vendor).count() == 1

    payload["confirm_duplicate"] = "1"
    response = client.post(create_url, payload)

    assert response.status_code == 302
    assert event.expenses.filter(vendor_assignment=event_vendor).count() == 2


@pytest.mark.django_db
def test_expense_delete_returns_to_expenses_tab(client, django_user_model, crm_objects):
    """Удаление расхода возвращает системного пользователя на вкладку расходов."""
    user = django_user_model.objects.create_user(username="expense_admin", password="TestPass123!")
    TeamMemberProfile.objects.create(
        user=user,
        role=CRMRole.ADMIN,
        can_view_finance=True,
        can_manage_system=True,
    )
    client.force_login(user)
    expense = crm_objects["expense"]

    response = client.post(reverse("core:event_expense_delete", kwargs={"pk": expense.pk}))

    assert not EventExpense.objects.filter(pk=expense.pk).exists()
    assert response.status_code == 302
    assert response.url == f"{reverse('core:event_detail', kwargs={'pk': crm_objects['event'].pk})}?tab=expenses#event-tabs"


@pytest.mark.django_db
def test_nested_event_vendor_create_returns_to_vendors_tab(client, django_user_model, crm_objects):
    """Создание назначения подрядчика возвращает на вкладку подрядчиков."""
    login_user(client, django_user_model, can_view_finance=True)
    event = crm_objects["event"]
    vendor = crm_objects["vendor"]
    vendor.roles = "Координатор"
    vendor.save()

    response = client.post(
        f"{reverse('core:event_vendor_create', kwargs={'event_pk': event.pk})}?return_tab=vendors",
        {
            "event": event.pk,
            "vendor": vendor.pk,
            "role": "Координатор",
            "cost": "35000.00",
            "status": EventVendor.Status.PROPOSED,
            "return_tab": "vendors",
        },
    )
    assignment = event.event_vendors.get(role="Координатор")

    assert assignment.event == event
    assert assignment.vendor == vendor
    assert assignment.cost == Decimal("35000.00")
    assert response.status_code == 302
    assert response.url == f"{reverse('core:event_detail', kwargs={'pk': event.pk})}?tab=vendors#event-tabs"


@pytest.mark.django_db
def test_nested_event_vendor_update_returns_to_vendors_tab(client, django_user_model, crm_objects):
    """Редактирование назначения подрядчика возвращает на вкладку подрядчиков."""
    login_user(client, django_user_model, can_view_finance=True)
    assignment = crm_objects["event_vendor"]
    assignment.vendor.roles = "Технический координатор"
    assignment.vendor.save()

    response = client.post(
        f"{reverse('core:event_vendor_update', kwargs={'pk': assignment.pk})}?return_tab=vendors",
        {
            "event": assignment.event.pk,
            "vendor": assignment.vendor.pk,
            "role": "Технический координатор",
            "cost": "65000.00",
            "status": EventVendor.Status.APPROVED,
            "return_tab": "vendors",
        },
    )
    assignment.refresh_from_db()

    assert assignment.role == "Технический координатор"
    assert assignment.cost == Decimal("65000.00")
    assert assignment.status == EventVendor.Status.APPROVED
    assert response.status_code == 302
    assert response.url == f"{reverse('core:event_detail', kwargs={'pk': assignment.event.pk})}?tab=vendors#event-tabs"


@pytest.mark.django_db
def test_event_vendor_delete_returns_to_vendors_tab(client, django_user_model, crm_objects):
    """Удаление назначения подрядчика возвращает на вкладку подрядчиков."""
    login_user(client, django_user_model)
    assignment = crm_objects["event_vendor"]
    vendor = assignment.vendor

    response = client.post(reverse("core:event_vendor_delete", kwargs={"pk": assignment.pk}))

    assert not EventVendor.objects.filter(pk=assignment.pk).exists()
    assert Vendor.objects.filter(pk=vendor.pk).exists()
    assert response.status_code == 302
    assert response.url == f"{reverse('core:event_detail', kwargs={'pk': crm_objects['event'].pk})}?tab=vendors#event-tabs"


@pytest.mark.django_db
def test_nested_communication_create_returns_to_communications_tab(client, django_user_model, crm_objects):
    """Создание коммуникации из карточки мероприятия возвращает на вкладку коммуникаций."""
    user = login_user(client, django_user_model)
    event = crm_objects["event"]
    other_event = type(event).objects.create(client=event.client, date=event.date)
    url = reverse('core:event_communication_create', kwargs={'event_pk': event.pk})
    filters = "task_filter=overdue&communication_filter=meeting"
    response = client.get(url, {"event_filters": filters})
    initial = response.context["form"].initial
    assert initial["communication_type"] == EventCommunication.Type.MEETING
    assert abs((initial["date"] - timezone.now()).total_seconds()) < 61

    response = client.post(
        url,
        {
            "event": other_event.pk,
            "communication_type": EventCommunication.Type.MEETING,
            "date": "2026-08-09T14:30",
            "comment": "Встреча с клиентом по финальным деталям",
            "manager": user.pk,
            "event_filters": filters,
        },
    )
    communication = event.communications.get(comment="Встреча с клиентом по финальным деталям")

    assert communication.event == event
    assert communication.communication_type == EventCommunication.Type.MEETING
    assert communication.date == timezone.make_aware(datetime(2026, 8, 9, 14, 30))
    assert communication.manager == user
    assert response.status_code == 302
    assert response.url == f"{reverse('core:event_detail', args=[event.pk])}?tab=communications&{filters}#event-tabs"


@pytest.mark.django_db
def test_nested_communication_update_returns_to_communications_tab(client, django_user_model, crm_objects):
    """Редактирование коммуникации из карточки мероприятия возвращает на вкладку коммуникаций."""
    user = login_user(client, django_user_model)
    communication = crm_objects["communication"]
    event = communication.event
    other_event = type(event).objects.create(client=event.client, date=event.date)

    response = client.post(
        f"{reverse('core:event_communication_update', kwargs={'pk': communication.pk})}?return_tab=communications",
        {
            "event": other_event.pk,
            "communication_type": EventCommunication.Type.MESSAGE,
            "date": "2026-08-09 16:00",
            "comment": "Отправлены обновлённые материалы",
            "manager": user.pk,
            "return_tab": "communications",
        },
    )
    communication.refresh_from_db()

    assert communication.event_id == event.pk
    assert communication.communication_type == EventCommunication.Type.MESSAGE
    assert communication.comment == "Отправлены обновлённые материалы"
    assert communication.manager == user
    assert response.status_code == 302
    assert response.url == f"{reverse('core:event_detail', kwargs={'pk': communication.event.pk})}?tab=communications#event-tabs"


@pytest.mark.django_db
def test_communication_staff_choices_preserve_existing_inactive_staff(client, django_user_model, crm_objects):
    login_user(client, django_user_model)
    communication = crm_objects["communication"]
    previous_staff = django_user_model.objects.create_user(username="previous_staff", is_active=False)
    outside_user = django_user_model.objects.create_user(username="outside_crm")
    communication.manager = previous_staff
    communication.save(update_fields=["manager"])
    url = reverse("core:event_communication_update", args=[communication.pk])
    values = {"communication_type": "call", "date": "2026-10-12T10:15", "comment": "Согласовали монтаж"}

    invalid = client.post(url, {**values, "manager": outside_user.pk, "date": "2026-02-31T10:15"})
    assert set(invalid.context["form"].errors) == {"date", "manager"}
    assert 'aria-describedby="id_date_error"' in invalid.content.decode()
    assert invalid.context["form"]["comment"].value() == values["comment"]
    assert client.post(url, {**values, "manager": previous_staff.pk}).status_code == 302
    communication.refresh_from_db()
    assert communication.manager_id == previous_staff.pk
    assert client.post(url, {**values, "manager": ""}).status_code == 302
    communication.refresh_from_db()
    assert communication.manager_id is None


@pytest.mark.django_db
def test_communication_filter_links_replace_type_and_keep_other_filters(client, django_user_model, crm_objects):
    user = login_user(client, django_user_model, can_manage_events=False)
    user.first_name = "Анна"
    user.last_name = "Орлова"
    user.save(update_fields=["first_name", "last_name"])
    communication = crm_objects["communication"]
    communication.manager = user
    communication.comment = "Звонок\nСогласовали время"
    communication.save(update_fields=["manager", "comment"])
    event = communication.event
    url = reverse("core:event_detail", args=[event.pk])
    filters = {"tab": "communications", "communication_filter": "call", "task_filter": "overdue"}
    response = client.get(url, filters)
    html = response.content.decode()
    assert "Анна Орлова" in html and "Звонок<br>Согласовали время" in html
    assert reverse("core:event_communication_update", args=[communication.pk]) not in html
    for option in response.context["communication_filters"]:
        assert parse_qs(urlsplit(option["url"]).query) == {
            "tab": ["communications"], "communication_filter": [option["value"]], "task_filter": ["overdue"],
        }
    assert client.get(url, {**filters, "communication_filter": "invalid"}).context["communication_filter"] == "all"


@pytest.mark.django_db
def test_nested_document_create_returns_to_documents_tab(client, django_user_model, crm_objects):
    """Создание документа из карточки мероприятия возвращает на вкладку документов."""
    login_user(client, django_user_model)
    event = crm_objects["event"]

    response = client.post(
        f"{reverse('core:event_document_create', kwargs={'event_pk': event.pk})}?return_tab=documents",
        {
            "event": event.pk,
            "document_type": EventDocument.Type.INVOICE,
            "status": EventDocument.Status.DRAFT,
            "return_tab": "documents",
        },
    )
    document = event.documents.get(document_type=EventDocument.Type.INVOICE)

    assert document.event == event
    assert document.status == EventDocument.Status.DRAFT
    assert response.status_code == 302
    assert response.url == f"{reverse('core:event_detail', kwargs={'pk': event.pk})}?tab=documents#event-tabs"


@pytest.mark.django_db
def test_nested_document_update_returns_to_documents_tab(client, django_user_model, crm_objects):
    """Редактирование документа из карточки мероприятия возвращает на вкладку документов."""
    login_user(client, django_user_model)
    document = crm_objects["document"]

    response = client.post(
        f"{reverse('core:event_document_update', kwargs={'pk': document.pk})}?return_tab=documents",
        {
            "event": document.event.pk,
            "document_type": EventDocument.Type.CONTRACT,
            "status": EventDocument.Status.SIGNED,
            "return_tab": "documents",
        },
    )
    document.refresh_from_db()

    assert document.document_type == EventDocument.Type.CONTRACT
    assert document.status == EventDocument.Status.SIGNED
    assert response.status_code == 302
    assert response.url == f"{reverse('core:event_detail', kwargs={'pk': document.event.pk})}?tab=documents#event-tabs"


@pytest.mark.django_db
def test_event_task_context_keeps_filters_through_detail_edit_and_status(client, django_user_model, crm_objects):
    from urllib.parse import parse_qs, urlsplit
    login_user(client, django_user_model, can_manage_events=True)
    event = crm_objects['event']
    task = EventTask.objects.create(event=event, title='Контекст', status='todo')
    state = 'task_filter=overdue&vendor_filter=approved'
    params = {'return_tab': 'tasks', 'event_filters': state}
    detail = client.get(reverse('core:task_detail', args=[task.pk]), params)
    assert detail.context['task_event_return_url'] == f"{reverse('core:event_detail', args=[event.pk])}?tab=tasks&{state}#event-tabs"
    edit = client.get(reverse('core:task_update', args=[task.pk]), params)
    assert edit.context['cancel_url'] == detail.context['task_event_return_url']
    response = client.post(reverse('core:task_status_update', args=[task.pk]), {**params, 'status': 'in_progress', 'return_task': '1'})
    assert parse_qs(urlsplit(response.url).query)['event_filters'] == [state]
    direct = client.post(reverse('core:task_status_update', args=[task.pk]), {**params, 'status': 'done'})
    assert direct.url == detail.context['task_event_return_url']


@pytest.mark.django_db
def test_event_return_filters_are_whitelisted(client, django_user_model, crm_objects):
    login_user(client, django_user_model, can_manage_events=True)
    task = EventTask.objects.create(event=crm_objects['event'], title='Проверка')
    response = client.post(reverse('core:task_status_update', args=[task.pk]), {
        'status': 'in_progress', 'event_filters': 'task_filter=bad&vendor_filter=approved&next=https://example.com&tab=expenses'
    })
    assert response.url == f"{reverse('core:event_detail', args=[task.event_id])}?tab=tasks&vendor_filter=approved#event-tabs"


@pytest.mark.django_db
def test_event_tab_links_keep_filter_and_allow_reset(client, django_user_model, crm_objects):
    from urllib.parse import parse_qs, urlsplit
    from html.parser import HTMLParser
    login_user(client, django_user_model, can_manage_events=True)
    response = client.get(reverse('core:event_detail', args=[crm_objects['event'].pk]), {'task_filter': 'overdue'})
    class Links(HTMLParser):
        urls = []
        def handle_starttag(self, tag, attrs):
            if tag == 'a': self.urls.append(dict(attrs).get('href', ''))
    links = Links(); links.feed(response.content.decode())
    queries = [parse_qs(urlsplit(url).query) for url in links.urls]
    assert any(q.get('tab') == ['vendors'] and q.get('task_filter') == ['overdue'] for q in queries)
    assert any(q.get('tab') == ['tasks'] and q.get('task_filter', [])[-1:] == ['all'] for q in queries)
