import pytest
from django.urls import reverse

from core.models import Event, EventRisk
from core.tests.test_event_workflow import login_user

pytestmark = pytest.mark.django_db


def risk_payload(**changes):
    return {"description": "Задержка монтажа", "probability": "high", "plan_b": "", **changes}


def test_risk_create_keeps_parent_and_filters_with_optional_plan(client, django_user_model, crm_objects):
    login_user(client, django_user_model, can_manage_events=True)
    event = crm_objects["event"]
    other = Event.objects.create(client=event.client, date=event.date, city=event.city)
    url = reverse("core:event_risk_create", args=[event.pk])
    response = client.get(url, {"event_filters": "task_filter=overdue&vendor_filter=approved"})
    assert "core/risk_form.html" in [template.name for template in response.templates]
    assert response.context["form"].fields["event"].disabled
    assert response.context["form"]["probability"].value() == "medium"
    assert "task_filter=overdue&vendor_filter=approved" in response.context["cancel_url"]
    response = client.post(url, risk_payload(event=other.pk, event_filters="task_filter=overdue&vendor_filter=approved"))
    assert response.status_code == 302
    risk = event.risks.get()
    assert risk.probability == "high" and risk.plan_b == ""
    assert not other.risks.exists()
    assert response.url == f"{reverse('core:event_detail', args=[event.pk])}?tab=risks&task_filter=overdue&vendor_filter=approved#event-tabs"


def test_edit_risk_cannot_change_event_and_keeps_context(client, django_user_model, crm_objects):
    login_user(client, django_user_model, can_manage_events=True)
    event = crm_objects["event"]
    other = Event.objects.create(client=event.client, date=event.date, city=event.city)
    risk = event.risks.create(**risk_payload())
    url = reverse("core:event_risk_update", args=[risk.pk])
    response = client.get(url, {"event_filters": "task_filter=open"})
    assert response.context["form"].fields["event"].disabled
    assert "tab=risks&task_filter=open" in response.context["cancel_url"]
    response = client.post(url, risk_payload(event=other.pk, probability="low", plan_b="Резервная бригада", event_filters="task_filter=open"))
    assert response.status_code == 302
    assert "tab=risks&task_filter=open" in response.url
    risk.refresh_from_db()
    assert risk.event_id == event.pk and risk.probability == "low"
    assert risk.plan_b == "Резервная бригада"


def test_invalid_risk_has_accessible_errors_and_keeps_text(client, django_user_model, crm_objects):
    login_user(client, django_user_model, can_manage_events=True)
    event = crm_objects["event"]
    url = reverse("core:event_risk_create", args=[event.pk])
    response = client.post(url, risk_payload(description="  \n ", probability="critical", plan_b="Не терять план"))
    assert response.status_code == 200 and not event.risks.exists()
    form = response.context["form"]
    assert set(form.errors) == {"description", "probability"}
    assert form["plan_b"].value() == "Не терять план"
    html = response.content.decode()
    assert 'role="alert"' in html and 'href="#id_description"' in html
    assert form["description"].field.widget.attrs["aria-invalid"] == "true"
    assert form["description"].field.widget.attrs["aria-describedby"] == "id_description_helptext id_description_error"
    assert 'id="id_description_error"' in html and 'id="id_probability_error"' in html


@pytest.mark.parametrize("manage_events,manage_system", [(False, False), (True, False), (False, True), (True, True)])
def test_risk_permissions_match_actions_and_server(client, django_user_model, crm_objects, manage_events, manage_system):
    login_user(client, django_user_model, can_manage_events=manage_events, can_manage_system=manage_system)
    event = crm_objects["event"]
    risk = event.risks.create(**risk_payload())
    create_url = reverse("core:event_risk_create", args=[event.pk])
    edit_url = reverse("core:event_risk_update", args=[risk.pk])
    delete_url = reverse("core:event_risk_delete", args=[risk.pk])
    for url, allowed in ((create_url, manage_events), (edit_url, manage_events), (delete_url, manage_system)):
        assert client.get(url).status_code == (200 if allowed else 403)
        if not allowed:
            assert client.post(url, risk_payload()).status_code == 403
    html = client.get(reverse("core:event_detail", args=[event.pk]), {"tab": "risks"}).content.decode()
    assert (f'href="{edit_url}?' in html) == manage_events
    assert (f'href="{delete_url}?' in html) == manage_system
    assert ('aria-label="Действия с риском ' in html) == (manage_events or manage_system)
    assert EventRisk.objects.filter(pk=risk.pk).exists()


def test_risk_delete_requires_post_and_returns_to_fixed_tab(client, django_user_model, crm_objects):
    login_user(client, django_user_model, can_manage_system=True, can_manage_events=False)
    event = crm_objects["event"]
    risk = event.risks.create(**risk_payload(plan_b="Подготовить запасную площадку"))
    url = reverse("core:event_risk_delete", args=[risk.pk])
    filters = "expense_filter=partial&junk=https://example.com"
    response = client.get(url, {"event_filters": filters, "return_tab": "documents"})
    assert "core/risk_confirm_delete.html" in [template.name for template in response.templates]
    assert response.context["parent_event"] == event
    expected = f"{reverse('core:event_detail', args=[event.pk])}?tab=risks&expense_filter=partial#event-tabs"
    assert response.context["cancel_url"] == expected
    assert "Подготовить запасную площадку" in response.content.decode()
    assert "history.back" not in response.content.decode()
    assert EventRisk.objects.filter(pk=risk.pk).exists()
    assert client.delete(url).status_code == 405
    assert EventRisk.objects.filter(pk=risk.pk).exists()
    response = client.post(url, {"event_filters": filters, "return_tab": "documents"})
    assert response.status_code == 302 and response.url == expected
    assert not EventRisk.objects.filter(pk=risk.pk).exists()


def test_risks_preserve_linebreaks_and_escape_user_text(client, django_user_model, crm_objects):
    login_user(client, django_user_model)
    event = crm_objects["event"]
    event.risks.create(description="Риск\n<script>alert(1)</script>", probability="high", plan_b="План\n<strong>Запасной</strong>")
    event.risks.create(description="Другой риск", probability="low", plan_b="")
    html = client.get(reverse("core:event_detail", args=[event.pk]), {"tab": "risks"}).content.decode()
    assert 'Риск<br>&lt;script&gt;alert(1)&lt;/script&gt;' in html
    assert 'План<br>&lt;strong&gt;Запасной&lt;/strong&gt;' in html
    assert 'Вероятность: Высокая' in html and 'План Б пока не указан' in html
