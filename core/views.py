import calendar
from datetime import date
from decimal import Decimal
from itertools import islice
from urllib.parse import parse_qs, urlsplit

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models.deletion import ProtectedError
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.db.models import Avg, Case, Count, DecimalField, F, IntegerField, OuterRef, Prefetch, Q, Subquery, Sum, Value, When
from django.db.models.functions import Coalesce
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.http import urlencode
from django.views import View
from django.views.generic import CreateView, DeleteView, DetailView, FormView, ListView, TemplateView, UpdateView

from .forms import (
    ClientForm,
    TeamMemberAccessForm,
    TeamMemberAccountForm,
    TeamMemberCreateForm,
    TEAM_ROLE_LABELS,
    TEAM_PERMISSION_LABELS,
    EventCommunicationForm,
    EventDocumentForm,
    EventDirectoryFilterForm,
    EventExpenseForm,
    EventForm,
    EventFormatForm,
    EventOutcomeForm,
    EventRiskForm,
    EventTaskForm,
    EventTimelineItemForm,
    EventVendorForm,
    LeadForm,
    LeadDateFilterForm,
    LeadStageForm,
    PipelineStageForm,
    ServicePackageForm,
    VendorForm,
)

from .models import (
    Client,
    Event,
    EventCommunication,
    EventDocument,
    EventExpense,
    EventFormat,
    EventOutcome,
    EventRisk,
    EventTask,
    EventTimelineItem,
    EventVendor,
    Lead,
    PipelineStage,
    ServicePackage,
    TeamMemberProfile,
    Vendor,
    VendorRole,
    normalize_russian_phone,
    social_profile_url,
)

User = get_user_model()


def lead_matches_search(lead, query):
    """Проверяет совпадение запроса без учёта регистра, включая кириллицу."""

    normalized_query = query.casefold()
    return any(
        normalized_query in (value or "").casefold()
        for value in (lead.name, lead.phone, lead.email)
    )


def client_matches_search(client, query):
    """Проверяет совпадение запроса без учёта регистра в данных клиента."""

    normalized_query = query.casefold()
    text_match = any(
        normalized_query in (value or "").casefold()
        for value in (client.name, client.phone, client.email, client.contacts, client.telegram, client.whatsapp,
                      client.max_messenger, client.instagram, client.facebook, client.vk, client.messenger)
    )
    if text_match:
        return True
    # Сравниваем телефон независимо от оформления, сохраняя поиск имён на кириллице.
    if not all(character.isdigit() or character in "+()- ." for character in query):
        return False
    phone_query = client_phone_digits(query)
    return len(phone_query) >= 3 and any(
        phone_query in client_phone_digits(value) for value in (client.phone, client.whatsapp)
    )


def client_phone_digits(value):
    digits = "".join(character for character in value if character.isdigit())
    return f"7{digits[1:]}" if len(digits) == 11 and digits.startswith("8") else digits


def client_contact_items(client):
    """Готовит структурированные контакты для списка и профиля клиента."""

    items = []
    for field, label, kind in (
        ("phone", "Телефон", "phone"), ("email", "Email", "email"),
        ("telegram", "Telegram", "telegram"), ("whatsapp", "WhatsApp", "whatsapp"),
        ("max_messenger", "MAX", "max"), ("instagram", "Instagram", "instagram"),
        ("facebook", "Facebook", "facebook"), ("vk", "ВКонтакте", "vk"),
    ):
        value = getattr(client, field).strip()
        if not value:
            continue
        url = ""
        if field == "phone":
            url = f"tel:{value}"
        elif field == "email":
            url = f"mailto:{value}"
        elif value.startswith(("http://", "https://")):
            url = value
        elif field == "telegram":
            url = social_profile_url(value, "t.me")
        elif field == "whatsapp":
            digits = "".join(character for character in normalize_russian_phone(value) if character.isdigit())
            url = f"https://wa.me/{digits}" if digits else ""
        elif field in {"instagram", "facebook", "vk"}:
            url = social_profile_url(value, f"{field}.com")
        items.append({"kind": kind, "label": label, "value": value, "url": url,
                      "external": field not in {"phone", "email"}})
    return items


def event_matches_search(event, query):
    """Проверяет совпадение запроса в названии, городе или имени клиента."""

    normalized_query = query.casefold()
    return any(
        normalized_query in (value or "").casefold()
        for value in (event.title, event.city, event.client.name)
    )


def vendor_matches_search(vendor, query):
    """Проверяет совпадение запроса в профиле и контактах подрядчика."""

    normalized_query = query.casefold()
    return any(
        normalized_query in (value or "").casefold()
        for value in (
            vendor.name,
            vendor.role_label,
            vendor.contact_person,
            vendor.contact_position,
            vendor.phone,
            vendor.email,
            vendor.website,
            vendor.telegram,
            vendor.whatsapp,
            vendor.max_messenger,
            vendor.instagram,
            vendor.facebook,
            vendor.vk,
            vendor.social_links,
            vendor.service_area,
        )
    )


def pipeline_stage_color(stage):
    """Возвращает спокойный цвет для этапа воронки по его смыслу."""

    if stage.is_lost:
        return "rgba(225, 29, 72, 0.78)"
    if stage.probability >= 80:
        return "rgba(15, 159, 110, 0.78)"
    if stage.probability >= 50:
        return "rgba(217, 119, 6, 0.78)"
    if stage.order <= 1:
        return "rgba(100, 116, 139, 0.78)"
    return "rgba(31, 111, 235, 0.78)"


def shift_months(value, offset):
    """Сдвигает дату на указанное число месяцев, сохраняя первый день месяца."""

    month_index = value.month - 1 + offset
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    return value.replace(year=year, month=month, day=1)


def analytics_period_bounds(period):
    """Возвращает границы выбранного периода или ``(None, None)`` для всего периода."""

    if period not in {"6m", "12m"}:
        return None, None

    today = timezone.localdate()
    months_count = 6 if period == "6m" else 12
    return shift_months(today, -(months_count - 1)), today


class CRMLoginRequiredMixin(LoginRequiredMixin):
    """Требует авторизацию для CRM-страниц и действий."""


class CRMAccessMixin(CRMLoginRequiredMixin):
    """Проверяет CRM-профиль пользователя и требуемый флаг доступа."""

    required_profile_flag = None
    required_profile_flags = ()

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return super().dispatch(request, *args, **kwargs)

        try:
            profile = request.user.crm_profile
        except TeamMemberProfile.DoesNotExist as exc:
            raise PermissionDenied("Для пользователя не настроен CRM-профиль.") from exc

        required_flags = self.required_profile_flags or ((self.required_profile_flag,) if self.required_profile_flag else ())
        if any(not getattr(profile, flag) for flag in required_flags):
            raise PermissionDenied("Недостаточно прав для доступа к разделу.")

        return super().dispatch(request, *args, **kwargs)


class ClientAccessMixin(CRMAccessMixin):
    """Требует доступ к клиентскому разделу."""

    required_profile_flag = "can_view_clients"


class AnalyticsAccessMixin(CRMAccessMixin):
    """Требует доступ к аналитике."""

    required_profile_flag = "can_view_analytics"


class SystemAccessMixin(CRMAccessMixin):
    """Требует право на управление системными настройками."""

    required_profile_flag = "can_manage_system"


class FinanceAccessMixin(CRMAccessMixin):
    """Требует право на управление финансовыми данными."""

    required_profile_flag = "can_view_finance"


class LeadManagementMixin(CRMAccessMixin):
    """Требует право на создание и редактирование лидов."""

    required_profile_flag = "can_manage_leads"


class ClientManagementMixin(CRMAccessMixin):
    """Требует право на создание и редактирование клиентов."""

    required_profile_flags = ("can_view_clients", "can_manage_clients")


class EventManagementMixin(CRMAccessMixin):
    """Требует право на изменение мероприятия и его рабочих данных."""

    required_profile_flag = "can_manage_events"


class FinanceFormMixin:
    """Передаёт финансовое право из CRM-профиля в формы мероприятий и итогов."""

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        profile = getattr(self.request.user, "crm_profile", None)
        kwargs["can_view_finance"] = bool(profile and profile.can_view_finance)
        return kwargs


ACTIVE_EVENT_STATUSES = (Event.Status.PLANNING, Event.Status.IN_PROGRESS)


def events_missing_outcomes(queryset, today):
    """Отбирает прошедшие мероприятия, для которых ещё не внесены итоги."""

    return queryset.filter(date__lt=today, outcome__isnull=True).exclude(status=Event.Status.CANCELLED)


class DashboardView(CRMLoginRequiredMixin, TemplateView):
    """Показывает главную сводку CRM: KPI, последние лиды, события и задачи."""

    template_name = "core/dashboard.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        today = timezone.localdate()
        open_tasks = EventTask.objects.select_related("event", "responsible").exclude(status=EventTask.Status.DONE)
        overdue_tasks = open_tasks.filter(deadline__lt=today).order_by("deadline", "id")
        unanswered_leads = Lead.objects.select_related("stage", "manager").filter(
            last_contact_at__isnull=True,
            created_at__lt=timezone.now() - timezone.timedelta(hours=24),
        ).order_by("created_at", "id")
        attention_sections = []
        if overdue_tasks.exists():
            attention_sections.append(
                {
                    "kind": "tasks",
                    "title": "Просроченные задачи",
                    "description": "Задачи, по которым уже прошёл срок выполнения.",
                    "items": overdue_tasks[:5],
                    "count": overdue_tasks.count(),
                }
            )
        if unanswered_leads.exists():
            attention_sections.append(
                {
                    "kind": "leads",
                    "title": "Лиды без ответа",
                    "description": "Новые обращения, с которыми не было контакта более 24 часов.",
                    "items": unanswered_leads[:5],
                    "count": unanswered_leads.count(),
                }
            )
        events = Event.objects.select_related("client")
        active_events = events.filter(status__in=ACTIVE_EVENT_STATUSES)
        risky_events = active_events.filter(risks__isnull=False).distinct().order_by("date", "id")
        events_without_outcome = events_missing_outcomes(events, today).order_by("date", "id")
        events_without_manager = active_events.filter(manager__isnull=True).order_by("date", "id")
        if risky_events.exists():
            attention_sections.append(
                {
                    "kind": "risks",
                    "title": "Мероприятия с рисками",
                    "description": "Проекты, в которых зафиксированы потенциальные проблемы.",
                    "items": risky_events[:5],
                    "count": risky_events.count(),
                }
            )
        if events_without_outcome.exists():
            attention_sections.append(
                {
                    "kind": "outcomes",
                    "title": "Мероприятия без итогов",
                    "description": "Дата проведения прошла, итоги ещё не внесены.",
                    "items": events_without_outcome[:5],
                    "count": events_without_outcome.count(),
                }
            )
        if events_without_manager.exists():
            attention_sections.append(
                {
                    "kind": "unassigned",
                    "title": "Мероприятия без ответственного",
                    "description": "Активные проекты, которым ещё не назначен менеджер.",
                    "items": events_without_manager[:5],
                    "count": events_without_manager.count(),
                }
            )
        context["attention_sections"] = attention_sections
        context["stats"] = {
            "leads_count": Lead.objects.count(),
            "clients_count": Client.objects.count(),
            "events_count": Event.objects.count(),
            "active_events_count": active_events.count(),
            "vendors_count": Vendor.objects.count(),
        }
        context["latest_leads"] = Lead.objects.select_related("stage", "manager")[:5]
        context["upcoming_events"] = active_events.filter(date__gte=today).select_related("event_format").order_by("date", "id")[:5]
        context["open_tasks"] = open_tasks.exclude(deadline__lt=today).order_by(F("deadline").asc(nulls_last=True), "id")[:5]
        context["pipeline_summary"] = PipelineStage.objects.annotate(total=Count("leads"))
        return context


class LeadDateFilterMixin:
    def get_date_filter(self):
        if not hasattr(self, "date_filter"):
            self.date_filter = LeadDateFilterForm(self.request.GET)
        return self.date_filter

    def filter_lead_dates(self, queryset):
        form = self.get_date_filter()
        if not form.is_valid():
            return queryset.none()
        if form.cleaned_data["date_from"]:
            queryset = queryset.filter(created_at__date__gte=form.cleaned_data["date_from"])
        if form.cleaned_data["date_to"]:
            queryset = queryset.filter(created_at__date__lte=form.cleaned_data["date_to"])
        return queryset

    def lead_date_params(self):
        form = self.get_date_filter()
        form.is_valid()
        return {name: value.isoformat() for name, value in form.cleaned_data.items() if value}


