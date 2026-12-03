import pytest
from datetime import timedelta
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

from django.utils import timezone
from django.urls import reverse

from core.models import CRMRole, Event, EventOutcome, EventRisk, EventTask, EventTimelineItem, Lead, TeamMemberProfile


def create_user_with_profile(django_user_model, username, **profile_flags):
    user = django_user_model.objects.create_user(username=username, password="TestPass123!")
    defaults = {
        "role": CRMRole.PROJECT_MANAGER,
        "can_view_finance": False,
        "can_view_clients": True,
        "can_view_analytics": False,
        "can_manage_leads": True,
        "can_manage_clients": True,
        "can_manage_events": True,
        "can_manage_system": False,
    }
    defaults.update(profile_flags)
    TeamMemberProfile.objects.create(user=user, **defaults)
    return user


def get_sidebar_html(response):
    html = response.content.decode()
    start = html.index('<nav class="crm-nav">')
    end = html.index("</nav>", start)
    return html[start:end]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url_name",
    [
        "clients",
        "analytics",
        "team",
    ],
)
def test_permission_protected_sections_require_crm_profile(client, django_user_model, url_name):
    """Защищённые разделы требуют CRM-профиль пользователя."""
    user = django_user_model.objects.create_user(username="without_profile", password="TestPass123!")
    client.force_login(user)

    response = client.get(reverse(f"core:{url_name}"))

    assert response.status_code == 403


@pytest.mark.django_db
def test_clients_section_requires_client_access_flag(client, django_user_model, crm_objects):
    """Раздел клиентов и его действия требуют права просмотра клиентов."""
    user = create_user_with_profile(
        django_user_model,
        "no_clients",
        can_view_clients=False,
    )
    client.force_login(user)
    urls = [
        reverse("core:clients"),
        reverse("core:client_create"),
        reverse("core:client_update", kwargs={"pk": crm_objects["client"].pk}),
    ]

    for url in urls:
        response = client.get(url)

        assert response.status_code == 403


@pytest.mark.django_db
def test_clients_section_allows_user_with_client_access_flag(client, django_user_model, crm_objects):
    """Пользователь с правом просмотра клиентов получает доступ к разделу и действиям."""
    user = create_user_with_profile(
        django_user_model,
        "client_manager",
        can_view_clients=True,
    )
    client.force_login(user)
    editable_urls = [
        reverse("core:clients"),
        reverse("core:client_create"),
        reverse("core:client_update", kwargs={"pk": crm_objects["client"].pk}),
    ]

    for url in editable_urls:
        response = client.get(url)

        assert response.status_code == 200

    delete_response = client.get(reverse("core:client_delete", kwargs={"pk": crm_objects["client"].pk}))

    assert delete_response.status_code == 403


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url_name, object_key, flag_name",
    [
        ("lead_create", None, "can_manage_leads"),
        ("lead_update", "lead", "can_manage_leads"),
        ("event_create", None, "can_manage_events"),
        ("event_update", "event", "can_manage_events"),
        ("event_task_create", "event_task_create", "can_manage_events"),
        ("task_update", "task", "can_manage_events"),
    ],
)
def test_operational_mutations_require_matching_management_flag(
    client,
    django_user_model,
    crm_objects,
    url_name,
    object_key,
    flag_name,
):
    """Операционные действия требуют соответствующего флага управления."""
    user = create_user_with_profile(
        django_user_model,
        "restricted_operator",
        **{flag_name: False},
    )
    client.force_login(user)
    kwargs = {}
    if object_key == "event_task_create":
        kwargs = {"event_pk": crm_objects["event"].pk}
    elif object_key:
        kwargs = {"pk": crm_objects[object_key].pk}

    response = client.get(reverse(f"core:{url_name}", kwargs=kwargs))

    assert response.status_code == 403


