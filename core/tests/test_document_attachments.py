from urllib.parse import parse_qs, urlsplit

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.urls import reverse

from core.models import Event, EventDocument
from core.tests.test_event_workflow import login_user

pytestmark = pytest.mark.django_db


def store_attachment(document):
    document.file.save("Договор.txt", SimpleUploadedFile("Договор.txt", b"original"))
    return document.file.name, document.file.storage


def test_attachment_download_follows_event_read_access(client, django_user_model, crm_objects, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    document = crm_objects["document"]
    filename, _ = store_attachment(document)
    download = reverse("core:event_document_download", args=[document.pk])
    old_media_url = f"/{settings.MEDIA_URL.strip('/')}/{filename}"
    assert client.get(download).status_code == 302
    assert client.get(old_media_url).status_code == 404

    login_user(client, django_user_model, can_manage_events=False)
    response = client.get(download)
    assert response.status_code == 200
    assert response.headers["Content-Disposition"].startswith("attachment;")
    assert "private" in response.headers["Cache-Control"] and "no-store" in response.headers["Cache-Control"]
    assert b"".join(response.streaming_content) == b"original"
    response.close()
    assert client.get(old_media_url).status_code == 404
    html = client.get(reverse("core:event_detail", args=[document.event_id]), {"tab": "documents"}).content.decode()
    assert download in html and "Договор.txt" in html
    assert reverse("core:event_document_update", args=[document.pk]) not in html


@pytest.mark.parametrize("filename", ["", "event_documents/missing.txt"])
def test_unavailable_attachment_returns_404(client, django_user_model, crm_objects, settings, tmp_path, filename):
    settings.MEDIA_ROOT = tmp_path
    login_user(client, django_user_model)
    document = crm_objects["document"]
    document.file = filename
    document.save(update_fields=["file"])
    assert client.get(reverse("core:event_document_download", args=[document.pk])).status_code == 404


@pytest.mark.parametrize("change,shared", [("replace", False), ("replace", True), ("clear", False)])
def test_attachment_change_cleans_only_unreferenced_file_after_commit(
    client, django_user_model, crm_objects, settings, tmp_path, django_capture_on_commit_callbacks, change, shared,
):
    settings.MEDIA_ROOT = tmp_path
    login_user(client, django_user_model, can_manage_events=True)
    document = crm_objects["document"]
    filename, storage = store_attachment(document)
    old_event = document.event
    other_event = Event.objects.create(client=old_event.client, date=old_event.date)
    if shared:
        EventDocument.objects.create(event=other_event, document_type="act", file=filename)
    url = reverse("core:event_document_update", args=[document.pk])
    filters = "task_filter=overdue&document_filter=draft"
    expected = f"{reverse('core:event_detail', args=[old_event.pk])}?tab=documents&{filters}#event-tabs"
    response = client.get(url, {"event_filters": filters, "return_tab": "tasks"})
    assert response.context["cancel_url"] == expected
    assert reverse("core:event_document_download", args=[document.pk]) in response.content.decode()
    payload = {"document_type": "contract", "status": "draft", "event": other_event.pk,
               "event_filters": filters, "return_tab": "tasks"}
    if change == "replace":
        payload["file"] = SimpleUploadedFile("Версия.txt", b"updated")
    else:
        payload["file-clear"] = "on"

    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        response = client.post(url, payload)
        assert response.status_code == 302 and response.url == expected
        assert storage.exists(filename)
    assert len(callbacks) == 1
    assert storage.exists(filename) == shared
    document.refresh_from_db()
    assert document.event_id == old_event.pk
    if change == "replace":
        with document.file.open("rb") as file:
            assert file.read() == b"updated"
    else:
        assert not document.file


def test_attachment_is_kept_on_edit_and_after_rollback(client, django_user_model, crm_objects, settings, tmp_path, django_capture_on_commit_callbacks):
    settings.MEDIA_ROOT = tmp_path
    login_user(client, django_user_model)
    document = crm_objects["document"]
    filename, storage = store_attachment(document)
    url = reverse("core:event_document_update", args=[document.pk])
    fields = {"document_type": "contract", "status": "signed"}
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        assert client.post(url, fields).status_code == 302
        with transaction.atomic():
            assert client.post(url, {**fields, "file-clear": "on"}).status_code == 302
            transaction.set_rollback(True)
    assert not callbacks and storage.exists(filename)
    document.refresh_from_db()
    assert document.file.name == filename


def test_document_filter_changes_only_status(client, django_user_model, crm_objects):
    login_user(client, django_user_model)
    event = crm_objects["event"]
    response = client.get(reverse("core:event_detail", args=[event.pk]), {
        "tab": "documents", "document_filter": "signed", "task_filter": "overdue",
    })
    for option in response.context["document_filters"]:
        assert parse_qs(urlsplit(option["url"]).query) == {
            "tab": ["documents"], "document_filter": [option["value"]], "task_filter": ["overdue"],
        }