class LeadListView(LeadDateFilterMixin, CRMLoginRequiredMixin, ListView):
    """Отображает список лидов с поиском и фильтрами по этапу и менеджеру."""

    model = Lead
    template_name = "core/leads.html"
    context_object_name = "leads"
    def get_queryset(self):
        """Фильтрует лиды по поисковому запросу, этапу и ответственному."""

        queryset = self.filter_lead_dates(Lead.objects.select_related("stage", "manager", "preliminary_event_format"))
        search_query = self.request.GET.get("q", "").strip()
        stage_filter = self.request.GET.get("stage", "")
        manager_filter = self.request.GET.get("manager", "")
        source_filter = self.request.GET.get("source", "")
        attention_filter = self.request.GET.get("attention", "")
        sort = self.request.GET.get("sort", "newest")

        if stage_filter.isdigit():
            queryset = queryset.filter(stage_id=stage_filter)
        elif stage_filter == "unassigned":
            queryset = queryset.filter(stage__isnull=True)
        if manager_filter.isdigit():
            queryset = queryset.filter(manager_id=manager_filter)
        elif manager_filter == "unassigned":
            queryset = queryset.filter(manager__isnull=True)
        if self.request.GET.get("source_empty") == "1":
            queryset = queryset.filter(source="")
        elif source_filter:
            queryset = queryset.filter(source=source_filter)
        if attention_filter == "needs_response":
            queryset = queryset.filter(
                last_contact_at__isnull=True,
                created_at__lt=timezone.now() - timezone.timedelta(hours=24),
            )

        if sort == "oldest":
            queryset = queryset.order_by("created_at", "id")
        elif sort == "probability":
            queryset = queryset.order_by("-probability", "-created_at", "id")
        elif sort == "attention":
            attention_deadline = timezone.now() - timezone.timedelta(hours=24)
            queryset = queryset.annotate(
                attention_priority=Case(
                    When(last_contact_at__isnull=True, created_at__lt=attention_deadline, then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                )
            ).order_by("attention_priority", "created_at", "id")
        else:
            sort = "newest"
            queryset = queryset.order_by("-created_at", "id")

        if search_query:
            queryset = [lead for lead in queryset if lead_matches_search(lead, search_query)]

        return queryset

    def get_context_data(self, **kwargs):
        """Передаёт в шаблон значения фильтров и доступные варианты выбора."""

        context = super().get_context_data(**kwargs)
        context["search_query"] = self.request.GET.get("q", "")
        context["stage_filter"] = self.request.GET.get("stage", "")
        context["manager_filter"] = self.request.GET.get("manager", "")
        context["source_empty"] = self.request.GET.get("source_empty") == "1"
        context["source_filter"] = "" if context["source_empty"] else self.request.GET.get("source", "")
        context["lead_date_form"] = self.get_date_filter()
        context["lead_date_active"] = bool(self.request.GET.get("date_from") or self.request.GET.get("date_to"))
        context["attention_filter"] = self.request.GET.get("attention", "")
        context["lead_sort"] = self.request.GET.get("sort", "newest")
        if context["lead_sort"] not in {"newest", "oldest", "probability", "attention"}:
            context["lead_sort"] = "newest"
        context["extra_filters_active"] = bool(
            context["stage_filter"] or context["manager_filter"] or context["source_filter"] or context["source_empty"]
            or self.lead_date_params() or context["lead_sort"] != "newest"
        )
        context["pipeline_stages"] = PipelineStage.objects.order_by("order", "name")
        context["lead_managers"] = User.objects.filter(assigned_leads__isnull=False).distinct().order_by("username")
        context["lead_sources"] = (
            Lead.objects.exclude(source="").values_list("source", flat=True).distinct().order_by("source")
        )
        context["lead_selected_stage"] = PipelineStage.objects.filter(pk=context["stage_filter"]).first() if context["stage_filter"].isdigit() else None
        context["lead_selected_manager"] = User.objects.filter(pk=context["manager_filter"]).first() if context["manager_filter"].isdigit() else None

        all_leads = Lead.objects.all()
        attention_deadline = timezone.now() - timezone.timedelta(hours=24)
        average_probability = all_leads.aggregate(value=Avg("probability"))["value"] or 0
        context["lead_metrics"] = {
            "total": all_leads.count(),
            "recent": all_leads.filter(created_at__gte=timezone.now() - timezone.timedelta(days=7)).count(),
            "needs_response": all_leads.filter(
                last_contact_at__isnull=True,
                created_at__lt=attention_deadline,
            ).count(),
            "average_probability": round(average_probability),
        }
        return context


class LeadDetailView(CRMLoginRequiredMixin, DetailView):
    """Показывает контактные данные, этап и состояние SLA отдельного лида."""

    model = Lead
    template_name = "core/lead_detail.html"
    context_object_name = "lead"
    queryset = Lead.objects.select_related(
        "stage",
        "manager",
        "preliminary_event_format",
    )


class LeadAutocompleteView(CRMLoginRequiredMixin, View):
    """Возвращает короткий список совпадений для подсказок в поиске лидов."""

    def get(self, request):
        """Ищет лиды по имени, телефону или email после двух символов."""

        query = request.GET.get("q", "").strip()
        if len(query) < 2:
            return JsonResponse({"results": []})

        leads = [
            lead
            for lead in Lead.objects.order_by("name", "id")
            if lead_matches_search(lead, query)
        ][:8]
        return JsonResponse(
            {
                "results": [
                    {
                        "id": lead.pk,
                        "name": lead.name,
                        "phone": lead.phone,
                        "email": lead.email,
                    }
                    for lead in leads
                ]
            }
        )


class PipelineView(LeadDateFilterMixin, CRMLoginRequiredMixin, TemplateView):
    """Обзор лидов по этапам с ограниченными превью и полными списками."""

    template_name = "core/pipeline.html"
    preview_limit = 4

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        all_stages = list(PipelineStage.objects.all())
        stage_filter = self.request.GET.get("stage", "")
        manager_filter = self.request.GET.get("manager", "")
        query = self.request.GET.get("q", "").strip()
        attention = self.request.GET.get("attention", "")
        if stage_filter not in {str(stage.pk) for stage in all_stages} | {"unassigned"}:
            stage_filter = ""
        if not manager_filter.isdigit() and manager_filter != "unassigned":
            manager_filter = ""
        if attention != "needs_response":
            attention = ""
        leads = self.filter_lead_dates(Lead.objects.select_related("manager", "stage"))
        if stage_filter == "unassigned":
            leads = leads.filter(stage__isnull=True)
        elif stage_filter:
            leads = leads.filter(stage_id=stage_filter)
        if manager_filter == "unassigned":
            leads = leads.filter(manager__isnull=True)
        elif manager_filter:
            leads = leads.filter(manager_id=manager_filter)
        attention_query = Q(last_contact_at__isnull=True, created_at__lt=timezone.now() - timezone.timedelta(hours=24))
        if attention:
            leads = leads.filter(attention_query)
        if query:
            # SQLite не обеспечивает нужный поиск кириллицы через обычный icontains.
            matches = [lead.pk for lead in leads.iterator() if lead_matches_search(lead, query)]
            leads = leads.filter(pk__in=matches)
        stages = PipelineStage.objects.annotate(
            board_count=Count("leads", filter=Q(leads__in=leads)),
        ).order_by("order", "pk").prefetch_related(Prefetch(
            "leads", queryset=leads.order_by("-created_at", "-pk")[:self.preview_limit], to_attr="board_leads",
        ))
        if stage_filter == "unassigned":
            stages = stages.none()
        elif stage_filter:
            stages = stages.filter(pk=stage_filter)
        filters = {"q": query, "manager": manager_filter, "attention": attention, **self.lead_date_params()}

        def all_leads_url(stage_key):
            return f"{reverse('core:leads')}?{urlencode({key: value for key, value in dict(filters, stage=stage_key).items() if value})}"

        groups = []
        unassigned = leads.filter(stage__isnull=True)
        unassigned_count = unassigned.count()
        if unassigned_count or stage_filter == "unassigned":
            groups.append({"stage": None, "name": "Без этапа", "total": unassigned_count,
                           "leads": list(unassigned.order_by("-created_at", "-pk")[:self.preview_limit]),
                           "all_url": all_leads_url("unassigned")})
        stage_list = list(stages)
        groups.extend({"stage": stage, "name": stage.name, "total": stage.board_count,
                       "leads": stage.board_leads, "all_url": all_leads_url(str(stage.pk))} for stage in stage_list)
        selected_stage = next((stage for stage in all_stages if str(stage.pk) == stage_filter), None)
        params = {key: value for key, value in dict(filters, stage=stage_filter).items() if value}
        context.update({
            "stages": stage_list, "pipeline_stages": all_stages, "pipeline_groups": groups,
            "search_query": query, "stage_filter": stage_filter, "manager_filter": manager_filter,
            "attention_filter": attention, "has_filters": bool(params), "pipeline_query": urlencode(params),
            "extra_filters_active": any(value for key, value in params.items() if key != "q"),
            "filtered_leads_url": all_leads_url(stage_filter),
            "selected_stage": selected_stage,
            "lead_date_form": self.get_date_filter(),
            "lead_date_active": bool(self.request.GET.get("date_from") or self.request.GET.get("date_to")),
            "selected_manager": User.objects.filter(pk=manager_filter).first() if manager_filter.isdigit() else None,
            "pipeline_managers": User.objects.filter(assigned_leads__isnull=False).distinct().order_by("username"),
            "filtered_count": leads.count(),
            "pipeline_metrics": Lead.objects.aggregate(
                total=Count("pk"), needs_response=Count("pk", filter=attention_query),
                unassigned=Count("pk", filter=Q(stage__isnull=True)),
            ),
        })
        return context




class ClientListView(ClientAccessMixin, ListView):
    """Показывает каталог клиентов с фильтрами и постраничной навигацией."""

    model = Client
    template_name = "core/clients.html"
    context_object_name = "clients"
    paginate_by = 20
    sort_options = {
        "name": ("name", "pk"),
        "newest": ("-created_at", "-pk"),
        "oldest": ("created_at", "pk"),
        "events": ("-events_count", "name", "pk"),
    }

    def get_queryset(self):
        queryset = Client.objects.select_related("lead", "manager").annotate(events_count=Count("events"))
        self.search_query = self.request.GET.get("q", "").strip()
        self.client_type = self.request.GET.get("client_type", "")
        self.segment = self.request.GET.get("segment", "")
        self.manager_filter = self.request.GET.get("manager", "")
        self.sort = self.request.GET.get("sort", "name")
        if self.client_type not in dict(Client.ClientType.choices):
            self.client_type = ""
        if self.segment not in dict(Client.Segment.choices):
            self.segment = ""
        if self.sort not in self.sort_options:
            self.sort = "name"
        if self.client_type:
            queryset = queryset.filter(client_type=self.client_type)
        if self.segment:
            queryset = queryset.filter(segment=self.segment)
        if self.manager_filter == "unassigned":
            queryset = queryset.filter(manager__isnull=True)
        elif self.manager_filter.isdigit():
            queryset = queryset.filter(manager_id=self.manager_filter)
        else:
            self.manager_filter = ""
        queryset = queryset.order_by(*self.sort_options[self.sort])
        if self.search_query:
            # Python casefold сохраняет корректный поиск кириллицы в локальной SQLite.
            return [item for item in queryset.iterator() if client_matches_search(item, self.search_query)]
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        for item in context["clients"]:
            item.contact_items = client_contact_items(item)
        managers = User.objects.filter(managed_clients__isnull=False).distinct().order_by("username")
        selected_manager = next((item for item in managers if str(item.pk) == self.manager_filter), None)
        context.update({
            "search_query": self.search_query,
            "client_type_filter": self.client_type,
            "client_segment_filter": self.segment,
            "client_manager_filter": self.manager_filter,
            "client_sort": self.sort,
            "client_types": Client.ClientType.choices,
            "client_segments": Client.Segment.choices,
            "client_managers": managers,
            "selected_type": dict(Client.ClientType.choices).get(self.client_type),
            "selected_segment": dict(Client.Segment.choices).get(self.segment),
            "selected_manager": selected_manager,
            "has_filters": bool(self.search_query or self.client_type or self.segment or self.manager_filter),
            "extra_filters_active": bool(self.manager_filter or self.segment or self.sort != "name"),
            "client_metrics": Client.objects.aggregate(
                total=Count("pk"),
                companies=Count("pk", filter=Q(client_type=Client.ClientType.B2B)),
                individuals=Count("pk", filter=Q(client_type=Client.ClientType.B2C)),
                vip=Count("pk", filter=Q(segment=Client.Segment.VIP)),
            ),
        })
        params = self.request.GET.copy()
        params.pop("page", None)
        context["pagination_query"] = params.urlencode()
        return context


class ClientDetailView(ClientAccessMixin, DetailView):
    """Карточка клиента, доступная сотрудникам с правом просмотра клиентов."""

    model = Client
    template_name = "core/client_detail.html"
    context_object_name = "crm_client"

    def get_queryset(self):
        return Client.objects.select_related("lead", "manager")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["contact_items"] = client_contact_items(self.object)
        context["client_events"] = self.object.events.select_related("event_format").order_by("-date", "-pk")
        context["events_count"] = context["client_events"].count()
        return context


class ClientAutocompleteView(ClientAccessMixin, View):
    """Возвращает до восьми совпадений с прямыми ссылками на карточки."""

    def get(self, request):
        query = request.GET.get("q", "").strip()
        matches = (
            item for item in Client.objects.order_by("name", "pk").iterator()
            if client_matches_search(item, query)
        ) if len(query) >= 2 else ()
        response = JsonResponse({"results": [
            {"id": item.pk, "name": item.name, "phone": item.phone, "email": item.email,
             "url": reverse("core:client_detail", kwargs={"pk": item.pk})}
            for item in islice(matches, 8)
        ]})
        response["Cache-Control"] = "no-store"
        return response


class EventListView(CRMLoginRequiredMixin, ListView):
    """Показывает рабочий каталог с проверенными фильтрами и постраничной сводкой."""

    model = Event
    template_name = "core/events.html"
    context_object_name = "events"
    paginate_by = 20
    sort_options = {
        "date_asc": ("date", "pk"),
        "date_desc": ("-date", "-pk"),
        "created_desc": ("-created_at", "-pk"),
    }
    active_statuses = ACTIVE_EVENT_STATUSES

    def get_queryset(self):
        self.today = timezone.localdate()
        self.filter_form = EventDirectoryFilterForm(self.request.GET)
        form_valid = self.filter_form.is_valid()
        filters = self.filter_form.cleaned_data
        self.scope = filters.get("scope", "active")
        self.period = filters.get("period", "all")
        self.sort = filters.get("sort", "date_asc")
        queryset = Event.objects.select_related("client", "manager")
        if not form_valid:
            return queryset.none().order_by(*self.sort_options[self.sort])
        if self.scope == "active":
            queryset = queryset.filter(status__in=self.active_statuses)
        elif self.scope == "archive":
            queryset = queryset.filter(status__in=(Event.Status.COMPLETED, Event.Status.CANCELLED))
        if filters["status"] == "not_cancelled":
            queryset = queryset.exclude(status=Event.Status.CANCELLED)
        elif filters["status"]:
            queryset = queryset.filter(status=filters["status"])
        if filters["event_format"]:
            queryset = queryset.filter(event_format_id=filters["event_format"])
        if self.period == "this_month":
            queryset = queryset.filter(
                date__gte=self.today.replace(day=1),
                date__lte=self.today.replace(day=calendar.monthrange(self.today.year, self.today.month)[1]),
            )
        elif self.period == "next_30":
            queryset = queryset.filter(date__gte=self.today, date__lte=self.today + timezone.timedelta(days=29))
        elif self.period == "custom":
            if filters["date_from"]:
                queryset = queryset.filter(date__gte=filters["date_from"])
            if filters["date_to"]:
                queryset = queryset.filter(date__lte=filters["date_to"])
        if filters["manager"] == "unassigned":
            queryset = queryset.filter(manager__isnull=True)
        elif filters["manager"]:
            queryset = queryset.filter(manager_id=filters["manager"])
        attention_filter = filters["attention"]
        if attention_filter == "risks":
            queryset = queryset.filter(risks__isnull=False, status__in=self.active_statuses).distinct()
        elif attention_filter == "outcomes":
            queryset = events_missing_outcomes(queryset, self.today)
        elif attention_filter == "unassigned_manager":
            queryset = queryset.filter(manager__isnull=True, status__in=self.active_statuses)
        elif attention_filter == "overdue_tasks":
            queryset = queryset.filter(
                tasks__deadline__lt=self.today,
                tasks__status__in=(EventTask.Status.TODO, EventTask.Status.IN_PROGRESS),
                status__in=self.active_statuses,
            ).distinct()
        if filters["q"]:
            # SQLite не поддерживает регистронезависимый поиск кириллицы штатным icontains.
            candidates = queryset.select_related(None).select_related("client").only("pk", "title", "city", "client__name")
            matching_ids = [event.pk for event in candidates.iterator() if event_matches_search(event, filters["q"])]
            queryset = queryset.filter(pk__in=matching_ids)
        if self.sort == "date_asc" and self.scope == "active":
            queryset = queryset.annotate(
                directory_past=Case(When(date__lt=self.today, then=Value(1)), default=Value(0), output_field=IntegerField())
            ).order_by("directory_past", "date", "pk")
            return queryset
        return queryset.order_by(*self.sort_options[self.sort])

    @staticmethod
    def related_count(model, **filters):
        counts = model.objects.filter(event_id=OuterRef("pk"), **filters).order_by().values("event_id").annotate(
            total=Count("pk")
        ).values("total")[:1]
        return Coalesce(Subquery(counts, output_field=IntegerField()), Value(0))

    def annotate_page(self, queryset):
        """Считает просроченные задачи только для текущей страницы каталога."""

        return queryset.annotate(
            overdue_tasks_count=self.related_count(
                EventTask, status__in=(EventTask.Status.TODO, EventTask.Status.IN_PROGRESS), deadline__lt=self.today,
            ),
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        events = self.annotate_page(context["events"])
        for event in events:
            event.directory_days_until = (event.date - self.today).days
            event.directory_active = event.status in self.active_statuses
            event.directory_date_overdue = event.directory_active and event.directory_days_until < 0
            event.directory_status_kind = {
                Event.Status.PLANNING: "soft", Event.Status.IN_PROGRESS: "",
                Event.Status.COMPLETED: "success", Event.Status.CANCELLED: "soft",
            }.get(event.status, "soft")
        context["events"] = context["object_list"] = context["page_obj"].object_list = events
        filters = self.filter_form.cleaned_data
        attention_filter = filters.get("attention", "")
        context.update({
            "filter_form": self.filter_form,
            "search_query": filters.get("q", self.filter_form.data.get("q", "")),
            "event_status_filter": filters.get("status", ""),
            "event_format_filter": filters.get("event_format", ""),
            "event_date_from": self.filter_form.data.get("date_from", ""),
            "event_date_to": self.filter_form.data.get("date_to", ""),
            "event_month_filter": self.request.GET.get("month", ""),
            "event_manager_filter": filters.get("manager", ""),
            "event_attention_filter": attention_filter,
            "event_scope": self.scope,
            "event_page_title": {"active": "Активные мероприятия", "all": "Все мероприятия", "archive": "Архив мероприятий"}[self.scope],
            "mobile_filters_open": bool(
                filters.get("status") or self.period != "all" or filters.get("event_format")
                or filters.get("manager") or attention_filter or self.sort != "date_asc" or self.filter_form.errors
            ),
            "event_period": self.period,
            "event_sort": self.sort,
            "event_managers": self.filter_form.event_managers,
            "event_statuses": ([("not_cancelled", "Кроме отменённых")] if self.scope == "all" else []) + [
                (value, label) for value, label in Event.Status.choices
                if self.scope == "all" or (value in self.active_statuses) == (self.scope == "active")
            ],
            "event_formats": self.filter_form.event_formats,
            "filtered_count": context["paginator"].count,
            "advanced_filters_open": bool(
                filters.get("event_format") or filters.get("manager") or attention_filter or self.sort != "date_asc"
                or any(field in self.filter_form.errors for field in ("event_format", "manager", "attention", "sort"))
            ),
            "has_filters": bool(
                filters.get("q") or filters.get("status") or filters.get("event_format") or filters.get("manager")
                or attention_filter or self.period != "all" or self.scope != "active" or self.sort != "date_asc"
                or self.filter_form.errors
            ),
            "attention_label": {
                "risks": "Показаны мероприятия с рисками.",
                "outcomes": "Показаны прошедшие мероприятия без итогов.",
                "unassigned_manager": "Показаны мероприятия без ответственного менеджера.",
                "overdue_tasks": "Показаны мероприятия с просроченными задачами.",
            }.get(attention_filter, ""),
        })
        params = self.request.GET.copy()
        params.pop("page", None)
        context["pagination_query"] = params.urlencode()
        scope_tabs = []
        for scope, label in EventDirectoryFilterForm.SCOPE_CHOICES:
            tab_params = params.copy()
            tab_params["scope"] = scope
            if scope == "archive":
                tab_params.pop("attention", None)
            status = filters.get("status")
            if (scope == "active" and status and status not in self.active_statuses) or (
                scope == "archive" and status in self.active_statuses
            ):
                tab_params.pop("status", None)
            scope_tabs.append({
                "label": label, "url": f"{reverse('core:events')}?{tab_params.urlencode()}", "active": self.scope == scope,
            })
        context["scope_tabs"] = scope_tabs
        return context


class EventAutocompleteView(CRMLoginRequiredMixin, View):
    """Возвращает совпадения для подсказок в поиске мероприятий."""

    def get(self, request):
        """Ищет мероприятия по названию, клиенту или городу после двух символов."""

        query = request.GET.get("q", "").strip()
        matches = (
            event for event in Event.objects.select_related("client").only("pk", "title", "city", "client__name").order_by(
                "date", "title", "id"
            ).iterator() if event_matches_search(event, query)
        ) if len(query) >= 2 else ()
        response = JsonResponse(
            {
                "results": [
                    {
                        "id": event.pk,
                        "title": event.title or str(event.client),
                        "client": str(event.client),
                        "city": event.city,
                        "url": reverse("core:event_detail", args=[event.pk]),
                    }
                    for event in islice(matches, 8)
                ]
            }
        )
        response["Cache-Control"] = "no-store"
        return response


EVENT_FILTER_CHOICES = {
    "task_filter": {"all", "open", "overdue", "done"},
    "expense_filter": {"all", *EventExpense.PaymentStatus.values},
    "vendor_filter": {"all", *EventVendor.Status.values},
    "communication_filter": {"all", *EventCommunication.Type.values},
    "document_filter": {"all", *EventDocument.Status.values},
}


def event_filter_params(values):
    """Оставляет только поддерживаемые фильтры вкладок мероприятия."""
    return {key: values.get(key) for key, choices in EVENT_FILTER_CHOICES.items()
            if values.get(key) in choices - {"all"}}


def event_filter_context(request):
    """Читает нормализованное состояние, переданное через форму или ссылку."""
    raw = request.POST.get("event_filters") or request.GET.get("event_filters", "")
    parsed = parse_qs(raw[:1000])
    return urlencode(event_filter_params({key: values[-1] for key, values in parsed.items()}))


def event_task_return_query(request):
    params = {"return_tab": "tasks"}
    filters = event_filter_context(request)
    if filters:
        params["event_filters"] = filters
    return urlencode(params)


def event_return_url(request, event_id, tab):
    if tab not in {"tasks", "timeline", "risks", "outcome", "expenses", "vendors", "communications", "documents"}:
        tab = "tasks"
    filters = event_filter_context(request)
    query = f"tab={tab}" + (f"&{filters}" if filters else "")
    return f"{reverse('core:event_detail', args=[event_id])}?{query}#event-tabs"


class EventDetailView(CRMLoginRequiredMixin, DetailView):
    """Рабочая карточка мероприятия с вкладками, фильтрами и связанной операционной информацией."""

    model = Event
    template_name = "core/event_detail.html"
    context_object_name = "event"

    def get_tab_filter_links(self, selected_filters, tab, filter_key, options):
        path = reverse("core:event_detail", args=[self.object.pk])
        params = {"tab": tab, **selected_filters}
        for value, label in options:
            query = urlencode({**params, filter_key: value})
            yield {"value": value, "label": label, "url": f"{path}?{query}#event-tabs"}

    def get_queryset(self):
        """Загружает мероприятие вместе со связанными блоками для карточки."""

        return (
            Event.objects.select_related("client", "lead", "event_format", "manager")
            .prefetch_related(
                "tasks__responsible",
                "timeline_items",
                "risks",
                "outcome",
                "expenses",
                "event_vendors__vendor",
                "communications__manager",
                "documents",
            )
        )

    def get_context_data(self, **kwargs):
        """Готовит вкладки, фильтры и статусную сводку карточки мероприятия."""

        context = super().get_context_data(**kwargs)
        today = timezone.localdate()
        try:
            can_view_finance = self.request.user.crm_profile.can_view_finance
        except TeamMemberProfile.DoesNotExist:
            can_view_finance = False

        active_tab = self.request.GET.get("tab", "tasks")
        if active_tab not in {
            "tasks",
            "timeline",
            "risks",
            "outcome",
            "expenses",
            "vendors",
            "communications",
            "documents",
        }:
            active_tab = "tasks"
        if active_tab == "expenses" and not can_view_finance:
            active_tab = "tasks"
        task_filter = self.request.GET.get("task_filter", "all")
        expense_filter = self.request.GET.get("expense_filter", "all")
        vendor_filter = self.request.GET.get("vendor_filter", "all")
        selected_filters = event_filter_params(self.request.GET)
        communication_filter = selected_filters.get("communication_filter", "all")
        document_filter = selected_filters.get("document_filter", "all")

        tasks = self.object.tasks.select_related("responsible").all()
        timeline_items = self.object.timeline_items.all()
        risks = self.object.risks.all()
        outcome = getattr(self.object, "outcome", None)
        expenses = self.object.expenses.all()
        event_vendors = self.object.event_vendors.select_related("vendor").all()
        communications = self.object.communications.select_related("manager").order_by("-date", "-pk")
        documents = self.object.documents.all()

        if task_filter == "open":
            tasks = tasks.exclude(status=EventTask.Status.DONE)
        elif task_filter == "overdue":
            tasks = tasks.exclude(status=EventTask.Status.DONE).filter(deadline__lt=today)
        elif task_filter == "done":
            tasks = tasks.filter(status=EventTask.Status.DONE)

        if expense_filter in {choice[0] for choice in EventExpense.PaymentStatus.choices}:
            expenses = expenses.filter(payment_status=expense_filter)

        if vendor_filter in {choice[0] for choice in EventVendor.Status.choices}:
            event_vendors = event_vendors.filter(status=vendor_filter)

        if communication_filter in {choice[0] for choice in EventCommunication.Type.choices}:
            communications = communications.filter(communication_type=communication_filter)

        if document_filter in {choice[0] for choice in EventDocument.Status.choices}:
            documents = documents.filter(status=document_filter)

        if active_tab == "communications":
            context["communication_filters"] = self.get_tab_filter_links(
                selected_filters, "communications", "communication_filter",
                (("all", "Все"), ("call", "Звонки"), ("message", "Сообщения"), ("meeting", "Встречи")),
            )
        elif active_tab == "documents":
            context["document_filters"] = self.get_tab_filter_links(
                selected_filters, "documents", "document_filter",
                (("all", "Все"), ("draft", "Черновики"), ("sent", "Отправлены"), ("signed", "Подписаны")),
            )
        context["event_filters"] = urlencode(selected_filters)
        context["event_filter_prefix"] = urlencode(selected_filters) + "&" if selected_filters else ""
        context["today"] = today
        context["event_date_overdue"] = (
            self.object.date < today
            and self.object.status in {Event.Status.PLANNING, Event.Status.IN_PROGRESS}
        )
        context["active_tab"] = active_tab
        context["task_filter"] = task_filter
        context["expense_filter"] = expense_filter
        context["vendor_filter"] = vendor_filter
        context["communication_filter"] = communication_filter
        context["document_filter"] = document_filter
        context["detail_tasks"] = tasks
        context["detail_timeline_items"] = timeline_items
        context["detail_risks"] = risks
        context["event_outcome"] = outcome
        context["detail_expenses"] = expenses if can_view_finance else EventExpense.objects.none()
        context["detail_event_vendors"] = event_vendors
        context["detail_communications"] = communications
        context["detail_documents"] = documents
        context["event_status_summary"] = {
            "open_tasks": self.object.tasks.exclude(status=EventTask.Status.DONE).count(),
            "overdue_tasks": self.object.tasks.exclude(status=EventTask.Status.DONE).filter(deadline__lt=today).count(),
            "total_expenses": self.object.total_expenses,
            "approved_vendors": self.object.event_vendors.filter(status=EventVendor.Status.APPROVED).count(),
            "signed_documents": self.object.documents.filter(status=EventDocument.Status.SIGNED).count(),
            "total_documents": self.object.documents.count(),
            "total_vendors": self.object.event_vendors.count(),
        }
        context["overdue_tasks_count"] = self.object.tasks.exclude(status=EventTask.Status.DONE).filter(
            deadline__lt=today
        ).count()
        return context


TASK_FILTERS = {"all", "open", "overdue", "done"}
TASK_SORTS = {
    "priority": "Сначала открытые",
    "deadline": "По сроку: сначала ближайшие",
    "deadline_desc": "По сроку: сначала поздние",
    "newest": "Сначала новые",
}


def task_list_params(query):
    """Нормализует только поддерживаемые параметры списка задач."""
    params = {}
    search = query.get("q", "").strip()[:200]
    if search:
        params["q"] = search
    state = query.get("filter", "all")
    if state in TASK_FILTERS - {"all"}:
        params["filter"] = state
    event = query.get("event", "")
    if event.isascii() and event.isdecimal() and len(event) <= 18 and int(event) > 0:
        params["event"] = str(int(event))
    if query.get("mine") == "1":
        params["mine"] = "1"
    sort = query.get("sort", "priority")
    if sort in TASK_SORTS and sort != "priority":
        params["sort"] = sort
    page = query.get("page", "")
    if page.isascii() and page.isdecimal() and len(page) <= 9 and int(page) > 1:
        params["page"] = str(int(page))
    return params


def task_list_url(params):
    query = urlencode(params)
    return reverse("core:tasks") + (f"?{query}" if query else "")


def safe_task_return_url(value):
    """Разрешает возврат только в локальный список задач без произвольных URL."""
    try:
        target = urlsplit(value)
    except ValueError:
        return None
    if target.scheme or target.netloc or target.path != reverse("core:tasks"):
        return None
    query = {key: values[-1] for key, values in parse_qs(target.query).items()}
    return task_list_url(task_list_params(query))


class TaskListView(CRMLoginRequiredMixin, ListView):
    """Рабочий список задач с поиском, фильтрами, сортировкой и страницами."""

    model = EventTask
    template_name = "core/tasks.html"
    context_object_name = "tasks"
    paginate_by = 20

    def get_queryset(self):
        self.params = task_list_params(self.request.GET)
        today = timezone.localdate()
        queryset = EventTask.objects.select_related("event__client", "responsible")
        if self.params.get("event"):
            queryset = queryset.filter(event_id=self.params["event"])
        if self.params.get("mine"):
            queryset = queryset.filter(responsible=self.request.user)
        if self.params.get("q"):
            # SQLite не обеспечивает регистронезависимый поиск кириллицы.
            query = self.params["q"].casefold()
            ids = [task.pk for task in queryset if any(
                query in value.casefold() for value in
                (task.title, task.description, task.event.title, task.event.client.name)
            )]
            queryset = queryset.filter(pk__in=ids)
        self.task_scope = queryset
        state = self.params.get("filter", "all")
        if state == "open":
            queryset = queryset.exclude(status=EventTask.Status.DONE)
        elif state == "overdue":
            queryset = queryset.exclude(status=EventTask.Status.DONE).filter(deadline__lt=today)
        elif state == "done":
            queryset = queryset.filter(status=EventTask.Status.DONE)
        sort = self.params.get("sort", "priority")
        if sort == "newest":
            return queryset.order_by("-pk")
        if sort == "deadline_desc":
            return queryset.order_by(F("deadline").desc(nulls_last=True), "pk")
        if sort == "deadline":
            return queryset.order_by(F("deadline").asc(nulls_last=True), "pk")
        return queryset.annotate(
            done_order=Case(When(status=EventTask.Status.DONE, then=Value(1)), default=Value(0))
        ).order_by("done_order", F("deadline").asc(nulls_last=True), "pk")

    def paginate_queryset(self, queryset, page_size):
        paginator = self.get_paginator(queryset, page_size)
        page = paginator.get_page(self.params.get("page", "1"))
        return paginator, page, page.object_list, page.has_other_pages()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        today = timezone.localdate()
        params = self.params.copy()
        params.pop("page", None)
        active_filter = params.get("filter", "all")
        stats = self.task_scope.aggregate(
            total=Count("pk"),
            open=Count("pk", filter=~Q(status=EventTask.Status.DONE)),
            overdue=Count("pk", filter=~Q(status=EventTask.Status.DONE) & Q(deadline__lt=today)),
            done=Count("pk", filter=Q(status=EventTask.Status.DONE)),
        )
        tabs = []
        for value, label in (("all", "Всего задач"), ("open", "Открытые"),
                             ("overdue", "Просроченные"), ("done", "Завершённые")):
            tab_params = {key: item for key, item in params.items() if key != "filter"}
            if value != "all":
                tab_params["filter"] = value
            tabs.append({"url": task_list_url(tab_params), "label": label,
                         "count": stats["total" if value == "all" else value], "active": value == active_filter})
        return_params = params.copy()
        if context["page_obj"].number > 1:
            return_params["page"] = str(context["page_obj"].number)
        return_url = task_list_url(return_params)
        context.update(
            today=today, active_filter=active_filter, task_stats=stats, task_tabs=tabs,
            task_page_title={"all": "Все задачи", "open": "Открытые задачи", "overdue": "Просроченные задачи", "done": "Завершённые задачи"}[active_filter],
            task_search=params.get("q", ""), task_event=params.get("event", ""),
            task_mine=params.get("mine") == "1", task_sort=params.get("sort", "priority"),
            task_sorts=TASK_SORTS.items(),
            task_events=Event.objects.select_related("client").order_by("date", "title", "pk"),
            pagination_query=urlencode(params), task_return_url=return_url,
            task_return_query=urlencode({"return_to": return_url}),
        )
        return context


class TaskDetailView(CRMLoginRequiredMixin, DetailView):
    """Показывает отдельную карточку задачи и ее состояние относительно дедлайна."""

    model = EventTask
    template_name = "core/task_detail.html"
    context_object_name = "task"

    def get_queryset(self):
        return EventTask.objects.select_related("responsible", "event__client", "event__event_format")

    def get_context_data(self, **kwargs):
        """Добавляет флаги просрочки и дедлайна на сегодня."""

        context = super().get_context_data(**kwargs)
        today = timezone.localdate()
        context["today"] = today
        context["is_overdue"] = bool(
            self.object.deadline and self.object.deadline < today and self.object.status != EventTask.Status.DONE
        )
        context["is_due_today"] = bool(
            self.object.deadline and self.object.deadline == today and self.object.status != EventTask.Status.DONE
        )
        return_url = safe_task_return_url(self.request.GET.get("return_to", ""))
        if self.request.GET.get("return_tab") == "tasks":
            context["task_return_tab"] = "tasks"
            context["event_filters"] = event_filter_context(self.request)
            context["task_return_query"] = event_task_return_query(self.request)
            context["task_event_return_url"] = event_return_url(self.request, self.object.event_id, "tasks")
        elif return_url:
            context["task_return_url"] = return_url
            context["task_return_query"] = urlencode({"return_to": return_url})
        return context


class EventFormatListView(CRMLoginRequiredMixin, ListView):
    """Отображает справочник типов мероприятий."""

    model = EventFormat
    template_name = "core/formats.html"
    context_object_name = "formats"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        for event_format in context["formats"]:
            name = event_format.name.strip().casefold()
            if name.startswith("корпоратив"):
                artwork = "corporate"
            elif name.startswith(("свадьб", "свадеб")):
                artwork = "wedding"
            else:
                artwork = "celebration"
            event_format.artwork_path = f"img/formats/{artwork}.svg"
        return context


VENDOR_SORTS = {
    "name": "По названию", "rating": "Сначала высокий рейтинг",
    "reliability": "Сначала надёжные", "cost": "Сначала доступные",
}


def vendor_list_params(query):
    """Оставляет только поддерживаемые параметры каталога подрядчиков."""
    params = {}
    search = query.get("q", "").strip()[:200]
    if search:
        params["q"] = search
    for key in ("role", "event_format"):
        value = query.get(key, "")
        if value.isascii() and value.isdecimal() and len(value) <= 18 and int(value) > 0:
            params[key] = str(int(value))
    if query.get("blacklisted") in {"yes", "no"}:
        params["blacklisted"] = query["blacklisted"]
    sort = query.get("sort", "name")
    if sort in VENDOR_SORTS and sort != "name":
        params["sort"] = sort
    return params


def vendor_list_url(params):
    query = urlencode(params)
    return reverse("core:vendors") + (f"?{query}" if query else "")


def safe_vendor_return_url(value):
    """Разрешает возврат только в локальный каталог подрядчиков."""
    try:
        target = urlsplit(value)
    except ValueError:
        return None
    if target.scheme or target.netloc or target.path != reverse("core:vendors"):
        return None
    query = {key: values[-1] for key, values in parse_qs(target.query).items()}
    return vendor_list_url(vendor_list_params(query))


def vendor_profile_url(pk, return_url):
    return reverse("core:vendor_detail", args=[pk]) + "?" + urlencode({"return_to": return_url})


class VendorListView(CRMLoginRequiredMixin, ListView):
    """Отображает справочник подрядчиков с поиском и фильтрами."""

    model = Vendor
    template_name = "core/vendors.html"
    context_object_name = "vendors"

    def get_queryset(self):
        """Фильтрует и сортирует подрядчиков для рабочего каталога."""

        queryset = Vendor.objects.prefetch_related("event_formats", "role_categories")
        self.params = vendor_list_params(self.request.GET)
        search_query = self.params.get("q", "")
        blacklist_filter = self.params.get("blacklisted", "")
        format_filter = self.params.get("event_format", "")
        role_filter = self.params.get("role", "")
        requested_sort = self.params.get("sort", "name")

        if blacklist_filter in {"yes", "no"}:
            queryset = queryset.filter(blacklisted=blacklist_filter == "yes")
        if format_filter.isdigit():
            queryset = queryset.filter(event_formats__id=format_filter).distinct()
        if role_filter.isdigit():
            queryset = queryset.filter(role_categories__id=role_filter).distinct()

        ordering = {
            "name": ("name",),
            "rating": ("-rating", "name"),
            "reliability": ("-reliability", "name"),
            "cost": ("avg_cost", "name"),
        }
        try:
            can_view_finance = self.request.user.crm_profile.can_view_finance
        except TeamMemberProfile.DoesNotExist:
            can_view_finance = False
        if requested_sort == "cost" and not can_view_finance:
            requested_sort = "name"
            self.params.pop("sort", None)
        self.vendor_sort = requested_sort if requested_sort in ordering else "name"
        queryset = queryset.order_by(*ordering[self.vendor_sort])
        if search_query:
            queryset = [vendor for vendor in queryset if vendor_matches_search(vendor, search_query)]

        return queryset

    def get_context_data(self, **kwargs):
        """Передаёт в шаблон значения фильтров и доступные форматы."""

        context = super().get_context_data(**kwargs)
        context["vendor_search_query"] = self.params.get("q", "")
        context["vendor_blacklist_filter"] = self.params.get("blacklisted", "")
        context["vendor_format_filter"] = self.params.get("event_format", "")
        context["vendor_role_filter"] = self.params.get("role", "")
        context["vendor_sort"] = getattr(self, "vendor_sort", "name")
        context["vendor_sort_label"] = VENDOR_SORTS[context["vendor_sort"]]
        context["vendor_extra_filters_active"] = bool(
            context["vendor_format_filter"] or context["vendor_blacklist_filter"] or context["vendor_sort"] != "name"
        )
        context["vendor_return_url"] = vendor_list_url(self.params)
        context["vendor_return_query"] = urlencode({"return_to": context["vendor_return_url"]})
        context["vendor_formats"] = EventFormat.objects.order_by("name")
        context["vendor_roles"] = VendorRole.objects.filter(is_active=True).order_by("order", "name")
        context["vendor_selected_format"] = EventFormat.objects.filter(
            pk=context["vendor_format_filter"] if context["vendor_format_filter"].isdigit() else None
        ).first()
        context["vendor_selected_role"] = VendorRole.objects.filter(
            pk=context["vendor_role_filter"] if context["vendor_role_filter"].isdigit() else None
        ).first()
        return context


class VendorDetailView(CRMLoginRequiredMixin, DetailView):
    """Показывает профиль подрядчика, историю назначений и финансовую сводку."""

    model = Vendor
    template_name = "core/vendor_detail.html"
    context_object_name = "vendor"
    queryset = Vendor.objects.prefetch_related("event_formats", "role_categories")

    def get_context_data(self, **kwargs):
        """Собирает показатели и историю сотрудничества с учётом финансового доступа."""

        context = super().get_context_data(**kwargs)
        context["vendor_return_url"] = safe_vendor_return_url(self.request.GET.get("return_to", "")) or reverse("core:vendors")
        context["vendor_return_query"] = urlencode({"return_to": context["vendor_return_url"]})
        assignments = self.object.event_assignments.select_related(
            "event",
            "event__client",
            "event__event_format",
        ).annotate(
            expense_amount_total=Sum("expenses__amount"),
            paid_amount_total=Sum("expenses__paid_amount"),
        ).order_by("-event__date", "-id")
        context["vendor_assignments"] = assignments
        context["vendor_summary"] = {
            "events": assignments.values("event_id").distinct().count(),
            "approved": assignments.filter(status=EventVendor.Status.APPROVED).count(),
            "completed": assignments.filter(event__status=Event.Status.COMPLETED).count(),
        }

        try:
            can_view_finance = self.request.user.crm_profile.can_view_finance
        except TeamMemberProfile.DoesNotExist:
            can_view_finance = False

        if can_view_finance:
            assignment_totals = self.object.event_assignments.aggregate(total_cost=Sum("cost"))
            expense_totals = EventExpense.objects.filter(
                vendor_assignment__vendor=self.object
            ).aggregate(total=Sum("amount"), paid=Sum("paid_amount"))
            total = expense_totals["total"] or 0
            paid = expense_totals["paid"] or 0
            context["vendor_finance_summary"] = {
                "total_cost": assignment_totals["total_cost"] or 0,
                "expenses": total,
                "paid": paid,
                "remaining": total - paid,
            }

        return context


class VendorAutocompleteView(CRMLoginRequiredMixin, View):
    """Возвращает совпадения для подсказок в поиске подрядчиков."""

    def get(self, request):
        """Ищет подрядчиков по имени, ролям или контактам после двух символов."""

        query = request.GET.get("q", "").strip()
        if len(query) < 2:
            return JsonResponse({"results": []})

        vendors = [
            vendor
            for vendor in Vendor.objects.order_by("name", "id")
            if vendor_matches_search(vendor, query)
        ][:8]
        return JsonResponse(
            {
                "results": [
                    {
                        "id": vendor.pk,
                        "name": vendor.name,
                        "roles": vendor.role_label,
                        "contacts": vendor.contact_summary,
                    }
                    for vendor in vendors
                ]
            }
        )


class PackageListView(CRMLoginRequiredMixin, ListView):
    """Отображает пакеты услуг с привязкой к формату мероприятия."""

    model = ServicePackage
    template_name = "core/packages.html"
    context_object_name = "packages"
    queryset = ServicePackage.objects.select_related("event_format")


class CalendarView(CRMLoginRequiredMixin, ListView):
    """Календарь месяца с одинаковыми данными для сетки и мобильной повестки."""

    model = Event
    template_name = "core/calendar.html"
    context_object_name = "events"

    def get_queryset(self):
        self.today = timezone.localdate()
        try:
            self.month = date.fromisoformat(self.request.GET.get("month", "") + "-01")
            if not 2 <= self.month.year <= 9998:
                raise ValueError
        except ValueError:
            self.month = self.today.replace(day=1)
        self.status = self.request.GET.get("status", "")
        if self.status not in dict(Event.Status.choices):
            self.status = ""
        self.managers = User.objects.filter(managed_events__isnull=False).distinct().order_by("first_name", "username", "pk")
        self.manager = self.request.GET.get("manager", "")
        if self.manager != "unassigned" and self.manager not in {str(user.pk) for user in self.managers}:
            self.manager = ""
        queryset = Event.objects.select_related("client", "manager", "event_format").filter(
            date__year=self.month.year, date__month=self.month.month,
        ).order_by("date", "pk")
        if self.status:
            queryset = queryset.filter(status=self.status)
        if self.manager == "unassigned":
            queryset = queryset.filter(manager__isnull=True)
        elif self.manager:
            queryset = queryset.filter(manager_id=int(self.manager))
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        by_day = {}
        for event in context["events"]:
            by_day.setdefault(event.date, []).append(event)
        weeks = []
        for week in calendar.Calendar(firstweekday=0).monthdatescalendar(self.month.year, self.month.month):
            weeks.append([{
                "date": day, "in_month": day.month == self.month.month,
                "today": day == self.today, "events": by_day.get(day, []),
            } for day in week])

        def month_url(month):
            params = {"month": month.isoformat()[:7]}
            if self.status:
                params["status"] = self.status
            if self.manager:
                params["manager"] = self.manager
            return "?" + urlencode(params)

        year, month = self.month.year, self.month.month
        previous = date(year - (month == 1), 12 if month == 1 else month - 1, 1)
        following = date(year + (month == 12), 1 if month == 12 else month + 1, 1)
        context.update(
            calendar_month=self.month, month_value=self.month.isoformat()[:7],
            calendar_weeks=weeks,
            agenda_days=[{"date": day, "today": day == self.today, "events": events} for day, events in by_day.items()],
            previous_url=month_url(previous), next_url=month_url(following),
            today_url=month_url(self.today.replace(day=1)),
            reset_url=month_url(self.month).split("&")[0],
            calendar_status=self.status, calendar_manager=self.manager,
            calendar_statuses=Event.Status.choices, calendar_managers=self.managers,
        )
        return context


class AnalyticsView(AnalyticsAccessMixin, TemplateView):
    """Отчёт по лидам и мероприятиям и отдельная текущая загрузка команды."""

    template_name = "core/analytics.html"
    month_names = (
        "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
        "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
    )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        period = self.request.GET.get("period", "all")
        if period not in {"all", "6m", "12m"}:
            period = "all"
        period_start, period_end = analytics_period_bounds(period)
        date_params = ({"date_from": period_start.isoformat(), "date_to": period_end.isoformat()}
                       if period_start else {})

        def list_url(name, params):
            url = reverse(f"core:{name}")
            return f"{url}?{urlencode(params)}" if params else url

        leads = Lead.objects.all()
        # Отменённые проекты не формируют объём работ и плановые финансовые показатели отчёта.
        events = Event.objects.exclude(status=Event.Status.CANCELLED)
        if period_start:
            leads = leads.filter(created_at__date__range=(period_start, period_end))
            events = events.filter(date__range=(period_start, period_end))
        total_leads = leads.count()
        converted_leads = leads.filter(client__isnull=False).count()
        total_events = events.count()

        stage_totals = dict(leads.order_by().values("stage_id").annotate(total=Count("id")).values_list("stage_id", "total"))
        pipeline_chart = [{
            "label": stage.name, "total": stage_totals.get(stage.pk, 0),
            "color": pipeline_stage_color(stage),
            "url": list_url("pipeline", {"stage": stage.pk, **date_params}),
        } for stage in PipelineStage.objects.order_by("order", "pk")] if total_leads else []
        if stage_totals.get(None):
            pipeline_chart.append({
                "label": "Без этапа", "total": stage_totals[None], "color": "rgba(100, 116, 139, 0.78)",
                "url": list_url("pipeline", {"stage": "unassigned", **date_params}),
            })
        source_totals = list(leads.values("source").annotate(total=Count("id")).order_by("-total", "source"))
        source_chart = [{
            "label": item["source"] or "Не указан", "total": item["total"],
            "url": list_url("leads", {
                **({"source": item["source"]} if item["source"] else {"source_empty": "1"}), **date_params,
            }),
        } for item in source_totals]

        monthly_totals = {}
        for event_date in events.values_list("date", flat=True):
            month = event_date.replace(day=1)
            monthly_totals[month] = monthly_totals.get(month, 0) + 1
        month_keys = sorted(monthly_totals)
        monthly_gaps_omitted = False
        if period_start:
            first_month, last_month = period_start, period_end.replace(day=1)
        elif month_keys:
            first_month, last_month = month_keys[0], month_keys[-1]
        else:
            first_month = last_month = None
        if first_month:
            month_count = (last_month.year - first_month.year) * 12 + last_month.month - first_month.month + 1
            # Не создаём тысячи пустых строк из-за ошибочно указанной даты проекта.
            if month_count <= 120:
                month_keys = [shift_months(first_month, index) for index in range(month_count)]
            else:
                monthly_gaps_omitted = True

        def month_label(month):
            return f"{self.month_names[month.month - 1]} {month.year}"

        def event_url(month=None):
            params = {"scope": "all", "status": "not_cancelled"}
            if month:
                params["month"] = month.isoformat()[:7]
            if period_start:
                start, end = period_start, period_end
                if month:
                    start = max(start, month)
                    end = min(end, month.replace(day=calendar.monthrange(month.year, month.month)[1]))
                params.update(period="custom", date_from=start.isoformat(), date_to=end.isoformat())
            return list_url("events", params)

        monthly_chart = [{
            "label": month_label(month), "total": monthly_totals.get(month, 0), "url": event_url(month),
        } for month in month_keys]

        # Текущая загрузка не ограничена историческим периодом отчёта: будущие
        # активные проекты также требуют работы, завершённые и отменённые — нет.
        manager_totals = list(Event.objects.filter(
            status__in=(Event.Status.PLANNING, Event.Status.IN_PROGRESS),
        ).order_by().values("manager_id").annotate(total=Count("id")).order_by("-total", "manager_id"))
        managers = User.objects.in_bulk(item["manager_id"] for item in manager_totals if item["manager_id"])
        team_chart = [{
            "label": (managers[item["manager_id"]].get_full_name() or managers[item["manager_id"]].get_username())
                     if item["manager_id"] else "Без ответственного",
            "total": item["total"],
            "url": list_url("events", {"scope": "active", "manager": item["manager_id"] or "unassigned"}),
        } for item in manager_totals]

        can_view_finance = self.request.user.crm_profile.can_view_finance
        finance_monthly_chart = []
        average_check = profit = None
        if can_view_finance:
            total_budget = Decimal("0")
            total_expenses = Decimal("0")
            finance_totals = {}
            for event in events.prefetch_related("expenses"):
                month = event.date.replace(day=1)
                row = finance_totals.setdefault(month, {"budget": Decimal("0"), "expenses": Decimal("0")})
                expenses = event.total_expenses
                row["budget"] += event.planned_budget
                row["expenses"] += expenses
                total_budget += event.planned_budget
                total_expenses += expenses
            if total_events:
                average_check = (total_budget / total_events).quantize(Decimal("0.01"))
                profit = total_budget - total_expenses
            finance_monthly_chart = [{
                "label": month_label(month),
                "budget": finance_totals.get(month, {}).get("budget", Decimal("0")),
                "expenses": finance_totals.get(month, {}).get("expenses", Decimal("0")),
                "url": event_url(month),
            } for month in month_keys]

        context.update(
            metrics={
                "conversion": round(converted_leads / total_leads * 100, 1) if total_leads else None,
                "average_check": average_check, "profit": profit,
                "total_leads": total_leads, "converted_leads": converted_leads, "total_events": total_events,
                "sources": source_totals, "team_load": team_chart,
            },
            total_leads=total_leads, converted_leads=converted_leads, total_events=total_events,
            analytics_period=period,
            analytics_period_choices=(("all", "Весь период"), ("6m", "Последние 6 месяцев"), ("12m", "Последние 12 месяцев")),
            analytics_period_start=period_start, analytics_period_end=period_end,
            analytics_excludes_cancelled=True,
            pipeline_url=list_url("pipeline", date_params), events_url=event_url(),
            pipeline_chart=pipeline_chart, source_chart=source_chart,
            monthly_chart=monthly_chart, team_chart=team_chart, finance_monthly_chart=finance_monthly_chart,
            pipeline_max=max((item["total"] for item in pipeline_chart), default=1) or 1,
            source_max=max((item["total"] for item in source_chart), default=1) or 1,
            team_max=max((item["total"] for item in team_chart), default=1) or 1,
            monthly_max=max((item["total"] for item in monthly_chart), default=1) or 1,
            finance_max=max((max(item["budget"], item["expenses"]) for item in finance_monthly_chart), default=1) or 1,
            monthly_gaps_omitted=monthly_gaps_omitted,
        )
        return context


class TeamView(SystemAccessMixin, ListView):
    """Список учётных записей с CRM-профилями и явными правами."""

    model = User
    template_name = "core/team.html"
    context_object_name = "team_users"
    paginate_by = 20
    role_labels = TEAM_ROLE_LABELS
    permission_labels = TEAM_PERMISSION_LABELS

    def get_queryset(self):
        self.search = self.request.GET.get("q", "").strip()
        self.role = self.request.GET.get("role", "")
        if self.role not in {*self.role_labels, "without_profile"}:
            self.role = ""
        self.activity = self.request.GET.get("activity", "")
        if self.activity not in {"active", "inactive"}:
            self.activity = ""
        users = User.objects.select_related("crm_profile").order_by("username", "pk")
        if self.role == "without_profile":
            users = users.filter(crm_profile__isnull=True)
        elif self.role:
            users = users.filter(crm_profile__role=self.role)
        if self.activity:
            users = users.filter(is_active=self.activity == "active")
        if self.search:
            # SQLite LIKE не сопоставляет регистр кириллицы: сравниваем Unicode в Python.
            words = self.search.casefold().split()
            matches = [pk for pk, *values in users.values_list("pk", "username", "first_name", "last_name", "email")
                       if all(any(word in value.casefold() for value in values) for word in words)]
            users = users.filter(pk__in=matches)
        return users

    def paginate_queryset(self, queryset, page_size):
        """После смены роли последняя страница фильтра может исчезнуть."""
        paginator = self.get_paginator(queryset, page_size, allow_empty_first_page=True)
        number = self.request.GET.get(self.page_kwarg) or 1
        page = paginator.get_page(paginator.num_pages if number == "last" else number)
        return paginator, page, page.object_list, page.has_other_pages()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        actor = self.request.user
        can_edit_users = actor.is_staff and actor.has_perm("auth.change_user")
        params = {key: value for key, value in (("q", self.search), ("role", self.role), ("activity", self.activity)) if value}
        return_params = dict(params)
        if context["page_obj"].number > 1:
            return_params["page"] = context["page_obj"].number
        return_url = reverse("core:team") + ("?" + urlencode(return_params) if return_params else "")
        rows = []
        for user in context["team_users"]:
            profile = getattr(user, "crm_profile", None)
            rights = [{"label": label, "allowed": bool(profile and getattr(profile, field))}
                      for field, label in self.permission_labels]
            rows.append({
                "user": user, "profile": profile,
                "role_label": self.role_labels.get(profile.role, profile.get_role_display()) if profile else "Без CRM-профиля",
                "rights": rights,
                "edit_user_url": reverse("admin:auth_user_change", args=[user.pk]) if can_edit_users else "",
                "access_url": reverse("core:team_access_update", args=[user.pk]) + "?" + urlencode({"return_to": return_url}),
                "account_url": reverse("core:team_account_update", args=[user.pk]) + "?" + urlencode({"return_to": return_url}),
            })
        context.update(
            team_rows=rows, team_search=self.search, team_role=self.role, team_activity=self.activity,
            team_roles=self.role_labels.items(), team_filters_active=bool(params), pagination_query=urlencode(params),
            team_advanced_active=bool(self.role or self.activity),
            add_user_url=reverse("core:team_create") + "?" + urlencode({"return_to": return_url}),
        )
        return context


def safe_team_return_url(value):
    """Сохраняет только локальный список сотрудников и известные условия."""
    try:
        target = urlsplit(value)
    except ValueError:
        return None
    if target.scheme or target.netloc or target.path != reverse("core:team"):
        return None
    raw = {key: values[-1] for key, values in parse_qs(target.query).items()}
    params = {}
    if raw.get("q", "").strip():
        params["q"] = raw["q"].strip()
    if raw.get("role") in {*TEAM_ROLE_LABELS, "without_profile"}:
        params["role"] = raw["role"]
    if raw.get("activity") in {"active", "inactive"}:
        params["activity"] = raw["activity"]
    page = raw.get("page", "")
    if page.isascii() and page.isdigit() and len(page) < 10 and int(page) > 1:
        params["page"] = int(page)
    return reverse("core:team") + ("?" + urlencode(params) if params else "")


class TeamWriteMixin(SystemAccessMixin):
    """Единый порядок блокировок для смены прав и активности сотрудников."""

    def get_success_url(self):
        raw = self.request.POST.get("return_to", self.request.GET.get("return_to", ""))
        return safe_team_return_url(raw) or reverse("core:team")

    def post(self, request, *args, **kwargs):
        # Проверяем актуальные права и сохраняем под теми же блокировками.
        with transaction.atomic():
            list(TeamMemberProfile.objects.select_for_update().order_by("pk").values_list("pk", flat=True))
            if not TeamMemberProfile.objects.filter(
                user_id=request.user.pk, user__is_active=True, can_manage_system=True,
            ).exists():
                raise PermissionDenied("Недостаточно прав для настройки доступа.")
            if "pk" in kwargs:
                self.target_user = get_object_or_404(User.objects.select_for_update(), pk=kwargs["pk"])
            return super().post(request, *args, **kwargs)

    def get_target_user(self):
        if not hasattr(self, "target_user"):
            self.target_user = get_object_or_404(User.objects.select_related("crm_profile"), pk=self.kwargs["pk"])
        return self.target_user


class TeamMemberAccessUpdateView(TeamWriteMixin, FormView):
    """Настройка роли и прав сотрудника без доступа к Django Admin."""

    form_class = TeamMemberAccessForm
    template_name = "core/team_access_form.html"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        user = self.get_target_user()
        kwargs.update(
            actor=self.request.user, target_user=user,
            instance=getattr(user, "crm_profile", None) or TeamMemberProfile(user=user),
        )
        return kwargs

    def form_valid(self, form):
        form.instance.user = self.get_target_user()
        form.save()
        messages.success(self.request, "Роль и права сотрудника сохранены.")
        return redirect(self.get_success_url())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(target_user=self.get_target_user(), cancel_url=self.get_success_url())
        context["view_fields"] = [context["form"][name] for name, _ in TEAM_PERMISSION_LABELS[:3]]
        context["manage_fields"] = [context["form"][name] for name, _ in TEAM_PERMISSION_LABELS[3:]]
        return context


class TeamMemberAccountUpdateView(TeamWriteMixin, FormView):
    form_class = TeamMemberAccountForm
    template_name = "core/team_account_form.html"

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "actor": self.request.user, "instance": self.get_target_user()}

    def form_valid(self, form):
        form.save()
        messages.success(self.request, "Данные сотрудника сохранены.")
        return redirect(self.get_success_url())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(target_user=self.get_target_user(), cancel_url=self.get_success_url(), creating=False)
        return context


class TeamMemberCreateView(TeamWriteMixin, FormView):
    form_class = TeamMemberCreateForm
    template_name = "core/team_account_form.html"

    def get_access_form(self):
        if not hasattr(self, "access_form"):
            self.access_form = TeamMemberAccessForm(
                self.request.POST if self.request.method == "POST" else None,
                prefix="access", actor=self.request.user,
            )
        return self.access_form

    def form_valid(self, form):
        access_form = self.get_access_form()
        if not access_form.is_valid():
            return self.form_invalid(form)
        user = form.save()
        access_form.instance.user = user
        access_form.save()
        messages.success(self.request, "Сотрудник добавлен. Роль и права сохранены.")
        return redirect(self.get_success_url())

    def form_invalid(self, form):
        self.get_access_form().is_valid()
        return super().form_invalid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        access_form = self.get_access_form()
        context.update(creating=True, cancel_url=self.get_success_url(), access_form=access_form)
        context["view_fields"] = [access_form[name] for name, _ in TEAM_PERMISSION_LABELS[:3]]
        context["manage_fields"] = [access_form[name] for name, _ in TEAM_PERMISSION_LABELS[3:]]
        return context


class CRUDContextMixin(CRMLoginRequiredMixin):
    """Добавляет общий контекст для универсального шаблона CRUD-форм."""

    page_title = ""
    submit_label = "Сохранить"
    cancel_url = reverse_lazy("core:dashboard")

    def get_cancel_url(self):
        """Возвращает URL для кнопок Назад/Отмена в форме."""

        return self.cancel_url

    def get_context_data(self, **kwargs):
        """Передает в шаблон заголовок, текст submit-кнопки и cancel URL."""

        context = super().get_context_data(**kwargs)
        context["page_title"] = self.page_title
        context["submit_label"] = self.submit_label
        context["cancel_url"] = self.get_cancel_url()
        return context


class SuccessMessageMixin:
    """Показывает flash-сообщение после успешного сохранения формы."""

    success_message = ""

    def form_valid(self, form):
        """Добавляет success message после штатного сохранения формы."""

        response = super().form_valid(form)
        if self.success_message:
            messages.success(self.request, self.success_message)
        return response


class ExpenseDuplicateWarningMixin:
    """Просит подтвердить сохранение расхода с уже использованным подрядчиком."""

    def form_valid(self, form):
        """Показывает предупреждение до сохранения возможного дубля."""

        if (
            form.show_duplicate_warning
            and self.request.POST.get("confirm_duplicate") != "1"
        ):
            form.show_duplicate_warning = True
            return self.render_to_response(self.get_context_data(form=form))
        return super().form_valid(form)


class EventScopedFormMixin(CRMLoginRequiredMixin):
    """Привязывает nested-формы к мероприятию и возвращает пользователя в нужную вкладку."""

    event_kwarg = "event_pk"
    return_tab = "tasks"

    def dispatch(self, request, *args, **kwargs):
        """Находит родительское мероприятие, если оно передано в URL."""

        self.parent_event = None
        event_pk = kwargs.get(self.event_kwarg)
        if event_pk:
            self.parent_event = get_object_or_404(Event, pk=event_pk)
        return super().dispatch(request, *args, **kwargs)

    def get_event_detail_url(self, event):
        """Строит URL карточки мероприятия с вкладкой по умолчанию для view."""

        return event_return_url(self.request, event.pk, self.return_tab)

    def get_return_tab(self):
        """Определяет вкладку возврата из запроса или настройки view."""

        return self.request.GET.get("return_tab") or self.request.POST.get("return_tab") or self.return_tab

    def get_initial(self):
        """Предзаполняет поле event для nested-форм."""

        initial = super().get_initial()
        if self.parent_event:
            initial["event"] = self.parent_event
        return initial

    def get_form(self, form_class=None):
        """Фиксирует поле event на родительском мероприятии при создании из карточки."""

        form = super().get_form(form_class)
        event = self.parent_event or getattr(form.instance, "event", None)
        if event and "vendor_assignment" in form.fields:
            form.fields["vendor_assignment"].queryset = EventVendor.objects.filter(event=event).select_related("vendor")
        if self.parent_event and "event" in form.fields:
            form.fields["event"].initial = self.parent_event
            form.fields["event"].queryset = Event.objects.filter(pk=self.parent_event.pk)
            form.fields["event"].disabled = True
        return form

    def get_context_data(self, **kwargs):
        """Передает return_tab в форму, чтобы сохранить направление возврата после POST."""

        context = super().get_context_data(**kwargs)
        context["return_tab"] = self.get_return_tab()
        context["event_filters"] = event_filter_context(self.request)
        return context

    def form_valid(self, form):
        """Гарантирует привязку сохраняемого объекта к родительскому мероприятию."""

        if self.parent_event and "event" in form.fields:
            form.instance.event = self.parent_event
        return super().form_valid(form)

    def get_cancel_url(self):
        """Возвращает пользователя в карточку мероприятия и нужную вкладку."""

        if self.parent_event:
            return event_return_url(self.request, self.parent_event.pk, self.get_return_tab())
        event = getattr(getattr(self, "object", None), "event", None)
        if event:
            return event_return_url(self.request, event.pk, self.get_return_tab())
        return super().get_cancel_url()

    def get_success_url(self):
        """После сохранения возвращает пользователя в рабочую вкладку карточки мероприятия."""

        event = self.parent_event or getattr(getattr(self, "object", None), "event", None)
        if event:
            return event_return_url(self.request, event.pk, self.get_return_tab())
        return super().get_success_url()


class LeadStageUpdateView(LeadManagementMixin, SuccessMessageMixin, UpdateView):
    """Быстрая смена этапа с серверной проверкой причины отказа."""

    model = Lead
    form_class = LeadStageForm
    template_name = "core/lead_stage_form.html"
    success_message = "Этап лида обновлён."

    def get_object(self, queryset=None):
        obj = super().get_object(queryset)
        self.current_stage = str(obj.stage) if obj.stage else "Без этапа"
        return obj

    def get_success_url(self):
        params = {key: self.request.GET[key] for key in ("q", "stage", "manager", "attention") if self.request.GET.get(key)}
        url = reverse("core:pipeline")
        return f"{url}?{urlencode(params)}" if params else url

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["cancel_url"] = self.get_success_url()
        context["current_stage"] = self.current_stage
        return context



class LeadCreateView(LeadManagementMixin, CRUDContextMixin, SuccessMessageMixin, CreateView):
    """Создает новый лид через основной CRM-интерфейс."""

    model = Lead
    form_class = LeadForm
    template_name = "core/lead_form.html"
    page_title = "Новый лид"
    success_message = "Лид создан."
    success_url = reverse_lazy("core:leads")
    cancel_url = reverse_lazy("core:leads")


class LeadUpdateView(LeadManagementMixin, CRUDContextMixin, SuccessMessageMixin, UpdateView):
    """Редактирует существующий лид."""

    model = Lead
    form_class = LeadForm
    template_name = "core/lead_form.html"
    page_title = "Редактирование лида"
    success_message = "Лид обновлён."
    def get_success_url(self):
        """После сохранения возвращает пользователя в карточку лида."""

        return reverse("core:lead_detail", kwargs={"pk": self.object.pk})

    def get_cancel_url(self):
        """Отмена редактирования возвращает пользователя в карточку лида."""

        return reverse("core:lead_detail", kwargs={"pk": self.object.pk})


class LeadDeleteView(SystemAccessMixin, DeleteView):
    """Удаляет лид после подтверждения."""

    model = Lead
    template_name = "core/object_confirm_delete.html"
    success_url = reverse_lazy("core:leads")


class PipelineStageCreateView(SystemAccessMixin, CRUDContextMixin, SuccessMessageMixin, CreateView):
    """Создает новый этап воронки продаж."""

    model = PipelineStage
    form_class = PipelineStageForm
    template_name = "core/pipeline_stage_form.html"
    page_title = "Новый этап воронки"
    submit_label = "Создать этап"
    success_message = "Этап воронки создан."
    success_url = reverse_lazy("core:pipeline")
    cancel_url = reverse_lazy("core:pipeline")


class PipelineStageUpdateView(SystemAccessMixin, CRUDContextMixin, SuccessMessageMixin, UpdateView):
    """Редактирует этап воронки продаж."""

    model = PipelineStage
    form_class = PipelineStageForm
    template_name = "core/pipeline_stage_form.html"
    page_title = "Редактирование этапа"
    submit_label = "Сохранить изменения"
    success_message = "Этап воронки обновлён."
    success_url = reverse_lazy("core:pipeline")
    cancel_url = reverse_lazy("core:pipeline")


class PipelineStageDeleteView(SystemAccessMixin, DeleteView):
    """Удаляет этап воронки после подтверждения."""

    model = PipelineStage
    template_name = "core/object_confirm_delete.html"
    success_url = reverse_lazy("core:pipeline")


class ClientFormContextMixin:
    """Подготавливает создание из лида и фактическую историю мероприятий клиента."""

    def get_initial(self):
        initial = super().get_initial()
        if not getattr(self, "object", None) and self.request.GET.get("lead", "").isdigit():
            initial["lead"] = self.request.GET["lead"]
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        obj = getattr(self, "object", None)
        context["client_events"] = obj.events.order_by("-date", "-pk") if obj else []
        return context


class ClientLeadDataView(ClientManagementMixin, View):
    """Ищет доступные лиды и отдаёт контакты выбранного лида для формы клиента."""

    def get(self, request):
        eligible = Q(client__isnull=True)
        client_id = request.GET.get("client_id", "")
        if client_id.isdigit():
            eligible |= Q(client__pk=client_id)
        leads = Lead.objects.filter(eligible).order_by("name", "pk")
        lead_id = request.GET.get("lead_id")
        if lead_id is not None:
            if not lead_id.isdigit():
                return JsonResponse({"error": "Некорректный лид"}, status=400)
            lead = get_object_or_404(leads, pk=lead_id)
            manager_id = lead.manager_id if User.objects.filter(
                pk=lead.manager_id, is_active=True, crm_profile__isnull=False,
            ).exists() else None
            response = JsonResponse({
                "fields": {field: getattr(lead, field) for field in ClientForm.lead_contact_fields},
                "manager_id": manager_id,
            })
        else:
            query = request.GET.get("q", "").strip()
            matches = (lead for lead in leads if lead_matches_search(lead, query))
            response = JsonResponse({"results": [
                {"id": lead.pk, "name": lead.name, "contact": lead.phone or lead.email}
                for lead in islice(matches, 8)
            ]})
        response["Cache-Control"] = "no-store"
        return response


class ClientCreateView(ClientManagementMixin, ClientFormContextMixin, CRUDContextMixin, SuccessMessageMixin, CreateView):
    """Создает нового клиента."""

    model = Client
    form_class = ClientForm
    template_name = "core/client_form.html"
    page_title = "Новый клиент"
    submit_label = "Создать клиента"
    success_message = "Клиент создан."
    success_url = reverse_lazy("core:clients")
    cancel_url = reverse_lazy("core:clients")

    def get_success_url(self):
        return reverse("core:client_detail", kwargs={"pk": self.object.pk})


class ClientUpdateView(ClientManagementMixin, ClientFormContextMixin, CRUDContextMixin, SuccessMessageMixin, UpdateView):
    """Редактирует карточку клиента."""

    model = Client
    form_class = ClientForm
    template_name = "core/client_form.html"
    page_title = "Редактирование клиента"
    success_message = "Клиент обновлён."
    success_url = reverse_lazy("core:clients")
    cancel_url = reverse_lazy("core:clients")

    def get_success_url(self):
        return reverse("core:client_detail", kwargs={"pk": self.object.pk})

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["cancel_url"] = self.get_success_url()
        return context


class ClientDeleteView(SystemAccessMixin, DeleteView):
    """Удаляет клиента после подтверждения."""

    model = Client
    template_name = "core/object_confirm_delete.html"
    success_url = reverse_lazy("core:clients")


class EventCreateView(EventManagementMixin, FinanceFormMixin, CRUDContextMixin, SuccessMessageMixin, CreateView):
    """Создает новое мероприятие."""

    model = Event
    form_class = EventForm
    template_name = "core/event_form.html"
    page_title = "Новое мероприятие"
    submit_label = "Создать мероприятие"
    success_message = "Мероприятие создано."
    success_url = reverse_lazy("core:events")
    cancel_url = reverse_lazy("core:events")

    def get_success_url(self):
        return reverse("core:event_detail", kwargs={"pk": self.object.pk})


class EventUpdateView(EventManagementMixin, FinanceFormMixin, CRUDContextMixin, SuccessMessageMixin, UpdateView):
    """Редактирует основные данные мероприятия."""

    model = Event
    form_class = EventForm
    template_name = "core/event_form.html"
    page_title = "Редактирование мероприятия"
    submit_label = "Сохранить изменения"
    success_message = "Мероприятие обновлено."
    success_url = reverse_lazy("core:events")
    cancel_url = reverse_lazy("core:events")

    def get_success_url(self):
        return reverse("core:event_detail", kwargs={"pk": self.object.pk})

    def get_cancel_url(self):
        return self.get_success_url()


class EventDeleteView(SystemAccessMixin, DeleteView):
    """Удаляет мероприятие после подтверждения."""

    model = Event
    template_name = "core/object_confirm_delete.html"
    success_url = reverse_lazy("core:events")


class TaskReturnMixin:
    """Сохраняет происхождение действия: общий список или вкладка мероприятия."""

    def get_task_list_url(self):
        if getattr(self, "parent_event", None):
            return None
        if (self.request.POST.get("return_tab") or self.request.GET.get("return_tab")) == "tasks":
            return None
        value = self.request.POST.get("return_to") or self.request.GET.get("return_to", "")
        return safe_task_return_url(value) or reverse("core:tasks")

    def get_success_url(self):
        return self.get_task_list_url() or super().get_success_url()

    def get_cancel_url(self):
        return self.get_task_list_url() or super().get_cancel_url()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        return_url = self.get_task_list_url()
        context["event_filters"] = event_filter_context(self.request)
        if return_url:
            context.update(return_to=return_url, cancel_url=return_url, return_tab="")
        elif not context.get("cancel_url") and getattr(self, "object", None):
            context["cancel_url"] = event_return_url(self.request, self.object.event_id, 'tasks')
        return context


class TaskFormReturnMixin(TaskReturnMixin):
    """Открывает сохранённую задачу, сохраняя контекст списка или мероприятия."""

    editing_task = False

    def get_task_detail_url(self):
        detail_url = reverse("core:task_detail", args=[self.object.pk])
        return_url = self.get_task_list_url()
        query = urlencode({"return_to": return_url}) if return_url else event_task_return_query(self.request)
        return f"{detail_url}?{query}"

    def get_success_url(self):
        if self.editing_task and not self.get_task_list_url():
            return super().get_success_url()
        return self.get_task_detail_url()

    def get_cancel_url(self):
        if self.editing_task and self.get_task_list_url():
            return self.get_task_detail_url()
        return super().get_cancel_url()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["cancel_url"] = self.get_cancel_url()
        context["cancel_label"] = (
            "← К задаче" if self.editing_task and self.get_task_list_url()
            else "← К списку задач" if self.get_task_list_url()
            else "← К мероприятию"
        )
        return context


class TaskCreateView(TaskFormReturnMixin, EventManagementMixin, EventScopedFormMixin, CRUDContextMixin, SuccessMessageMixin, CreateView):
    """Создает задачу, отдельно или из карточки мероприятия."""

    model = EventTask
    form_class = EventTaskForm
    template_name = "core/task_form.html"
    return_tab = "tasks"
    page_title = "Новая задача"
    submit_label = "Создать задачу"
    success_message = "Задача создана."
    success_url = reverse_lazy("core:tasks")
    cancel_url = reverse_lazy("core:tasks")


class TaskUpdateView(TaskFormReturnMixin, EventManagementMixin, EventScopedFormMixin, CRUDContextMixin, SuccessMessageMixin, UpdateView):
    """Редактирует задачу и возвращает пользователя в контекст мероприятия при необходимости."""

    model = EventTask
    form_class = EventTaskForm
    template_name = "core/task_form.html"
    return_tab = "tasks"
    page_title = "Редактирование задачи"
    submit_label = "Сохранить изменения"
    editing_task = True
    success_message = "Задача обновлена."
    success_url = reverse_lazy("core:tasks")
    cancel_url = reverse_lazy("core:tasks")


class EventTimelineDownloadView(CRMLoginRequiredMixin, View):
    """Скачивает PDF с согласованными данными тайминга без промежуточной страницы."""

    def get(self, request, pk):
        from .timeline_pdf import build_timeline_pdf

        event = get_object_or_404(Event.objects.select_related("client", "event_format"), pk=pk)
        items = event.timeline_items.order_by("time", "id").values(
            "time", "block", "description", "responsible", "responsible_phone"
        )
        response = FileResponse(
            build_timeline_pdf(event, items),
            as_attachment=True,
            filename=f"Dievent-timeline-{event.date:%Y-%m-%d}-{event.pk}.pdf",
            content_type="application/pdf",
        )
        response["Cache-Control"] = "private, no-store"
        return response


class EventTimelineItemCreateView(EventManagementMixin, EventScopedFormMixin, CRUDContextMixin, SuccessMessageMixin, CreateView):
    """Добавляет блок тайминга к мероприятию."""

    model = EventTimelineItem
    form_class = EventTimelineItemForm
    template_name = "core/timeline_form.html"
    return_tab = "timeline"
    page_title = "Новый блок тайминга"
    success_message = "Блок тайминга добавлен."
    success_url = reverse_lazy("core:events")
    cancel_url = reverse_lazy("core:events")


class EventTimelineItemUpdateView(EventManagementMixin, EventScopedFormMixin, CRUDContextMixin, SuccessMessageMixin, UpdateView):
    """Редактирует блок тайминга мероприятия."""

    model = EventTimelineItem
    form_class = EventTimelineItemForm
    template_name = "core/timeline_form.html"
    return_tab = "timeline"
    page_title = "Редактирование блока тайминга"
    success_message = "Блок тайминга обновлён."
    success_url = reverse_lazy("core:events")
    cancel_url = reverse_lazy("core:events")


class EventTimelineItemDeleteView(EventManagementMixin, DeleteView):
    """Удаляет блок тайминга после подтверждения."""

    model = EventTimelineItem
    template_name = "core/object_confirm_delete.html"

    def get_success_url(self):
        """Возвращает пользователя на вкладку тайминга после удаления блока."""

        return event_return_url(self.request, self.object.event.pk, 'timeline')


class EventRiskCreateView(EventManagementMixin, EventScopedFormMixin, CRUDContextMixin, SuccessMessageMixin, CreateView):
    """Добавляет риск к мероприятию."""

    model = EventRisk
    form_class = EventRiskForm
    template_name = "core/risk_form.html"
    return_tab = "risks"
    page_title = "Новый риск"
    success_message = "Риск добавлен."
    success_url = reverse_lazy("core:events")
    cancel_url = reverse_lazy("core:events")


class EventRiskUpdateView(EventManagementMixin, EventScopedFormMixin, CRUDContextMixin, SuccessMessageMixin, UpdateView):
    """Редактирует риск мероприятия."""

    model = EventRisk
    form_class = EventRiskForm
    template_name = "core/risk_form.html"
    return_tab = "risks"
    page_title = "Редактирование риска"
    success_message = "Риск обновлён."
    success_url = reverse_lazy("core:events")
    cancel_url = reverse_lazy("core:events")


class EventRiskDeleteView(SystemAccessMixin, SuccessMessageMixin, DeleteView):
    """Удаляет риск после подтверждения и возвращает пользователя к рискам мероприятия."""

    model = EventRisk
    template_name = "core/risk_confirm_delete.html"
    http_method_names = ["get", "post", "head", "options"]
    success_message = "Риск удалён."

    def get_queryset(self):
        return super().get_queryset().select_related("event")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            cancel_url=self.get_success_url(),
            event_filters=event_filter_context(self.request),
            parent_event=self.object.event,
        )
        return context

    def get_success_url(self):
        """Возвращает пользователя на вкладку рисков после удаления."""

        return event_return_url(self.request, self.object.event.pk, 'risks')