@pytest.mark.django_db
def test_analytics_requires_analytics_access_flag(client, django_user_model):
    """Аналитика недоступна без права её просмотра."""
    user = create_user_with_profile(
        django_user_model,
        "no_analytics",
        can_view_analytics=False,
    )
    client.force_login(user)

    response = client.get(reverse("core:analytics"))

    assert response.status_code == 403


@pytest.mark.django_db
def test_analytics_allows_user_with_analytics_access_flag(client, django_user_model):
    """Пользователь с правом просмотра аналитики получает доступ к разделу."""
    user = create_user_with_profile(
        django_user_model,
        "analyst",
        can_view_analytics=True,
    )
    client.force_login(user)

    response = client.get(reverse("core:analytics"))

    assert response.status_code == 200


@pytest.mark.django_db
def test_analytics_contains_pipeline_chart_data(client, django_user_model, crm_objects):
    """Аналитика передаёт в график этапы воронки и количество лидов."""
    user = create_user_with_profile(
        django_user_model,
        "pipeline_analyst",
        can_view_analytics=True,
    )
    client.force_login(user)

    response = client.get(reverse("core:analytics"))
    html = response.content.decode()

    assert response.status_code == 200
    assert 'id="pipeline-chart"' in html
    matching_stage = next(
        item for item in response.context["pipeline_chart"] if item["label"] == "Новый"
    )
    assert matching_stage == {
        "label": "Новый",
        "total": 1,
        "color": "rgba(100, 116, 139, 0.78)",
        "url": f"{reverse('core:pipeline')}?stage={crm_objects['stage'].pk}",
    }


@pytest.mark.django_db
def test_pipeline_accepts_stage_filter_from_analytics(client, django_user_model, crm_objects):
    """Воронка открывает выбранный этап по ссылке из аналитики."""
    user = create_user_with_profile(
        django_user_model,
        "pipeline_viewer",
    )
    client.force_login(user)

    response = client.get(reverse("core:pipeline"), {"stage": crm_objects["stage"].pk})

    assert response.status_code == 200
    assert list(response.context["stages"]) == [crm_objects["stage"]]


@pytest.mark.django_db
def test_analytics_contains_source_chart_data(client, django_user_model):
    """Аналитика передаёт в график источников количество лидов и ссылки на фильтр."""
    user = create_user_with_profile(
        django_user_model,
        "source_analyst",
        can_view_analytics=True,
    )
    client.force_login(user)
    Lead.objects.create(name="Лид с сайта", source="Сайт")
    Lead.objects.create(name="Лид из рекламы", source="Реклама")

    response = client.get(reverse("core:analytics"))

    assert response.status_code == 200
    source_chart = response.context["source_chart"]
    assert {item["label"] for item in source_chart} == {"Сайт", "Реклама"}
    assert {item["url"] for item in source_chart} == {
        f"{reverse('core:leads')}?source=%D0%A1%D0%B0%D0%B9%D1%82",
        f"{reverse('core:leads')}?source=%D0%A0%D0%B5%D0%BA%D0%BB%D0%B0%D0%BC%D0%B0",
    }


@pytest.mark.django_db
def test_analytics_contains_monthly_event_chart_data(client, django_user_model, crm_objects):
    """Аналитика передаёт месячную динамику мероприятий со ссылками на фильтр."""
    user = create_user_with_profile(
        django_user_model,
        "monthly_analyst",
        can_view_analytics=True,
    )
    client.force_login(user)

    response = client.get(reverse("core:analytics"))

    assert response.status_code == 200
    matching_month = next(item for item in response.context["monthly_chart"] if item["label"].endswith("2026"))
    assert matching_month["total"] == 1
    assert parse_qs(urlsplit(matching_month["url"]).query) == {
        "scope": ["all"], "status": ["not_cancelled"], "month": [f"{timezone.localdate():%Y-%m}"],
    }


