import calendar
import json
import re
from datetime import date
from uuid import uuid4

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm
from django.core.validators import MinValueValidator
from django.db.models import Max, Q

from .models import (
    Client,
    Event,
    EventCommunication,
    EventDocument,
    EventExpense,
    ExpenseCategory,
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
    normalize_website_url,
)

User = get_user_model()


class BootstrapModelForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            widget = field.widget
            if isinstance(widget, forms.CheckboxInput):
                widget.attrs["class"] = "form-check-input"
                continue
            css_class = "form-select" if isinstance(widget, (forms.Select, forms.SelectMultiple)) else "form-control"
            if isinstance(widget, forms.DateTimeInput):
                widget.input_type = "datetime-local"
                widget.format = "%Y-%m-%dT%H:%M"
            elif isinstance(widget, forms.DateInput):
                widget.input_type = "date"
                widget.format = "%Y-%m-%d"
            widget.attrs["class"] = css_class
            if field.required:
                widget.attrs["required"] = "required"


TEAM_ROLE_LABELS = {
    "sales_manager": "Менеджер по продажам", "project_manager": "Менеджер проектов",
    "admin": "Администратор", "finance": "Финансист",
}
TEAM_PERMISSION_LABELS = (
    ("can_view_finance", "Просмотр финансов"), ("can_view_clients", "Просмотр клиентов"),
    ("can_view_analytics", "Просмотр аналитики"), ("can_manage_leads", "Управление лидами"),
    ("can_manage_clients", "Управление клиентами"), ("can_manage_events", "Управление мероприятиями"),
    ("can_manage_system", "Управление системой"),
)


class TeamMemberAccessForm(BootstrapModelForm):
    """Меняет только роль и явные CRM-права закреплённого сервером сотрудника."""

    class Meta:
        model = TeamMemberProfile
        fields = ["role", *(name for name, _ in TEAM_PERMISSION_LABELS)]
        labels = dict(TEAM_PERMISSION_LABELS)
        help_texts = {
            "role": "Роль описывает обязанности. Выбор роли не меняет отмеченные ниже права.",
            "can_manage_system": "Разрешает настраивать роли и права сотрудников, справочники и удалять основные записи CRM.",
        }

    def __init__(self, *args, actor=None, target_user=None, **kwargs):
        self.actor = actor
        self.target_user = target_user
        super().__init__(*args, **kwargs)
        self.fields["role"].choices = [("", "Выберите роль"), *TEAM_ROLE_LABELS.items()]
        if not self.instance.pk:
            for name, _ in TEAM_PERMISSION_LABELS:
                self.initial[name] = False
        for field in self:
            if isinstance(field.field.widget, forms.CheckboxInput):
                field.field.widget.attrs["aria-labelledby"] = f"{field.auto_id}_label"
            described_by = [f"{field.auto_id}_helptext"] if field.help_text else []
            if field.errors:
                described_by.append(f"{field.auto_id}_error")
                field.field.widget.attrs["aria-invalid"] = "true"
            if described_by:
                field.field.widget.attrs["aria-describedby"] = " ".join(described_by)

    def clean_can_manage_system(self):
        allowed = self.cleaned_data["can_manage_system"]
        if not allowed:
            if self.actor and self.target_user and self.actor.pk == self.target_user.pk:
                raise forms.ValidationError("Нельзя снять у себя право управления системой. Попросите другого администратора изменить ваш доступ.")
            if (self.instance.pk and TeamMemberProfile.objects.filter(
                pk=self.instance.pk, can_manage_system=True, user__is_active=True,
            ).exists() and not TeamMemberProfile.objects.filter(
                can_manage_system=True, user__is_active=True,
            ).exclude(pk=self.instance.pk).exists()):
                raise forms.ValidationError("В CRM должен оставаться хотя бы один активный сотрудник с правом управления системой.")
        return allowed


class TeamMemberAccountForm(BootstrapModelForm):
    """Основные данные учётной записи без технических Django-разрешений."""

    class Meta:
        model = User
        fields = ["first_name", "last_name", "username", "email", "is_active"]
        labels = {"username": "Логин", "email": "Email", "is_active": "Доступ включён"}
        help_texts = {
            "is_active": "Отключённый сотрудник не сможет войти в CRM и получать новые лиды. Прежние назначения сохранятся.",
        }

    def __init__(self, *args, actor=None, **kwargs):
        self.actor = actor
        super().__init__(*args, **kwargs)
        for field in self:
            if isinstance(field.field.widget, forms.CheckboxInput):
                field.field.widget.attrs["aria-labelledby"] = f"{field.auto_id}_label"
            described_by = [f"{field.auto_id}_helptext"] if field.help_text else []
            if field.errors:
                described_by.append(f"{field.auto_id}_error")
                field.field.widget.attrs["aria-invalid"] = "true"
            if described_by:
                field.field.widget.attrs["aria-describedby"] = " ".join(described_by)

    def clean_is_active(self):
        active = self.cleaned_data["is_active"]
        if not active and self.instance.pk:
            if self.actor and self.actor.pk == self.instance.pk:
                raise forms.ValidationError("Нельзя отключить свою учётную запись. Попросите другого администратора.")
            if (TeamMemberProfile.objects.filter(user_id=self.instance.pk, user__is_active=True, can_manage_system=True).exists()
                    and not TeamMemberProfile.objects.filter(user__is_active=True, can_manage_system=True)
                    .exclude(user_id=self.instance.pk).exists()):
                raise forms.ValidationError("В CRM должен оставаться хотя бы один активный сотрудник с правом управления системой.")
        return active

    def save(self, commit=True):
        # При редактировании не перезаписываем пароль и технические права даже
        # при одновременном изменении этой учётной записи через Django Admin.
        user = super().save(commit=False)
        if commit:
            user.save(update_fields=self.Meta.fields if user.pk else None)
        return user