class EventOutcomeFormView(EventManagementMixin, FinanceFormMixin, EventScopedFormMixin, CRUDContextMixin, SuccessMessageMixin):
    model = EventOutcome
    form_class = EventOutcomeForm
    template_name = "core/outcome_form.html"
    return_tab = "outcome"
    success_url = reverse_lazy("core:events")
    cancel_url = reverse_lazy("core:events")

    def get_return_tab(self):
        return self.return_tab


class EventOutcomeCreateView(EventOutcomeFormView, CreateView):
    page_title = "Добавить итоги мероприятия"
    success_message = "Итоги мероприятия сохранены."


class EventOutcomeUpdateView(EventOutcomeFormView, UpdateView):
    page_title = "Редактирование итогов"
    success_message = "Итоги мероприятия обновлены."


class EventOutcomeDeleteView(SystemAccessMixin, SuccessMessageMixin, DeleteView):
    """Удаляет итоги мероприятия после подтверждения."""

    model = EventOutcome
    template_name = "core/object_confirm_delete.html"
    http_method_names = ["get", "post", "head", "options"]
    success_message = "Итоги мероприятия удалены."

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            page_title="Удаление итогов мероприятия",
            parent_event=self.object.event,
            cancel_url=self.get_success_url(),
            event_filters=event_filter_context(self.request),
        )
        return context

    def get_success_url(self):
        """Возвращает пользователя на вкладку итогов после удаления."""

        return event_return_url(self.request, self.object.event.pk, 'outcome')