@pytest.mark.django_db
def test_analytics_contains_team_chart_data(client, django_user_model, crm_objects):
    """Аналитика передаёт загрузку менеджеров со ссылками на фильтр мероприятий."""
    user = create_user_with_profile(
        django_user_model,
        "team_analyst",
        can_view_analytics=True,
    )
    manager = django_user_model.objects.create_user(username="project_manager")
    crm_objects["event"].manager = manager
    crm_objects["event"].save(update_fields=["manager"])
    client.force_login(user)

    response = client.get(reverse("core:analytics"))

    assert response.status_code == 200
    assert response.context["team_chart"] == [
        {
            "label": "project_manager",
            "total": 1,
            "url": f"{reverse('core:events')}?scope=active&manager={manager.pk}",
        }
    ]


@pytest.mark.django_db
def test_analytics_contains_finance_chart_for_finance_user(client, django_user_model, crm_objects):
    """Пользователь с финансовым правом видит бюджет и расходы по месяцам."""
    user = create_user_with_profile(
        django_user_model,
        "finance_analyst",
        can_view_analytics=True,
        can_view_finance=True,
    )
    client.force_login(user)

    response = client.get(reverse("core:analytics"))

    assert response.status_code == 200
    matching_month = next(item for item in response.context["finance_monthly_chart"] if item["label"].endswith("2026"))
    assert matching_month["budget"] == 100000.0
    assert matching_month["expenses"] == 50000.0


@pytest.mark.django_db
def test_analytics_hides_finance_chart_without_finance_access(client, django_user_model, crm_objects):
    """Пользователь без финансового права не получает финансовые данные графика."""
    user = create_user_with_profile(
        django_user_model,
        "non_finance_analyst",
        can_view_analytics=True,
        can_view_finance=False,
    )
    client.force_login(user)

    response = client.get(reverse("core:analytics"))

    assert response.status_code == 200
    assert response.context["finance_monthly_chart"] == []
    assert "Бюджет и расходы" not in response.content.decode()


@pytest.mark.django_db
def test_analytics_period_filters_leads_events_and_finance(client, django_user_model, crm_objects):
    """Выбранный период одновременно ограничивает лиды, мероприятия и финансы."""
    user = create_user_with_profile(
        django_user_model,
        "period_analyst",
        can_view_analytics=True,
        can_view_finance=True,
    )
    old_date = timezone.localdate() - timedelta(days=220)
    old_lead = Lead.objects.create(name="Старый лид", source="Старый источник")
    Lead.objects.filter(pk=old_lead.pk).update(
        created_at=timezone.make_aware(timezone.datetime.combine(old_date, timezone.datetime.min.time()))
    )
    old_event = Event.objects.create(
        client=crm_objects["client"],
        lead=old_lead,
        event_format=crm_objects["event_format"],
        title="Старое мероприятие",
        date=old_date,
        city="Москва",
        planned_budget=250000,
    )
    client.force_login(user)

    response = client.get(reverse("core:analytics"), {"period": "6m"})

    assert response.status_code == 200
    assert response.context["analytics_period"] == "6m"
    assert {item["label"] for item in response.context["source_chart"]} == {"Не указан"}
    assert all(parse_qs(urlsplit(item["url"]).query)["month"] != [old_date.strftime("%Y-%m")]
               for item in response.context["monthly_chart"])
    assert all(parse_qs(urlsplit(item["url"]).query)["month"] != [old_date.strftime("%Y-%m")]
               for item in response.context["finance_monthly_chart"])
    assert old_event.planned_budget not in [item["budget"] for item in response.context["finance_monthly_chart"]]
    assert 'name="period"' in response.content.decode()


@pytest.mark.django_db
def test_analytics_invalid_period_falls_back_to_all(client, django_user_model):
    """Неизвестное значение периода не ломает аналитику и означает весь период."""
    user = create_user_with_profile(
        django_user_model,
        "period_fallback_analyst",
        can_view_analytics=True,
    )
    client.force_login(user)

    response = client.get(reverse("core:analytics"), {"period": "unknown"})

    assert response.status_code == 200
    assert response.context["analytics_period"] == "all"