class TeamMemberCreateForm(TeamMemberAccountForm, UserCreationForm):
    """Создаёт пользователя со стандартной проверкой и хешированием пароля Django."""

    class Meta(TeamMemberAccountForm.Meta):
        fields = [*TeamMemberAccountForm.Meta.fields, "password1", "password2"]


class LeadForm(BootstrapModelForm):
    class Meta:
        model = Lead
        fields = [
            "name",
            "phone",
            "email",
            "telegram",
            "whatsapp",
            "max_messenger",
            "instagram",
            "facebook",
            "vk",
            "source",
            "preliminary_event_format",
            "comment",
            "stage",
            "probability",
            "loss_reason",
            "manager",
            "last_contact_at",
        ]
        widgets = {
            "comment": forms.Textarea(attrs={"rows": 4}),
            "loss_reason": forms.Textarea(attrs={"rows": 3}),
            "last_contact_at": forms.DateTimeInput(),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["manager"].queryset = User.objects.order_by("username")
        stages = list(PipelineStage.objects.order_by("order", "name"))
        self.fields["stage"].queryset = PipelineStage.objects.filter(pk__in=[stage.pk for stage in stages]).order_by(
            "order", "name"
        )
        self.fields["stage"].widget.attrs.update(
            {
                "data-lost-stage-ids": json.dumps([str(stage.pk) for stage in stages if stage.is_lost]),
                "data-stage-probabilities": json.dumps(
                    {str(stage.pk): stage.probability for stage in stages}
                ),
            }
        )
        self.fields["phone"].widget.attrs.update(
            {
                "autocomplete": "tel",
                "data-russian-phone": "true",
                "inputmode": "tel",
                "placeholder": "+7 999 000-00-00",
            }
        )
        self.fields["email"].widget.attrs.update(
            {"autocomplete": "email", "placeholder": "name@example.com"}
        )
        self.fields["whatsapp"].widget.attrs.update(
            {
                "autocomplete": "tel",
                "data-russian-phone": "true",
                "inputmode": "tel",
                "placeholder": "+7 999 000-00-00",
            }
        )
        self.fields["name"].widget.attrs.update(
            {"autocomplete": "name", "placeholder": "Имя или название компании"}
        )
        self.fields["source"].widget.attrs.update(
            {"list": "lead-source-suggestions", "placeholder": "Например, рекомендация или сайт"}
        )
        self.fields["probability"].widget.attrs.update(
            {"min": 0, "max": 100, "step": 1, "inputmode": "numeric"}
        )

    def clean_phone(self):
        """Нормализует основной российский номер лида."""

        return normalize_russian_phone(self.cleaned_data.get("phone", ""))

    def clean_whatsapp(self):
        """Нормализует номер WhatsApp, не изменяя готовую ссылку."""

        value = self.cleaned_data.get("whatsapp", "")
        if value.startswith(("http://", "https://")):
            return value
        return normalize_russian_phone(value)


class LeadStageForm(BootstrapModelForm):
    """Меняет только этап и причину отказа, не затрагивая остальные данные лида."""

    class Meta:
        model = Lead
        fields = ["stage", "loss_reason"]
        labels = {"stage": "Новый этап"}
        widgets = {"loss_reason": forms.Textarea(attrs={"rows": 3})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.original_stage_id = self.instance.stage_id
        self.fields["stage"].empty_label = "Без этапа"
        stages = list(PipelineStage.objects.order_by("order", "pk"))
        self.fields["stage"].widget.attrs["data-lost-stage-ids"] = json.dumps(
            [str(stage.pk) for stage in stages if stage.is_lost]
        )
        self.fields["stage"].help_text = "При смене этапа вероятность сделки берётся из его настроек. Без этапа — 0%."
        self.fields["loss_reason"].help_text = "Обязательно при переводе в потерянный этап."

    def save(self, commit=True):
        instance = super().save(commit=False)
        if instance.stage_id != self.original_stage_id:
            instance.probability = instance.stage.probability if instance.stage else 0
        if commit:
            instance.save(update_fields=["stage", "probability", "loss_reason"])
        return instance


class PipelineStageForm(BootstrapModelForm):
    """Настройки этапа с автоматическим кодом и позицией в конце воронки."""

    class Meta:
        model = PipelineStage
        fields = ["name", "code", "order", "probability", "is_lost"]
        labels = {
            "name": "Название этапа",
            "code": "Технический код",
            "order": "Позиция в воронке",
            "probability": "Вероятность сделки (%)",
            "is_lost": "Этап отказа",
        }
        help_texts = {
            "code": "Латинские буквы, цифры, дефис или подчёркивание. Если оставить поле пустым, CRM создаст код автоматически; при редактировании сохранит текущий.",
            "order": "Меньший номер располагается раньше. При создании предложена позиция в конце воронки.",
            "probability": "От 0 до 100%. Подставляется лиду при переходе на этот этап.",
            "is_lost": "При переводе лида потребуется причина отказа.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.original_code = self.instance.code
        self.fields["code"].required = False
        self.fields["code"].widget.attrs.pop("required", None)
        self.fields["code"].widget.attrs.update({"placeholder": "Заполнится автоматически", "autocomplete": "off", "spellcheck": "false"})
        self.fields["name"].widget.attrs.update({"placeholder": "Например, КП отправлено", "autocomplete": "off"})
        self.fields["order"].widget.attrs.update({"min": 0, "step": 1, "inputmode": "numeric"})
        self.fields["probability"].widget.attrs.update({"min": 0, "max": 100, "step": 1, "inputmode": "numeric"})
        if not self.instance.pk and "order" not in (kwargs.get("initial") or {}):
            last_order = PipelineStage.objects.aggregate(last_order=Max("order"))["last_order"]
            self.initial["order"] = (last_order if last_order is not None else 0) + 1

    def clean_code(self):
        # Код не зависит от переименования этапа; уникальность проверяет ModelForm.
        return self.cleaned_data.get("code") or self.original_code or f"stage-{uuid4().hex}"


class ClientForm(BootstrapModelForm):
    creation_mode = forms.ChoiceField(
        label="Как создать клиента", choices=[("manual", "С нуля"), ("lead", "Из лида")],
        widget=forms.RadioSelect, initial="manual", required=False,
    )
    manager_selection_changed = forms.BooleanField(required=False, widget=forms.HiddenInput)
    lead_contact_fields = ("name", "phone", "email", "telegram", "whatsapp", "max_messenger", "instagram", "facebook", "vk")

    class Meta:
        model = Client
        fields = [
            "lead",
            "client_type",
            "name",
            "manager",
            "phone",
            "email",
            "telegram",
            "whatsapp",
            "max_messenger",
            "instagram",
            "facebook",
            "vk",
            "contacts",
            "segment",
            "preferences",
        ]
        widgets = {
            "contacts": forms.Textarea(attrs={"rows": 3}),
            "preferences": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        eligible = Q(client__isnull=True)
        self.imported_lead_id = self.data.get("lead_contacts_loaded", "") if self.is_bound else ""
        if self.instance.pk:
            eligible |= Q(client__pk=self.instance.pk)
            self.fields.pop("creation_mode")
        self.fields["lead"].queryset = Lead.objects.filter(eligible).order_by("name", "pk")
        self.fields["lead"].empty_label = "Выберите исходный лид"
        manager_choices = Q(is_active=True, crm_profile__isnull=False)
        if self.instance.pk and self.instance.manager_id:
            manager_choices |= Q(pk=self.instance.manager_id)
        self.fields["manager"].queryset = User.objects.filter(manager_choices).order_by("username")
        self.fields["manager"].empty_label = "Без ответственного"
        self.fields["manager"].label_from_instance = lambda user: user.get_full_name() or user.get_username()
        self.fields["manager"].help_text = "Ответственный за работу с клиентом. Назначение не зависит от менеджера лида."
        if "creation_mode" in self.fields:
            self.fields["creation_mode"].widget.attrs.pop("class", None)
        self.fields["client_type"].label = "Тип клиента"
        self.fields["client_type"].choices = [("b2c", "Частное лицо"), ("b2b", "Компания")]
        self.fields["contacts"].label = "Дополнительные сведения о контактах"
        self.fields["contacts"].help_text = "Например, контактное лицо компании и удобное время для связи."
        self.fields["name"].label = "Имя клиента"
        self.fields["name"].widget.attrs["autocomplete"] = "name"
        self.fields["email"].widget.attrs.update(autocomplete="email", placeholder="name@example.com")
        for field in ("phone", "whatsapp"):
            self.fields[field].widget.attrs.update({"data-russian-phone": "true", "placeholder": "+7 999 000-00-00"})
        self.fields["phone"].widget.attrs.update(autocomplete="tel", inputmode="tel")
        self.fields["telegram"].widget.attrs["placeholder"] = "@username или ссылка"
        self.fields["max_messenger"].help_text = "Контакт или полная ссылка"
        # Копируем только пустые значения при создании. Введённые пользователем данные имеют приоритет.
        if not self.instance.pk:
            source = self.data if self.is_bound else self.initial
            lead_id = source.get("lead", "")
            mode = source.get("creation_mode") or ("lead" if lead_id else "manual")
            self.initial["creation_mode"] = mode
            if self.is_bound:
                self.data = self.data.copy()
                if mode == "manual":
                    self.data["lead"] = ""
            if mode == "lead" and str(lead_id).isdigit():
                lead = self.fields["lead"].queryset.filter(pk=lead_id).first()
                if lead:
                    target = self.data if self.is_bound else self.initial
                    manager_changed = self.fields["manager_selection_changed"].to_python(
                        self.data.get("manager_selection_changed", False)
                    ) if self.is_bound else False
                    if not manager_changed and not target.get("manager") and lead.manager_id:
                        if self.fields["manager"].queryset.filter(pk=lead.manager_id).exists():
                            target["manager"] = lead.manager_id
                    if not self.is_bound or str(self.imported_lead_id) != str(lead_id):
                        for field in self.lead_contact_fields:
                            if not str(target.get(field, "")).strip():
                                target[field] = getattr(lead, field)
                    self.imported_lead_id = str(lead_id)
        client_type = self.data.get("client_type") if self.is_bound else self.initial.get("client_type", self.instance.client_type)
        if client_type == Client.ClientType.B2B:
            self.fields["name"].label = "Название компании"
            self.fields["name"].widget.attrs["autocomplete"] = "organization"

    def clean(self):
        data = super().clean()
        if not self.instance.pk and data.get("creation_mode") == "lead" and not data.get("lead"):
            self.add_error("lead", "Выберите доступный лид для создания клиента.")
        return data

    def clean_phone(self):
        return normalize_russian_phone(self.cleaned_data.get("phone", ""))

    def clean_whatsapp(self):
        return normalize_russian_phone(self.cleaned_data.get("whatsapp", ""))


class EventFormatForm(BootstrapModelForm):
    class Meta:
        model = EventFormat
        fields = ["name", "description"]
        labels = {"name": "Название формата"}
        widgets = {
            "name": forms.TextInput(attrs={"placeholder": "Например, корпоратив"}),
            "description": forms.Textarea(attrs={"rows": 4, "placeholder": "Для каких мероприятий используется этот формат"}),
        }


class VendorForm(BootstrapModelForm):
    class Meta:
        model = Vendor
        fields = [
            "name",
            "role_categories",
            "event_formats",
            "contact_person",
            "contact_position",
            "phone",
            "email",
            "website",
            "telegram",
            "whatsapp",
            "max_messenger",
            "instagram",
            "facebook",
            "vk",
            "social_links",
            "service_area",
            "preferred_contact_method",
            "availability_notes",
            "min_cost",
            "avg_cost",
            "rating",
            "reliability",
            "blacklisted",
        ]
        widgets = {
            "role_categories": forms.CheckboxSelectMultiple(),
            "event_formats": forms.CheckboxSelectMultiple(),
            "social_links": forms.Textarea(attrs={"rows": 3}),
            "availability_notes": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["role_categories"].queryset = VendorRole.objects.filter(is_active=True).order_by("order", "name")
        self.fields["role_categories"].widget.attrs["class"] = "vendor-choice-grid"
        self.fields["event_formats"].widget.attrs["class"] = "vendor-choice-grid"
        self.fields["telegram"].help_text = "Имя пользователя или полная ссылка"
        self.fields["whatsapp"].help_text = "Номер телефона или полная ссылка"
        self.fields["max_messenger"].help_text = "Контакт или полная ссылка"
        self.fields["instagram"].help_text = "Имя пользователя или полная ссылка"
        self.fields["facebook"].help_text = "Имя пользователя или полная ссылка"
        self.fields["vk"].help_text = "Имя пользователя или полная ссылка"
        self.fields["social_links"].label = "Другие ссылки и портфолио"
        self.fields["social_links"].help_text = "По одной полной ссылке в строке"
        self.fields["phone"].widget.attrs.update(
            {
                "autocomplete": "tel",
                "data-russian-phone": "true",
                "inputmode": "tel",
            }
        )
        self.fields["website"].widget.attrs.update(
            {
                "autocomplete": "url",
                "data-website-url": "true",
                "inputmode": "url",
            }
        )

    def clean_phone(self):
        """Нормализует российский номер до сохранения формы."""

        return normalize_russian_phone(self.cleaned_data.get("phone", ""))

    def clean_website(self):
        """Добавляет https:// к адресу сайта без указанной схемы."""

        return normalize_website_url(self.cleaned_data.get("website", ""))


class ServicePackageForm(BootstrapModelForm):
    class Meta:
        model = ServicePackage
        fields = ["name", "event_format", "services", "price"]
        widgets = {"services": forms.Textarea(attrs={"rows": 4})}
        labels = {"services": "Состав пакета", "price": "Цена, ₽"}
        help_texts = {"services": "Каждую услугу укажите с новой строки.", "price": "Цена предложения клиенту. Ноль допустим."}


class LeadDateFilterForm(forms.Form):
    """Проверяет границы даты создания для переходов из аналитики."""

    date_from = forms.DateField(
        label="Создан от", required=False, input_formats=("%Y-%m-%d",),
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date", "class": "form-control"}),
    )
    date_to = forms.DateField(
        label="Создан до", required=False, input_formats=("%Y-%m-%d",),
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date", "class": "form-control"}),
    )

    def clean(self):
        cleaned = super().clean()
        start, end = cleaned.get("date_from"), cleaned.get("date_to")
        if start and end and start > end:
            self.add_error("date_to", "Дата окончания должна быть не раньше даты начала.")
        return cleaned


class EventDirectoryFilterForm(forms.Form):
    """Проверяет параметры каталога, в том числе старые ссылки на период."""

    SCOPE_CHOICES = (("active", "Активные"), ("all", "Все"), ("archive", "Архив"))
    PERIOD_CHOICES = (
        ("all", "За всё время"), ("this_month", "Этот месяц"),
        ("next_30", "Следующие 30 дней"), ("custom", "Произвольный период"),
    )
    SORT_CHOICES = (
        ("date_asc", "Ближайшая дата"), ("date_desc", "Поздняя дата"),
        ("created_desc", "Сначала новые"),
    )
    ATTENTION_CHOICES = (
        ("", "Все мероприятия"), ("risks", "Есть риски"),
        ("outcomes", "Не заполнены итоги"), ("unassigned_manager", "Нет ответственного"),
        ("overdue_tasks", "Есть просроченные задачи"),
    )

    q = forms.CharField(label="Поиск", required=False, max_length=255)
    scope = forms.ChoiceField(label="Мероприятия", choices=SCOPE_CHOICES)
    status = forms.ChoiceField(
        label="Статус", required=False,
        choices=(("", "Все статусы"), ("not_cancelled", "Кроме отменённых"), *Event.Status.choices),
    )
    event_format = forms.ChoiceField(label="Формат", required=False)
    manager = forms.ChoiceField(label="Ответственный", required=False)
    attention = forms.ChoiceField(label="Требуют внимания", required=False, choices=ATTENTION_CHOICES)
    period = forms.ChoiceField(label="Период", choices=PERIOD_CHOICES)
    date_from = forms.DateField(
        label="Дата от", required=False, input_formats=("%Y-%m-%d",),
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    date_to = forms.DateField(
        label="Дата до", required=False, input_formats=("%Y-%m-%d",),
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    month = forms.CharField(label="Месяц", required=False, widget=forms.HiddenInput)
    sort = forms.ChoiceField(label="Сортировка", choices=SORT_CHOICES)

    def __init__(self, data=None, *args, **kwargs):
        if data is not None:
            data = data.copy()
            data["scope"] = data.get("scope") or (
                "all" if data.get("status") in {Event.Status.COMPLETED, Event.Status.CANCELLED, "not_cancelled"} else "active"
            )
            data["period"] = data.get("period") or (
                "custom" if any(data.get(key) for key in ("date_from", "date_to", "month")) else "all"
            )
            data["sort"] = data.get("sort") or "date_asc"
            if data["period"] != "custom":
                for key in ("date_from", "date_to", "month"):
                    data[key] = ""
            elif data.get("month") and not (data.get("date_from") or data.get("date_to")):
                month_start = self.parse_month(data["month"])
                if month_start:
                    data["date_from"] = month_start.isoformat()
                    data["date_to"] = month_start.replace(
                        day=calendar.monthrange(month_start.year, month_start.month)[1]
                    ).isoformat()
        super().__init__(data, *args, **kwargs)
        self.event_formats = list(EventFormat.objects.order_by("name"))
        self.event_managers = list(
            User.objects.filter(managed_events__isnull=False).distinct().order_by("username")
        )
        self.fields["event_format"].choices = [
            ("", "Все форматы"), *((str(item.pk), item.name) for item in self.event_formats),
        ]
        self.fields["manager"].choices = [
            ("", "Все ответственные"), ("unassigned", "Без ответственного"),
            *((str(item.pk), item.get_full_name() or item.username) for item in self.event_managers),
        ]

    @staticmethod
    def parse_month(value):
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}", value):
            return None
        try:
            return date.fromisoformat(f"{value}-01")
        except ValueError:
            return None

    def clean_month(self):
        month = self.cleaned_data["month"]
        if month and not self.parse_month(month):
            raise forms.ValidationError("Укажите корректный месяц в формате ГГГГ-ММ.")
        return month

    def clean(self):
        cleaned_data = super().clean()
        date_from = cleaned_data.get("date_from")
        date_to = cleaned_data.get("date_to")
        if cleaned_data.get("period") == "custom" and date_from and date_to and date_from > date_to:
            self.add_error("date_to", "Дата окончания должна быть не раньше даты начала.")
        return cleaned_data


class FinancialFieldsFormMixin:
    """Исключает финансовые поля из отображения, валидации и сохранения без права доступа."""

    financial_fields = ()

    def __init__(self, *args, can_view_finance=False, **kwargs):
        super().__init__(*args, **kwargs)
        if not can_view_finance:
            for name in self.financial_fields:
                self.fields.pop(name, None)


class EventForm(FinancialFieldsFormMixin, BootstrapModelForm):
    financial_fields = ("planned_budget",)

    class Meta:
        model = Event
        fields = [
            "client",
            "lead",
            "event_format",
            "title",
            "date",
            "city",
            "guests_count",
            "planned_budget",
            "goal",
            "preferences",
            "stop_factors",
            "status",
            "manager",
        ]
        widgets = {
            "date": forms.DateInput(),
            "planned_budget": forms.NumberInput(attrs={"min": 0}),
            "goal": forms.Textarea(attrs={"rows": 3}),
            "preferences": forms.Textarea(attrs={"rows": 3}),
            "stop_factors": forms.Textarea(attrs={"rows": 3}),
        }
        labels = {
            "title": "Название мероприятия",
            "lead": "Исходный лид",
            "planned_budget": "Плановый бюджет, ₽",
            "stop_factors": "Ограничения и запреты",
            "status": "Статус",
            "manager": "Ответственный менеджер",
        }
        help_texts = {
            "title": "Если оставить пустым, в карточке будет показано имя клиента.",
            "lead": "Лид, из которого поступил запрос на это мероприятие. Необязательно.",
            "event_format": "Задачи, тайминг, расходы и подрядчики не добавляются автоматически.",
            "guests_count": "Если количество гостей ещё уточняется, укажите 0.",
            "planned_budget": "Укажите 0, если бюджет ещё не определён. Сумма не может быть отрицательной.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["client"].empty_label = "Выберите клиента"
        self.fields["lead"].empty_label = "Не выбран"
        self.fields["event_format"].empty_label = "Не выбран"
        self.fields["title"].widget.attrs["placeholder"] = "Например, ежегодная конференция"
        self.fields["city"].widget.attrs.update(autocomplete="address-level2", placeholder="Например, Москва")
        if "planned_budget" in self.fields:
            self.fields["planned_budget"].min_value = 0
            self.fields["planned_budget"].validators.append(MinValueValidator(0))
        manager_choices = Q(is_active=True, crm_profile__isnull=False)
        if self.instance.pk and self.instance.manager_id:
            manager_choices |= Q(pk=self.instance.manager_id)
        self.fields["manager"].queryset = User.objects.filter(manager_choices).order_by("username")
        self.fields["manager"].empty_label = "Без ответственного"
        self.fields["manager"].label_from_instance = lambda user: user.get_full_name() or user.get_username()


class EventTaskForm(BootstrapModelForm):
    class Meta:
        model = EventTask
        fields = [
            "title",
            "event",
            "responsible",
            "description",
            "deadline",
            "status",
            "deadline_offset_days",
        ]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4}),
            "deadline": forms.DateInput(),
        }

        labels = {
            "title": "Название задачи",
            "deadline": "Срок задачи",
            "deadline_offset_days": "Срок относительно мероприятия, дней",
        }
        help_texts = {
            "deadline": "Указанная дата имеет приоритет. Оставьте срок пустым, чтобы рассчитать его от даты мероприятия.",
            "deadline_offset_days": (
                "Используется только при пустом сроке: −7 — за неделю до мероприятия, 0 — в день мероприятия, "
                "2 — через два дня. Изменение смещения не пересчитывает уже заданный срок."
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["title"].widget.attrs["placeholder"] = "Например, согласовать концепцию с клиентом"
        self.fields["description"].widget.attrs["placeholder"] = "Что нужно сделать и какой результат ожидается"
        self.fields["event"].empty_label = "Выберите мероприятие"
        responsible_choices = Q(is_active=True, crm_profile__isnull=False)
        if self.instance.pk and self.instance.responsible_id:
            responsible_choices |= Q(pk=self.instance.responsible_id)
        self.fields["responsible"].queryset = User.objects.filter(responsible_choices).order_by("username")
        self.fields["responsible"].empty_label = "Без ответственного"
        self.fields["responsible"].label_from_instance = lambda user: user.get_full_name() or user.get_username()
        self.fields["event"].queryset = Event.objects.select_related("client").order_by("date", "title", "id")

    @property
    def deadline_settings_open(self):
        field = self["deadline_offset_days"]
        return bool(field.errors or field.value() not in (None, "", 0, "0"))


class EventTimelineItemForm(BootstrapModelForm):
    """Блок программы с контактом назначенного подрядчика или ручным ответственным."""

    class Meta:
        model = EventTimelineItem
        fields = ["event", "time", "block", "description", "responsible_vendor", "responsible", "responsible_phone"]
        widgets = {
            "time": forms.TimeInput(format="%H:%M", attrs={"type": "time", "step": "60"}),
            "description": forms.Textarea(attrs={"rows": 3}),
            "responsible_phone": forms.TextInput(attrs={"type": "tel", "autocomplete": "off"}),
        }
        labels = {"time": "Время начала", "block": "Блок программы"}
        help_texts = {
            "time": "Время начала блока в формате ЧЧ:ММ.",
            "responsible_vendor": "При выборе подставятся контактное лицо и телефон из профиля подрядчика. Для другого контакта выберите «Указать вручную».",
            "responsible_phone": "Имя и телефон ответственного включаются в скачиваемый PDF.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["event"].disabled = True
        self.fields["block"].widget.attrs["placeholder"] = "Например, встреча гостей"
        # Используем закреплённое мероприятие, а не присланный в POST идентификатор.
        event = self.instance.event_id or self.initial.get("event")
        event_id = getattr(event, "pk", event)
        assignments = EventVendor.objects.filter(event_id=event_id).select_related("vendor").order_by("vendor__name", "role", "id") if event_id else EventVendor.objects.none()
        self.fields["responsible_vendor"].queryset = assignments
        self.fields["responsible_vendor"].empty_label = "Указать вручную / без ответственного"
        self.fields["responsible_vendor"].label_from_instance = lambda item: f"{item.vendor.name} — {item.role} ({item.get_status_display()})"
        self.responsible_contacts = {
            str(item.pk): {"name": item.vendor.contact_person or item.vendor.name, "phone": item.vendor.phone}
            for item in assignments
        }
        self.has_responsible_vendors = bool(self.responsible_contacts)

    def clean(self):
        cleaned = super().clean()
        assignment = cleaned.get("responsible_vendor")
        if assignment:
            # Работает без JavaScript; поля контакта не могут подменить выбранный профиль.
            cleaned["responsible"] = assignment.vendor.contact_person or assignment.vendor.name
            cleaned["responsible_phone"] = assignment.vendor.phone
        cleaned["responsible_phone"] = normalize_russian_phone(cleaned.get("responsible_phone", ""))
        return cleaned

    def __getitem__(self, name):
        field = super().__getitem__(name)
        described_by = [f"{field.auto_id}_helptext"] if field.help_text else []
        if field.errors:
            field.field.widget.attrs["aria-invalid"] = "true"
            described_by.append(f"{field.auto_id}_error")
        if described_by:
            field.field.widget.attrs["aria-describedby"] = " ".join(described_by)
        return field


class EventRiskForm(BootstrapModelForm):
    """Риск и резервный план в рамках закреплённого мероприятия."""

    class Meta:
        model = EventRisk
        fields = ["event", "description", "probability", "plan_b"]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4, "placeholder": "Например, задержка доставки оборудования"}),
            "plan_b": forms.Textarea(attrs={"rows": 4, "placeholder": "Например, заранее согласовать резервного поставщика"}),
        }
        labels = {"description": "Описание риска", "plan_b": "План Б"}
        help_texts = {
            "description": "Что может пойти не по плану и как это повлияет на мероприятие.",
            "probability": "Оцените вероятность возникновения риска: низкая, средняя или высокая.",
            "plan_b": "Какие действия помогут, если риск возникнет. Можно дополнить позже.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["event"].disabled = True

    def __getitem__(self, name):
        field = super().__getitem__(name)
        described_by = [f"{field.auto_id}_helptext"] if field.help_text else []
        if field.errors:
            field.field.widget.attrs["aria-invalid"] = "true"
            described_by.append(f"{field.auto_id}_error")
        if described_by:
            field.field.widget.attrs["aria-describedby"] = " ".join(described_by)
        return field


class EventOutcomeForm(FinancialFieldsFormMixin, BootstrapModelForm):
    financial_fields = ("final_profit",)

    class Meta:
        model = EventOutcome
        fields = ["event", "client_feedback", "final_profit", "lessons_learned", "media_links", "project_rating"]
        widgets = {
            "client_feedback": forms.Textarea(attrs={"rows": 3}),
            "lessons_learned": forms.Textarea(attrs={"rows": 3}),
            "media_links": forms.Textarea(attrs={"rows": 3, "placeholder": "https://..."}),
            "project_rating": forms.Select(choices=[(0, "Без оценки")] + [(rating, f"{rating} из 5") for rating in range(1, 6)]),
        }
        labels = {
            "lessons_learned": "Выводы команды",
            "media_links": "Ссылки на фото и видео",
            "final_profit": "Итоговая прибыль, ₽",
        }
        help_texts = {
            "client_feedback": "Что клиент отметил после мероприятия.",
            "lessons_learned": "Что стоит повторить или изменить в следующем проекте.",
            "media_links": "Добавляйте полные ссылки с https:// или http://, по одной на строку.",
            "final_profit": "Сумма по итогам проекта, которую вы вносите вручную. Убыток можно указать со знаком минус.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["event"].disabled = True

    def __getitem__(self, name):
        field = super().__getitem__(name)
        described_by = [f"{field.auto_id}_helptext"] if field.help_text else []
        if field.errors:
            field.field.widget.attrs["aria-invalid"] = "true"
            described_by.append(f"{field.auto_id}_error")
        if described_by:
            field.field.widget.attrs["aria-describedby"] = " ".join(described_by)
        return field


class EventExpenseForm(BootstrapModelForm):
    class Meta:
        model = EventExpense
        fields = ["event", "category", "vendor_assignment", "amount", "paid_amount"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.show_duplicate_warning = False
        self.duplicate_warning_message = ""
        self.fields["category"].queryset = ExpenseCategory.objects.filter(Q(is_active=True) | Q(pk=self.instance.category_id)).order_by("order", "name")
        self.fields["vendor_assignment"].help_text = "Выберите подрядчика, назначенного на это мероприятие."
        event = self.instance.event if self.instance.pk else self.initial.get("event")
        if event:
            self.fields["event"].disabled = True
            self.fields["event"].initial = event
            self.fields["vendor_assignment"].queryset = EventVendor.objects.filter(event=event).select_related("vendor")
        self.fields["category"].empty_label = "Выберите категорию"
        self.fields["vendor_assignment"].empty_label = "Без назначенного подрядчика"
        self.fields["amount"].label = "Сумма расхода, ₽"
        self.fields["paid_amount"].label = "Уже оплачено, ₽"
        self.fields["paid_amount"].help_text = "От 0 до полной суммы расхода. Статус оплаты рассчитывается автоматически."
        for name in ("amount", "paid_amount"):
            self.fields[name].widget.attrs.update(min="0", inputmode="decimal")
        for name, field in self.fields.items():
            descriptions = []
            if field.help_text:
                descriptions.append(f"id_{name}_helptext")
            if self.is_bound and name in self.errors:
                field.widget.attrs["aria-invalid"] = "true"
                descriptions.append(f"id_{name}_error")
            if descriptions:
                field.widget.attrs["aria-describedby"] = " ".join(descriptions)


    def clean(self):
        """Предупреждает о повторном расходе для того же подрядчика в мероприятии."""

        cleaned_data = super().clean()
        event = cleaned_data.get("event")
        vendor_assignment = cleaned_data.get("vendor_assignment")
        if event and vendor_assignment:
            duplicate_expenses = EventExpense.objects.filter(
                event=event,
                vendor_assignment__vendor=vendor_assignment.vendor,
            )
            if self.instance.pk:
                duplicate_expenses = duplicate_expenses.exclude(pk=self.instance.pk)
            if duplicate_expenses.exists():
                self.show_duplicate_warning = True
                self.duplicate_warning_message = (
                    f"В этом мероприятии уже есть расход для подрядчика «{vendor_assignment.vendor}». "
                    "Проверьте, не является ли новая запись дублем."
                )
        return cleaned_data


class EventVendorForm(BootstrapModelForm):
    class Meta:
        model = EventVendor
        fields = ["event", "vendor", "role", "cost", "status"]

    def __init__(self, *args, can_view_finance=False, **kwargs):
        super().__init__(*args, **kwargs)
        if not can_view_finance:
            self.fields.pop("cost")
        else:
            self.fields["cost"].label = "Стоимость участия, ₽"
            self.fields["cost"].min_value = 0
            self.fields["cost"].validators.append(MinValueValidator(0))
            self.fields["cost"].widget.attrs.update(min="0", inputmode="decimal")
        if self.instance.pk:
            self.fields["event"].disabled = True
        vendors = Vendor.objects.prefetch_related("role_categories").order_by("name")
        self.fields["vendor"].queryset = vendors
        role_map = {}
        for vendor in vendors:
            role_names = set(vendor.role_categories.values_list("name", flat=True))
            role_names.update(role.strip() for role in vendor.roles.split(",") if role.strip())
            role_map[str(vendor.pk)] = sorted(role_names, key=str.casefold)
        self.fields["role"] = forms.ChoiceField(label="Роль на мероприятии", required=True, widget=forms.Select(attrs={"class": "form-select"}))
        vendor_id = self.data.get("vendor") if self.is_bound else getattr(self.instance, "vendor_id", None)
        if vendor_id and str(vendor_id).isascii() and str(vendor_id).isdigit():
            vendor = Vendor.objects.prefetch_related("role_categories").filter(pk=vendor_id).first()
        else:
            vendor = None

        if vendor:
            role_names = set(vendor.role_categories.values_list("name", flat=True))
            role_names.update(role.strip() for role in vendor.roles.split(",") if role.strip())
        else:
            role_names = set()

        if self.instance.role and str(vendor_id) == str(self.instance.vendor_id):
            role_names.add(self.instance.role)
            role_map.setdefault(str(vendor_id), [])
            if self.instance.role not in role_map[str(vendor_id)]:
                role_map[str(vendor_id)].append(self.instance.role)
        self.fields["vendor"].widget.attrs["data-role-map"] = json.dumps(role_map, ensure_ascii=False)
        self.fields["role"].choices = [("", "Сначала выберите подрядчика")] + [
            (name, name) for name in sorted(role_names, key=str.casefold)
        ]

    def __getitem__(self, name):
        field = super().__getitem__(name)
        if field.errors:
            field.field.widget.attrs["aria-invalid"] = "true"
            field.field.widget.attrs["aria-describedby"] = f"{field.auto_id}_error"
        return field


class EventCommunicationForm(BootstrapModelForm):
    class Meta:
        model = EventCommunication
        fields = ["event", "communication_type", "date", "comment", "manager"]
        widgets = {
            "date": forms.DateTimeInput(),
            "comment": forms.Textarea(attrs={"rows": 4, "placeholder": "Например, согласовали время монтажа"}),
        }
        labels = {"communication_type": "Тип общения", "date": "Дата и время", "manager": "Сотрудник"}
        help_texts = {"comment": "Запишите, что обсудили, о чём договорились и что нужно сделать дальше."}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        staff_choices = Q(is_active=True, crm_profile__isnull=False)
        if self.instance.pk:
            self.fields["event"].disabled = True
            if self.instance.manager_id:
                staff_choices |= Q(pk=self.instance.manager_id)
        manager = self.fields["manager"]
        manager.queryset = User.objects.filter(staff_choices).order_by("username")
        manager.empty_label = "Без сотрудника"
        manager.label_from_instance = lambda user: user.get_full_name() or user.get_username()

    def __getitem__(self, name):
        field = super().__getitem__(name)
        described_by = [f"{field.auto_id}_helptext"] if field.help_text else []
        if field.errors:
            field.field.widget.attrs["aria-invalid"] = "true"
            described_by.append(f"{field.auto_id}_error")
        if described_by:
            field.field.widget.attrs["aria-describedby"] = " ".join(described_by)
        return field


class DocumentAttachmentInput(forms.ClearableFileInput):
    template_name = "core/widgets/document_attachment.html"
    clear_checkbox_label = "Снять вложение"

    def is_initial(self, value):
        return bool(value and value.instance.pk)


class EventDocumentForm(BootstrapModelForm):
    class Meta:
        model = EventDocument
        fields = ["event", "document_type", "file", "status"]
        labels = {"document_type": "Тип документа", "file": "Вложение"}
        widgets = {"file": DocumentAttachmentInput()}
        help_texts = {"file": "Файл можно приложить позже. Чтобы заменить существующий, выберите новый файл."}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["event"].disabled = True

    def __getitem__(self, name):
        field = super().__getitem__(name)
        described_by = [f"{field.auto_id}_helptext"] if field.help_text else []
        if field.errors:
            field.field.widget.attrs["aria-invalid"] = "true"
            described_by.append(f"{field.auto_id}_error")
        if described_by:
            field.field.widget.attrs["aria-describedby"] = " ".join(described_by)
        return field