class TaskDeleteView(TaskReturnMixin, SystemAccessMixin, DeleteView):
    """Удаляет задачу и возвращает пользователя в список задач или вкладку мероприятия."""

    model = EventTask
    template_name = "core/object_confirm_delete.html"

    def get_success_url(self):
        """Выбирает URL возврата по месту, откуда пользователь пришел удалять задачу."""

        return self.get_task_list_url() or (
            event_return_url(self.request, self.object.event.pk, 'tasks')
        )


class TaskStatusUpdateView(EventManagementMixin, View):
    """Быстро меняет статус задачи из карточки мероприятия."""

    allowed_statuses = {choice[0] for choice in EventTask.Status.choices}

    def post(self, request, pk):
        """Обновляет статус задачи, если POST содержит допустимое значение."""

        task = get_object_or_404(EventTask, pk=pk)
        status = request.POST.get("status")
        if status in self.allowed_statuses:
            task.status = status
            task.save(update_fields=["status"])
            messages.success(request, "Статус задачи обновлён.")
        return_url = safe_task_return_url(request.POST.get("return_to", ""))
        if request.POST.get("return_task") == "1":
            detail_url = reverse("core:task_detail", args=[task.pk])
            if request.POST.get("return_tab") == "tasks":
                detail_url += "?" + event_task_return_query(request)
            elif return_url:
                detail_url += "?" + urlencode({"return_to": return_url})
            return redirect(detail_url)
        return redirect(return_url or event_return_url(self.request, task.event.pk, 'tasks'))