@pytest.mark.django_db
def test_team_section_requires_system_access_flag(client, django_user_model):
    """Раздел пользователей недоступен без системного права."""
    user = create_user_with_profile(
        django_user_model,
        "no_system_access",
        can_manage_system=False,
    )
    client.force_login(user)

    response = client.get(reverse("core:team"))

    assert response.status_code == 403


@pytest.mark.django_db
def test_team_section_allows_user_with_system_access_flag(client, django_user_model):
    """Пользователь с системным правом получает доступ к разделу пользователей."""
    user = create_user_with_profile(
        django_user_model,
        "system_admin",
        can_manage_system=True,
    )
    client.force_login(user)

    response = client.get(reverse("core:team"))

    assert response.status_code == 200


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url_name, object_key",
    [
        ("pipeline_create", None),
        ("pipeline_update", "stage"),
        ("pipeline_delete", "stage"),
        ("format_create", None),
        ("format_update", "event_format"),
        ("format_delete", "event_format"),
        ("vendor_create", None),
        ("vendor_update", "vendor"),
        ("vendor_delete", "vendor"),
        ("package_create", None),
        ("package_update", "service_package"),
        ("package_delete", "service_package"),
    ],
)
def test_reference_data_mutations_require_system_access(client, django_user_model, crm_objects, url_name, object_key):
    """Изменение справочников доступно только пользователю с системным правом."""
    user = create_user_with_profile(
        django_user_model,
        "reference_viewer",
        can_manage_system=False,
    )
    client.force_login(user)
    kwargs = {"pk": crm_objects[object_key].pk} if object_key else {}

    response = client.get(reverse(f"core:{url_name}", kwargs=kwargs))

    assert response.status_code == 403


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url_name, object_key",
    [
        ("pipeline_create", None),
        ("pipeline_update", "stage"),
        ("pipeline_delete", "stage"),
        ("format_create", None),
        ("format_update", "event_format"),
        ("format_delete", "event_format"),
        ("vendor_create", None),
        ("vendor_update", "vendor"),
        ("vendor_delete", "vendor"),
        ("package_create", None),
        ("package_update", "service_package"),
        ("package_delete", "service_package"),
    ],
)
def test_reference_data_mutations_allow_system_access(client, django_user_model, crm_objects, url_name, object_key):
    """Пользователь с системным правом может управлять справочниками."""
    user = create_user_with_profile(
        django_user_model,
        "reference_manager",
        can_manage_system=True,
    )
    client.force_login(user)
    kwargs = {"pk": crm_objects[object_key].pk} if object_key else {}

    response = client.get(reverse(f"core:{url_name}", kwargs=kwargs))

    assert response.status_code == 200


@pytest.mark.django_db
def test_expense_actions_require_finance_access_flag(client, django_user_model, crm_objects):
    """Создание и редактирование расходов требуют финансового права."""
    user = create_user_with_profile(
        django_user_model,
        "no_finance",
        can_view_finance=False,
    )
    client.force_login(user)
    urls = [
        reverse("core:event_expense_create", kwargs={"event_pk": crm_objects["event"].pk}),
        reverse("core:event_expense_update", kwargs={"pk": crm_objects["expense"].pk}),
    ]

    for url in urls:
        response = client.get(url)

        assert response.status_code == 403


@pytest.mark.django_db
def test_expense_actions_allow_user_with_finance_access_flag(client, django_user_model, crm_objects):
    """Пользователь с финансовым правом может создавать и редактировать расходы."""
    user = create_user_with_profile(
        django_user_model,
        "finance_manager",
        can_view_finance=True,
    )
    client.force_login(user)
    urls = [
        reverse("core:event_expense_create", kwargs={"event_pk": crm_objects["event"].pk}),
        reverse("core:event_expense_update", kwargs={"pk": crm_objects["expense"].pk}),
    ]

    for url in urls:
        response = client.get(url)

        assert response.status_code == 200