class EventExpenseCreateView(
    ExpenseDuplicateWarningMixin,
    FinanceAccessMixin,
    EventScopedFormMixin,
    CRUDContextMixin,
    SuccessMessageMixin,
    CreateView,
):
    """Добавляет расход к мероприятию."""

    model = EventExpense
    form_class = EventExpenseForm
    template_name = "core/expense_form.html"
    return_tab = "expenses"
    page_title = "Новый расход"
    success_message = "Расход добавлен."
    success_url = reverse_lazy("core:events")
    cancel_url = reverse_lazy("core:events")


class EventExpenseUpdateView(
    ExpenseDuplicateWarningMixin,
    FinanceAccessMixin,
    EventScopedFormMixin,
    CRUDContextMixin,
    SuccessMessageMixin,
    UpdateView,
):
    """Редактирует расход мероприятия."""

    model = EventExpense
    form_class = EventExpenseForm
    template_name = "core/expense_form.html"
    return_tab = "expenses"
    page_title = "Редактирование расхода"
    success_message = "Расход обновлён."
    success_url = reverse_lazy("core:events")
    cancel_url = reverse_lazy("core:events")


class EventExpenseDeleteView(SystemAccessMixin, DeleteView):
    """Удаляет расход после подтверждения и возвращает пользователя к расходам мероприятия."""

    model = EventExpense
    template_name = "core/object_confirm_delete.html"

    def get_success_url(self):
        """Возвращает пользователя на вкладку расходов после удаления."""

        return event_return_url(self.request, self.object.event.pk, 'expenses')