@pytest.mark.django_db
def test_risk_delete_requires_system_access(client, django_user_model, crm_objects):
    """Удаление риска доступно только пользователю с системным правом."""
    user = create_user_with_profile(django_user_model, "risk_user", can_manage_system=False)
    client.force_login(user)
    risk = crm_objects["event"].risks.create(description="Риск")

    response = client.get(reverse("core:event_risk_delete", kwargs={"pk": risk.pk}))

    assert response.status_code == 403


@pytest.mark.django_db
def test_outcome_delete_requires_system_access(client, django_user_model, crm_objects):
    """Удаление итогов доступно только пользователю с системным правом."""
    user = create_user_with_profile(django_user_model, "outcome_user", can_manage_system=False)
    client.force_login(user)
    outcome = EventOutcome.objects.create(event=crm_objects["event"], project_rating=4)

    response = client.get(reverse("core:event_outcome_delete", kwargs={"pk": outcome.pk}))

    assert response.status_code == 403


@pytest.mark.django_db
def test_expense_delete_requires_system_access(client, django_user_model, crm_objects):
    """Удаление расхода доступно только пользователю с системным правом."""
    user = create_user_with_profile(
        django_user_model,
        "expense_user",
        can_view_finance=True,
        can_manage_system=False,
    )
    client.force_login(user)

    response = client.get(reverse("core:event_expense_delete", kwargs={"pk": crm_objects["expense"].pk}))

    assert response.status_code == 403


@pytest.mark.django_db
def test_sidebar_hides_permission_restricted_links(client, django_user_model):
    """Sidebar скрывает пункты, недоступные текущему пользователю CRM."""
    user = create_user_with_profile(
        django_user_model,
        "restricted_sidebar",
        can_view_clients=False,
        can_view_analytics=False,
        can_manage_system=False,
    )
    client.force_login(user)

    response = client.get(reverse("core:dashboard"))
    sidebar = get_sidebar_html(response)

    assert reverse("core:clients") not in sidebar
    assert reverse("core:analytics") not in sidebar
    assert reverse("core:team") not in sidebar
    assert "/admin/" not in sidebar


@pytest.mark.django_db
def test_sidebar_shows_links_allowed_by_permissions(client, django_user_model):
    """Sidebar показывает пункты, разрешённые флагами профиля пользователя."""
    user = create_user_with_profile(
        django_user_model,
        "full_sidebar",
        can_view_clients=True,
        can_view_analytics=True,
        can_manage_system=True,
    )
    user.is_staff = True
    user.save(update_fields=["is_staff"])
    client.force_login(user)

    response = client.get(reverse("core:dashboard"))
    sidebar = get_sidebar_html(response)

    assert reverse("core:clients") in sidebar
    assert reverse("core:analytics") in sidebar
    assert reverse("core:team") in sidebar
    assert "/admin/" in sidebar


@pytest.mark.django_db
def test_event_detail_hides_financial_ui_without_finance_access(client, django_user_model, crm_objects):
    """Карточка мероприятия скрывает финансовый интерфейс без финансового права."""
    user = create_user_with_profile(
        django_user_model,
        "event_no_finance",
        can_view_finance=False,
    )
    client.force_login(user)

    response = client.get(f"{reverse('core:event_detail', kwargs={'pk': crm_objects['event'].pk})}?tab=expenses")
    html = response.content.decode()

    assert response.status_code == 200
    assert "Плановый бюджет" not in html
    assert "Расходы" not in html
    assert "Прибыль" not in html
    assert "Маржа" not in html
    assert "Предоплата" not in html
    assert reverse("core:event_expense_create", kwargs={"event_pk": crm_objects["event"].pk}) not in html
    assert reverse("core:event_expense_update", kwargs={"pk": crm_objects["expense"].pk}) not in html