class EventVendorCreateView(EventManagementMixin, FinanceFormMixin, EventScopedFormMixin, CRUDContextMixin, SuccessMessageMixin, CreateView):
    """Добавляет подрядчика в конкретное мероприятие."""

    model = EventVendor
    form_class = EventVendorForm
    template_name = "core/event_vendor_form.html"
    return_tab = "vendors"
    page_title = "Назначение подрядчика"
    success_message = "Подрядчик добавлен в мероприятие."
    success_url = reverse_lazy("core:events")
    cancel_url = reverse_lazy("core:events")


class EventVendorUpdateView(EventManagementMixin, FinanceFormMixin, EventScopedFormMixin, CRUDContextMixin, SuccessMessageMixin, UpdateView):
    """Редактирует назначение подрядчика на мероприятие."""

    model = EventVendor
    form_class = EventVendorForm
    template_name = "core/event_vendor_form.html"
    return_tab = "vendors"
    page_title = "Изменение назначения подрядчика"
    success_message = "Подрядчик мероприятия обновлён."
    success_url = reverse_lazy("core:events")
    cancel_url = reverse_lazy("core:events")


class EventVendorDeleteView(EventManagementMixin, DeleteView):
    """Удаляет назначение подрядчика только из конкретного мероприятия."""

    model = EventVendor
    template_name = "core/object_confirm_delete.html"

    def get_success_url(self):
        """Возвращает пользователя на вкладку подрядчиков после удаления назначения."""

        return event_return_url(self.request, self.object.event.pk, 'vendors')