@pytest.mark.django_db
def test_event_detail_shows_financial_ui_with_finance_access(client, django_user_model, crm_objects):
    """Карточка мероприятия показывает финансовый интерфейс при наличии права."""
    user = create_user_with_profile(
        django_user_model,
        "event_finance",
        can_view_finance=True,
    )
    client.force_login(user)

    response = client.get(f"{reverse('core:event_detail', kwargs={'pk': crm_objects['event'].pk})}?tab=expenses")
    html = response.content.decode()

    assert response.status_code == 200
    assert "Плановый бюджет" in html
    assert "Расходы" in html
    assert "Прибыль" in html
    assert "Расчётная маржа" in html
    assert "Оплачено" in html
    assert reverse("core:event_expense_create", kwargs={"event_pk": crm_objects["event"].pk}) in html
    assert reverse("core:event_expense_update", kwargs={"pk": crm_objects["expense"].pk}) in html


@pytest.mark.django_db
@pytest.mark.parametrize("finance_access", [False, True, None])
@pytest.mark.parametrize(
    ("final_profit", "amount_label"),
    [(Decimal("125000.37"), "125\xa0000,37 ₽"), (Decimal("-125000.37"), "-125\xa0000,37 ₽"), (Decimal("0"), "0 ₽"), (None, None)],
)
def test_event_outcome_financial_visibility(client, django_user_model, crm_objects, finance_access, final_profit, amount_label):
    """Прибыль в итогах требует финансового права; остальные итоги доступны всем сотрудникам."""
    if finance_access is None:
        user = django_user_model.objects.create_user(username="outcome_without_profile", password="TestPass123!")
    else:
        user = create_user_with_profile(
            django_user_model,
            "outcome_financial_visibility",
            can_view_finance=finance_access,
        )
    client.force_login(user)
    event = crm_objects["event"]
    outcome = EventOutcome.objects.create(
        event=event,
        final_profit=final_profit,
        project_rating=4,
        client_feedback="Отзыв для проверки доступа",
        lessons_learned="Выводы для проверки доступа",
        media_links="https://example.com/event-materials",
    )
    outcome.refresh_from_db()

    response = client.get(f"{reverse('core:event_detail', kwargs={'pk': event.pk})}?tab=outcome")
    html = response.content.decode()

    assert response.status_code == 200
    assert response.context["active_tab"] == "outcome"
    assert outcome.client_feedback in html
    assert outcome.lessons_learned in html
    assert outcome.media_links in html
    assert "4/5" in html
    if finance_access:
        assert "Итоговая прибыль" in html
        assert f"<strong>{amount_label or 'Не указано'}</strong>" in html
    else:
        assert "Итоговая прибыль" not in html
        assert "Внесена вручную" not in html
        if amount_label:
            assert f"<strong>{amount_label}</strong>" not in html


@pytest.mark.django_db
def test_events_list_hides_financial_indicators_without_finance_access(client, django_user_model, crm_objects):
    """Список мероприятий скрывает финансовые показатели без финансового права."""
    user = create_user_with_profile(
        django_user_model,
        "events_no_finance",
        can_view_finance=False,
    )
    client.force_login(user)

    response = client.get(reverse("core:events"))
    html = response.content.decode()

    assert response.status_code == 200
    assert "Бюджет" not in html
    assert "Маржинальность" not in html