class EventVendorStatusUpdateView(EventManagementMixin, View):
    """Быстро меняет статус подрядчика внутри карточки мероприятия."""

    allowed_statuses = {choice[0] for choice in EventVendor.Status.choices}

    def post(self, request, pk):
        """Обновляет статус назначения подрядчика, если значение допустимо."""

        assignment = get_object_or_404(EventVendor, pk=pk)
        status = request.POST.get("status")
        if status in self.allowed_statuses:
            assignment.status = status
            assignment.save(update_fields=["status"])
            messages.success(request, "Статус подрядчика обновлён.")
        return redirect(event_return_url(self.request, assignment.event.pk, 'vendors'))


class EventRecordDeleteView(EventManagementMixin, DeleteView):
    """Удаляет запись мероприятия и возвращает в её фиксированную вкладку."""

    template_name = "core/object_confirm_delete.html"
    http_method_names = ["get", "post", "head", "options"]

    def get_queryset(self):
        return super().get_queryset().select_related("event")

    def get_success_url(self):
        return event_return_url(self.request, self.object.event_id, self.return_tab)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            event_filters=event_filter_context(self.request),
            page_title=self.page_title,
            parent_event=self.object.event,
            cancel_url=self.get_success_url(),
            return_tab=self.return_tab,
        )
        return context

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, self.success_message)
        return response