@pytest.mark.django_db
def test_analytics_hides_financial_indicators_without_finance_access(client, django_user_model, crm_objects):
    """Аналитика скрывает финансовые показатели без финансового права."""
    user = create_user_with_profile(
        django_user_model,
        "analytics_no_finance",
        can_view_analytics=True,
        can_view_finance=False,
    )
    client.force_login(user)

    response = client.get(reverse("core:analytics"))
    html = response.content.decode()

    assert response.status_code == 200
    assert "Средний плановый бюджет" not in html
    assert "Расчётная прибыль" not in html
    assert "Источник → деньги" not in html
    assert "Источники лидов" in html


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url_name, object_key, flag_name, forbidden_labels",
    [
        ("leads", "lead", "can_manage_leads", ("Добавить лид", "Изменить")),
        ("clients", "client", "can_manage_clients", ("Добавить клиента", "Изменить")),
        ("events", "event", "can_manage_events", ("Добавить мероприятие", "Изменить")),
        ("tasks", "task", "can_manage_events", ("Добавить задачу", "Изменить")),
    ],
)
def test_lists_hide_actions_without_management_permission(
    client,
    django_user_model,
    crm_objects,
    url_name,
    object_key,
    flag_name,
    forbidden_labels,
):
    """Списки скрывают кнопки создания и редактирования без права управления."""
    user = create_user_with_profile(
        django_user_model,
        "ui_restricted_operator",
        **{flag_name: False},
    )
    if url_name == "clients":
        user.crm_profile.can_view_clients = True
        user.crm_profile.save(update_fields=["can_view_clients"])
    client.force_login(user)

    response = client.get(reverse(f"core:{url_name}"))
    html = response.content.decode()

    assert response.status_code == 200
    for label in forbidden_labels:
        assert label not in html
    assert reverse(f"core:{object_key}_delete", kwargs={"pk": crm_objects[object_key].pk}) not in html


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url_name, object_key, action_labels",
    [
        ("pipeline", "stage", ("Добавить этап", "Настройки этапа", "Удалить")),
        ("formats", "event_format", ("Добавить формат", "Изменить", "Удалить")),
        ("vendors", "vendor", ("Добавить подрядчика", "Изменить", "Удалить")),
        ("packages", "service_package", ("Добавить пакет", "Изменить", "Удалить")),
    ],
)
def test_reference_lists_hide_mutation_actions_without_system_access(
    client,
    django_user_model,
    crm_objects,
    url_name,
    object_key,
    action_labels,
):
    """Базовые списки скрывают кнопки изменения без системного права."""
    user = create_user_with_profile(
        django_user_model,
        "reference_ui_viewer",
        can_manage_system=False,
    )
    client.force_login(user)

    response = client.get(reverse(f"core:{url_name}"))
    html = response.content.decode()

    assert response.status_code == 200
    for label in action_labels:
        assert label not in html
    if url_name == "pipeline":
        # Управление лидами независимо от системного доступа к этапам.
        for action in ("update", "delete"):
            assert reverse(f"core:pipeline_{action}", kwargs={"pk": crm_objects[object_key].pk}) not in html


@pytest.mark.django_db
def test_timeline_delete_requires_event_management_access(client, django_user_model, crm_objects):
    """Удаление блока тайминга недоступно без права управления мероприятиями."""
    user = create_user_with_profile(
        django_user_model,
        "timeline_viewer",
        can_manage_events=False,
        can_manage_system=False,
    )
    item = EventTimelineItem.objects.create(
        event=crm_objects["event"],
        time="09:00",
        block="Проверка доступа",
    )
    client.force_login(user)

    response = client.get(reverse("core:event_timeline_delete", kwargs={"pk": item.pk}))

    assert response.status_code == 403


@pytest.mark.django_db
def test_task_delete_requires_system_access(client, django_user_model, crm_objects):
    """Удаление задачи недоступно без системного права."""
    user = create_user_with_profile(
        django_user_model,
        "task_viewer",
        can_manage_events=True,
        can_manage_system=False,
    )
    client.force_login(user)

    response = client.get(reverse("core:task_delete", kwargs={"pk": crm_objects["task"].pk}))

    assert response.status_code == 403


@pytest.mark.django_db
def test_dashboard_hides_or_downgrades_links_without_matching_permissions(client, django_user_model, crm_objects):
    """Дашборд не ведёт к запрещённым действиям и закрытым разделам."""
    user = create_user_with_profile(
        django_user_model,
        "dashboard_viewer",
        can_view_clients=False,
        can_manage_leads=False,
    )
    client.force_login(user)

    response = client.get(reverse("core:dashboard"))
    html = response.content.decode()

    assert response.status_code == 200
    assert reverse("core:lead_update", kwargs={"pk": crm_objects["lead"].pk}) not in html
    assert f'href="{reverse("core:leads")}"' in html
    assert f'href="{reverse("core:clients")}"' not in html
    assert "Клиенты" in html


@pytest.mark.django_db
def test_dashboard_attention_contains_operational_issues(client, django_user_model, crm_objects):
    """Дашборд показывает просроченные задачи, лиды без ответа и незаполненные итоги."""
    user = create_user_with_profile(
        django_user_model,
        "attention_viewer",
        can_manage_leads=True,
    )
    today = timezone.localdate()
    event = crm_objects["event"]
    event.date = today - timedelta(days=1)
    event.save(update_fields=["date"])
    overdue_task = crm_objects["task"]
    overdue_task.deadline = event.date
    overdue_task.save(update_fields=["deadline"])
    task_today = EventTask.objects.create(event=event, deadline=today, title="Задача на сегодня")
    task_later = EventTask.objects.create(event=event, deadline=today + timedelta(days=1), title="Задача на завтра")
    task_without_deadline = EventTask.objects.create(event=event, title="Задача без срока")
    EventTask.objects.filter(pk=task_without_deadline.pk).update(deadline=None)
    EventTask.objects.create(event=event, deadline=event.date, status=EventTask.Status.DONE, title="Готовая задача")
    unanswered_lead = Lead.objects.create(name="Лид без ответа", source="Сайт")
    Lead.objects.filter(pk=unanswered_lead.pk).update(
        created_at=timezone.now() - timedelta(hours=25),
    )
    client.force_login(user)

    response = client.get(reverse("core:dashboard"))
    html = response.content.decode()

    assert response.status_code == 200
    assert {section["title"] for section in response.context["attention_sections"]} == {
        "Просроченные задачи",
        "Лиды без ответа",
        "Мероприятия без итогов",
        "Мероприятия без ответственного",
    }
    assert overdue_task.title in html
    assert html.count(overdue_task.title) == 1
    assert list(response.context["open_tasks"]) == [task_today, task_later, task_without_deadline]
    assert unanswered_lead.name in html
    assert crm_objects["event"].title in html


@pytest.mark.django_db
def test_dashboard_attention_reports_missing_outcomes_for_completed_events(client, django_user_model, crm_objects):
    """По завершённому проекту показываются отсутствующие итоги, а его риски остаются в архиве."""
    user = create_user_with_profile(django_user_model, "completed_attention_viewer")
    completed_event = Event.objects.create(
        client=crm_objects["client"],
        title="Завершённый проект",
        date=timezone.localdate() - timedelta(days=1),
        city="Москва",
        status=Event.Status.COMPLETED,
    )
    EventRisk.objects.create(event=completed_event, description="Закрытый риск")
    client.force_login(user)

    response = client.get(reverse("core:dashboard"))

    assert response.status_code == 200
    sections = {section["kind"]: list(section["items"]) for section in response.context["attention_sections"]}
    assert "risks" not in sections
    assert sections["outcomes"] == [completed_event]


@pytest.mark.django_db
def test_dashboard_attention_links_risky_event_to_risks_tab(client, django_user_model, crm_objects):
    """Дашборд ведёт от мероприятия с риском сразу на вкладку рисков."""
    user = create_user_with_profile(django_user_model, "risk_attention_viewer")
    EventRisk.objects.create(
        event=crm_objects["event"],
        description="Риск задержки площадки",
        plan_b="Подготовить резервную площадку",
    )
    client.force_login(user)

    response = client.get(reverse("core:dashboard"))

    assert response.status_code == 200
    assert f"{reverse('core:event_detail', kwargs={'pk': crm_objects['event'].pk})}?tab=risks#event-tabs" in response.content.decode()