class EventCommunicationDeleteView(EventRecordDeleteView):
    """Удаляет коммуникацию после подтверждения."""

    model = EventCommunication
    page_title = "Удаление коммуникации"
    return_tab = "communications"
    success_message = "Коммуникация удалена."

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["communication_date"] = self.object.date
        context["communication_comment"] = self.object.comment
        return context


def remove_unused_document_file(attachment):
    if not attachment:
        return
    filename, storage = attachment.name, attachment.storage

    def delete_attachment():
        if not EventDocument.objects.filter(file=filename).exists():
            storage.delete(filename)

    transaction.on_commit(delete_attachment, robust=True)


class EventDocumentDownloadView(CRMLoginRequiredMixin, View):
    """Скачивание вложения с тем же доступом, что и к карточке мероприятия."""

    def get(self, request, pk):
        document = get_object_or_404(EventDocument, pk=pk)
        if not document.file:
            raise Http404("К документу не приложен файл.")
        try:
            attachment = document.file.open("rb")
        except FileNotFoundError as exc:
            raise Http404("Файл документа не найден.") from exc
        response = FileResponse(attachment, as_attachment=True, filename=document.attachment_name)
        response["Cache-Control"] = "private, no-store"
        return response


class EventDocumentDeleteView(EventRecordDeleteView):
    """Удаляет документ и освобождает его файл после фиксации изменения в БД."""

    model = EventDocument
    page_title = "Удаление документа"
    return_tab = "documents"
    success_message = "Документ удалён."

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["document_status"] = self.object.get_status_display()
        context["attachment_name"] = self.object.attachment_name
        return context

    def form_valid(self, form):
        with transaction.atomic():
            self.object = get_object_or_404(EventDocument.objects.select_for_update(), pk=self.object.pk)
            attachment = self.object.file
            response = super().form_valid(form)
            remove_unused_document_file(attachment)
        return response


class EventCommunicationCreateView(EventManagementMixin, EventScopedFormMixin, CRUDContextMixin, SuccessMessageMixin, CreateView):
    """Добавляет коммуникацию к мероприятию."""

    model = EventCommunication
    form_class = EventCommunicationForm
    template_name = "core/communication_form.html"
    return_tab = "communications"
    page_title = "Новая коммуникация"
    success_message = "Коммуникация добавлена."
    success_url = reverse_lazy("core:events")
    cancel_url = reverse_lazy("core:events")

    def get_initial(self):
        initial = super().get_initial()
        initial["date"] = timezone.localtime().replace(second=0, microsecond=0)
        filters = parse_qs(event_filter_context(self.request))
        if "communication_filter" in filters:
            initial["communication_type"] = filters["communication_filter"][0]
        return initial


class EventCommunicationUpdateView(EventManagementMixin, EventScopedFormMixin, CRUDContextMixin, SuccessMessageMixin, UpdateView):
    """Редактирует коммуникацию мероприятия."""

    model = EventCommunication
    form_class = EventCommunicationForm
    template_name = "core/communication_form.html"
    return_tab = "communications"
    page_title = "Редактирование коммуникации"
    success_message = "Коммуникация обновлена."
    success_url = reverse_lazy("core:events")
    cancel_url = reverse_lazy("core:events")


class EventDocumentFormView(EventManagementMixin, EventScopedFormMixin, CRUDContextMixin, SuccessMessageMixin):
    model = EventDocument
    form_class = EventDocumentForm
    template_name = "core/document_form.html"
    return_tab = "documents"
    success_url = reverse_lazy("core:events")
    cancel_url = reverse_lazy("core:events")

    def get_return_tab(self):
        return self.return_tab


class EventDocumentCreateView(EventDocumentFormView, CreateView):
    page_title = "Новый документ"
    success_message = "Документ добавлен."


class EventDocumentUpdateView(EventDocumentFormView, UpdateView):
    page_title = "Редактирование документа"
    success_message = "Документ обновлён."

    def get_queryset(self):
        queryset = super().get_queryset()
        return queryset.select_for_update() if self.request.method == "POST" else queryset

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        previous_file = form.initial["file"]
        response = super().form_valid(form)
        if previous_file and previous_file.name != self.object.file.name:
            remove_unused_document_file(previous_file)
        return response


class EventFormatCreateView(SystemAccessMixin, CRUDContextMixin, SuccessMessageMixin, CreateView):
    """Создает формат мероприятия."""

    model = EventFormat
    form_class = EventFormatForm
    template_name = "core/format_form.html"
    page_title = "Новый формат"
    submit_label = "Создать формат"
    success_message = "Формат мероприятия создан."
    success_url = reverse_lazy("core:formats")
    cancel_url = reverse_lazy("core:formats")


class EventFormatUpdateView(SystemAccessMixin, CRUDContextMixin, SuccessMessageMixin, UpdateView):
    """Редактирует формат мероприятия."""

    model = EventFormat
    form_class = EventFormatForm
    template_name = "core/format_form.html"
    page_title = "Редактирование формата"
    submit_label = "Сохранить изменения"
    success_message = "Формат мероприятия обновлён."
    success_url = reverse_lazy("core:formats")
    cancel_url = reverse_lazy("core:formats")


class EventFormatDeleteView(SystemAccessMixin, DeleteView):
    """Удаляет формат мероприятия после подтверждения."""

    model = EventFormat
    template_name = "core/format_confirm_delete.html"
    success_url = reverse_lazy("core:formats")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["linked_packages"] = self.object.packages.order_by("name")
        return context

    def form_valid(self, form):
        try:
            return super().form_valid(form)
        except ProtectedError:
            return self.render_to_response(self.get_context_data(delete_blocked=True))


class VendorReturnMixin:
    """Сохраняет фильтры каталога и возвращает из формы в профиль."""

    return_to_profile = True

    def get_vendor_list_url(self):
        value = self.request.POST.get("return_to") or self.request.GET.get("return_to", "")
        return safe_vendor_return_url(value) or reverse("core:vendors")

    def get_success_url(self):
        if self.return_to_profile:
            return vendor_profile_url(self.object.pk, self.get_vendor_list_url())
        return self.get_vendor_list_url()

    def get_cancel_url(self):
        if getattr(self, "object", None):
            return vendor_profile_url(self.object.pk, self.get_vendor_list_url())
        return self.get_vendor_list_url()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(return_to=self.get_vendor_list_url(), cancel_url=self.get_cancel_url())
        return context


class VendorCreateView(VendorReturnMixin, SystemAccessMixin, CRUDContextMixin, SuccessMessageMixin, CreateView):
    """Создает подрядчика в справочнике."""

    model = Vendor
    form_class = VendorForm
    template_name = "core/vendor_form.html"
    page_title = "Новый подрядчик"
    submit_label = "Создать подрядчика"
    success_message = "Подрядчик создан."
    success_url = reverse_lazy("core:vendors")
    cancel_url = reverse_lazy("core:vendors")


class VendorUpdateView(VendorReturnMixin, SystemAccessMixin, CRUDContextMixin, SuccessMessageMixin, UpdateView):
    """Редактирует подрядчика в справочнике."""

    model = Vendor
    form_class = VendorForm
    template_name = "core/vendor_form.html"
    page_title = "Редактирование подрядчика"
    submit_label = "Сохранить изменения"
    success_message = "Подрядчик обновлён."
    success_url = reverse_lazy("core:vendors")
    cancel_url = reverse_lazy("core:vendors")


class VendorDeleteView(VendorReturnMixin, SystemAccessMixin, DeleteView):
    """Удаляет подрядчика после подтверждения."""

    model = Vendor
    template_name = "core/object_confirm_delete.html"
    success_url = reverse_lazy("core:vendors")
    return_to_profile = False


class ServicePackageCreateView(SystemAccessMixin, CRUDContextMixin, SuccessMessageMixin, CreateView):
    """Создает пакет услуг."""

    model = ServicePackage
    form_class = ServicePackageForm
    template_name = "core/package_form.html"
    page_title = "Новый пакет"
    submit_label = "Создать пакет"
    success_message = "Пакет услуг создан."
    success_url = reverse_lazy("core:packages")
    cancel_url = reverse_lazy("core:packages")


class ServicePackageUpdateView(SystemAccessMixin, CRUDContextMixin, SuccessMessageMixin, UpdateView):
    """Редактирует пакет услуг."""

    model = ServicePackage
    form_class = ServicePackageForm
    template_name = "core/package_form.html"
    page_title = "Редактирование пакета"
    submit_label = "Сохранить изменения"
    success_message = "Пакет услуг обновлён."
    success_url = reverse_lazy("core:packages")
    cancel_url = reverse_lazy("core:packages")


class ServicePackageDeleteView(SystemAccessMixin, DeleteView):
    """Удаляет пакет услуг после подтверждения."""

    model = ServicePackage
    template_name = "core/object_confirm_delete.html"
    success_url = reverse_lazy("core:packages")
