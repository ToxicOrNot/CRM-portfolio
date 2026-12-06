from __future__ import annotations

from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.clients.models import Client, ClientContact, ContactType
from apps.clients.services.contact_normalizer import normalize_contact_value
from apps.clients.services.contact_parser import parse_contact_string
from apps.clients.services.duplicate_finder import find_potential_duplicates
from apps.clients.services.phone_normalizer import normalize_phone
from apps.orders.models import Order, OrderStatus


class ClientServiceTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        User = get_user_model()
        cls.user = User.objects.create_user(username="clients-user")

    def create_client(self, **kwargs: object) -> Client:
        data = {"display_name": "Клиент", "created_by": self.user}
        data.update(kwargs)
        return Client.objects.create(**data)

    def test_client_can_be_created_without_name_when_contact_exists(self) -> None:
        client = self.create_client(display_name="")
        contact = ClientContact.objects.create(
            client=client,
            contact_type=ContactType.PHONE,
            raw_value="8 926 123 45-01",
            is_primary=True,
        )

        self.assertEqual(client.display_name, "")
        self.assertEqual(contact.normalized_value, "+79261234501")

    def test_preferred_channel_can_exist_without_contact(self) -> None:
        client = self.create_client(
            display_name="Индира",
            preferred_channel=ContactType.MAX,
            source_text="Индира мах",
        )

        self.assertEqual(client.preferred_channel, ContactType.MAX)
        self.assertEqual(client.contacts.count(), 0)

    def test_client_can_have_multiple_contacts_and_one_primary(self) -> None:
        client = self.create_client()
        ClientContact.objects.create(client=client, contact_type=ContactType.PHONE, raw_value="8916123 45-02", is_primary=True)
        ClientContact.objects.create(client=client, contact_type=ContactType.TELEGRAM, raw_value="@Crm_test_contact_3")

        self.assertEqual(client.contacts.count(), 2)
        self.assertEqual(client.contacts.filter(is_primary=True).count(), 1)

    def test_client_cannot_have_two_primary_contacts(self) -> None:
        client = self.create_client()
        ClientContact.objects.create(client=client, contact_type=ContactType.PHONE, raw_value="8916123 45-02", is_primary=True)

        with self.assertRaises(ValidationError):
            ClientContact.objects.create(client=client, contact_type=ContactType.WHATSAPP, raw_value="8 926 123 45-01", is_primary=True)

    def test_raw_value_is_preserved_and_normalized_value_is_generated(self) -> None:
        contact = ClientContact.objects.create(
            client=self.create_client(),
            contact_type=ContactType.PHONE,
            raw_value="8 926 123 45-01",
        )

        self.assertEqual(contact.raw_value, "8 926 123 45-01")
        self.assertEqual(contact.normalized_value, "+79261234501")

    def test_duplicate_contact_inside_one_client_is_rejected(self) -> None:
        client = self.create_client()
        ClientContact.objects.create(client=client, contact_type=ContactType.PHONE, raw_value="8 926 123 45-01")

        with self.assertRaises(ValidationError):
            ClientContact.objects.create(client=client, contact_type=ContactType.PHONE, raw_value="+7 926 123-45-01")

    def test_same_contact_for_different_clients_is_allowed(self) -> None:
        first = self.create_client(display_name="Первый")
        second = self.create_client(display_name="Второй")

        ClientContact.objects.create(client=first, contact_type=ContactType.PHONE, raw_value="8 926 123 45-01")
        contact = ClientContact.objects.create(client=second, contact_type=ContactType.PHONE, raw_value="+7 926 123-45-01")

        self.assertEqual(contact.normalized_value, "+79261234501")

    def test_clients_are_not_merged_by_name(self) -> None:
        self.create_client(display_name="Ирина")
        self.create_client(display_name="Ирина")

        self.assertEqual(Client.objects.filter(display_name="Ирина").count(), 2)

    def test_russian_phone_normalization(self) -> None:
        cases = {
            "8 926 123 45-01": "+79261234501",
            "7 991 123-45-03": "+79911234503",
            "+7 977 123-45-04": "+79771234504",
            "8916123 45-02": "+79161234502",
        }
        for raw_value, expected in cases.items():
            with self.subTest(raw_value=raw_value):
                self.assertEqual(normalize_phone(raw_value), expected)

    def test_invalid_phone_is_rejected(self) -> None:
        with self.assertRaises(ValidationError):
            normalize_phone("12345")

    def test_international_phone_keeps_country_code(self) -> None:
        self.assertEqual(normalize_phone("+12025550142"), "+12025550142")
        self.assertNotEqual(normalize_phone("+12025550142")[:2], "+7")

    def test_telegram_normalization(self) -> None:
        self.assertEqual(normalize_contact_value(ContactType.TELEGRAM, "@Crm_test_contact_3"), "crm_test_contact_3")
        self.assertEqual(normalize_contact_value(ContactType.TELEGRAM, "t.me/Crm_test_contact_3"), "crm_test_contact_3")
        self.assertEqual(normalize_contact_value(ContactType.TELEGRAM, "https://t.me/Crm_test_contact_3"), "crm_test_contact_3")

    def test_whatsapp_normalization_uses_phone(self) -> None:
        self.assertEqual(normalize_contact_value(ContactType.WHATSAPP, "7 991 123-45-03"), "+79911234503")

    def test_max_markers_are_strict_tokens(self) -> None:
        marker_cases = ["Индира мах", "ДЕМО, макс", "(max)", "max: @crm_test_contact_1"]
        for value in marker_cases:
            with self.subTest(value=value):
                self.assertEqual(parse_contact_string(value).preferred_channel, ContactType.MAX)

        non_marker_cases = ["Максим", "максим", "Максимов", "максимальный", "maximum", "xmax"]
        for value in non_marker_cases:
            with self.subTest(value=value):
                self.assertNotEqual(parse_contact_string(value).preferred_channel, ContactType.MAX)

    def test_parser_handles_required_examples(self) -> None:
        examples = [
            ("7 991 123-45-03 WA", "", ContactType.WHATSAPP, ContactType.WHATSAPP, "+79911234503"),
            ("+7 977 123-45-04", "", "", ContactType.PHONE, "+79771234504"),
            ("+7-916-123-45-05 макс ДЕМО", "ДЕМО", ContactType.MAX, ContactType.MAX, "+79161234505"),
            ("8 926 123 45-01 Casey Example Tg", "Casey Example", ContactType.TELEGRAM, ContactType.TELEGRAM, "+79261234501"),
            ("@Crm_test_contact_3", "", ContactType.TELEGRAM, ContactType.TELEGRAM, "crm_test_contact_3"),
            ("клиент пример 8916123 45-02", "клиент пример", "", ContactType.PHONE, "+79161234502"),
            ("+12025550142", "", "", ContactType.PHONE, "+12025550142"),
        ]
        for source_text, name, channel, contact_type, normalized in examples:
            with self.subTest(source_text=source_text):
                parsed = parse_contact_string(source_text)
                self.assertEqual(parsed.display_name, name)
                self.assertEqual(parsed.preferred_channel, channel)
                self.assertEqual(parsed.contacts[0].contact_type, contact_type)
                self.assertEqual(parsed.contacts[0].normalized_value, normalized)
                self.assertEqual(parsed.source_text, source_text)

    def test_parser_handles_max_without_specific_contact(self) -> None:
        parsed = parse_contact_string("Индира мах")

        self.assertEqual(parsed.display_name, "Индира")
        self.assertEqual(parsed.preferred_channel, ContactType.MAX)
        self.assertEqual(parsed.contacts, [])
        self.assertIn("Указан канал MAX", parsed.warnings[0])

    def test_parser_does_not_treat_invalid_phone_as_display_name(self) -> None:
        parsed = parse_contact_string("@crm_test_contact_2 +7-123-123-45-06")

        self.assertEqual(parsed.display_name, "")
        self.assertEqual(len(parsed.contacts), 1)
        self.assertEqual(parsed.contacts[0].normalized_value, "crm_test_contact_2")
        self.assertTrue(any("Телефон не является корректным номером" in warning for warning in parsed.warnings))

    def test_parser_does_not_write_to_database(self) -> None:
        before = Client.objects.count()

        parse_contact_string("+7-916-123-45-05 макс ДЕМО")

        self.assertEqual(Client.objects.count(), before)

    def test_duplicate_finder_detects_strong_medium_and_weak_matches(self) -> None:
        first = self.create_client(display_name="Ирина")
        ClientContact.objects.create(client=first, contact_type=ContactType.PHONE, raw_value="8 926 123 45-01")
        second = self.create_client(display_name="Другой")
        ClientContact.objects.create(client=second, contact_type=ContactType.WHATSAPP, raw_value="8 926 123 45-01")

        matches = find_potential_duplicates(
            display_name="Ирина",
            contacts=[{"contact_type": ContactType.PHONE, "normalized_value": "+79261234501"}],
        )

        strengths = {match.strength for match in matches}
        self.assertIn("strong", strengths)
        self.assertIn("medium", strengths)
        self.assertIn("weak", strengths)


class ClientInterfaceTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        User = get_user_model()
        cls.user = User.objects.create_user(username="client-ui")
        cls.no_permission_user = User.objects.create_user(username="client-no-perm")
        permissions = Permission.objects.filter(
            content_type__app_label__in=("clients", "orders"),
            codename__in=("add_client", "view_client", "change_client", "add_order", "view_order", "change_order"),
        )
        cls.user.user_permissions.add(*permissions)

    def client_form_data(self, **overrides: object) -> dict[str, object]:
        data: dict[str, object] = {
            "display_name": "Casey Example",
            "preferred_channel": ContactType.TELEGRAM,
            "comment": "Писать вечером",
            "source_text": "8 926 123 45-01 Casey Example Tg",
            "contacts-TOTAL_FORMS": "2",
            "contacts-INITIAL_FORMS": "0",
            "contacts-MIN_NUM_FORMS": "0",
            "contacts-MAX_NUM_FORMS": "1000",
            "contacts-0-contact_type": ContactType.TELEGRAM,
            "contacts-0-raw_value": "8 926 123 45-01",
            "contacts-0-label": "основной",
            "contacts-0-comment": "",
            "contacts-0-is_primary": "on",
            "contacts-1-contact_type": ContactType.EMAIL,
            "contacts-1-raw_value": "IRINA@example.com",
            "contacts-1-label": "",
            "contacts-1-comment": "",
        }
        data.update(overrides)
        return data

    def create_client_with_contact(self) -> Client:
        client = Client.objects.create(display_name="Casey Example", created_by=self.user)
        ClientContact.objects.create(
            client=client,
            contact_type=ContactType.TELEGRAM,
            raw_value="8 926 123 45-01",
            is_primary=True,
        )
        return client

    def create_order(self, **kwargs: object) -> Order:
        data = {
            "order_date": timezone.localdate(),
            "status": OrderStatus.ACCEPTED,
            "work_information": "Фото",
            "contacts": "старый снимок",
            "total_amount": Decimal("100.00"),
            "advance_amount": Decimal("0.00"),
            "additional_payment": Decimal("0.00"),
            "created_by": self.user,
        }
        data.update(kwargs)
        return Order.objects.create(**data)

    def order_form_data(self, **overrides: object) -> dict[str, object]:
        data: dict[str, object] = {
            "order_date": timezone.localdate().isoformat(),
            "status": OrderStatus.ACCEPTED,
            "client": "",
            "order_number": "",
            "work_information": "Фото",
            "contacts": "+7 916 123-45-05",
            "total_amount": "100.00",
            "advance_amount": "0.00",
            "additional_payment": "0.00",
            "comment": "",
        }
        data.update(overrides)
        return data

    def test_user_with_view_permission_sees_client_list(self) -> None:
        self.client.force_login(self.user)

        response = self.client.get(reverse("clients:list"))

        self.assertEqual(response.status_code, 200)

    def test_client_list_partial_returns_rows_for_infinite_scroll(self) -> None:
        for index in range(30):
            Client.objects.create(display_name=f"Клиент {index:02d}", created_by=self.user)
        self.client.force_login(self.user)

        response = self.client.get(reverse("clients:list"), {"page": "2", "partial": "1"})

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "clients/_client_rows.html")
        self.assertContains(response, "<tr")
        self.assertNotContains(response, "<h1")

    def test_authenticated_user_without_permissions_can_see_client_list(self) -> None:
        self.client.force_login(self.no_permission_user)

        response = self.client.get(reverse("clients:list"))

        self.assertEqual(response.status_code, 200)

    def test_user_with_add_permission_can_create_client_with_multiple_contacts(self) -> None:
        self.client.force_login(self.user)

        response = self.client.post(reverse("clients:create"), data=self.client_form_data())

        client = Client.objects.get(display_name="Casey Example")
        self.assertRedirects(response, client.get_absolute_url())
        self.assertEqual(client.created_by, self.user)
        self.assertEqual(client.contacts.count(), 2)
        self.assertEqual(client.contacts.get(contact_type=ContactType.EMAIL).normalized_value, "irina@example.com")

    def test_form_error_keeps_entered_data(self) -> None:
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("clients:create"),
            data=self.client_form_data(
                **{
                    "contacts-0-contact_type": ContactType.PHONE,
                    "contacts-0-raw_value": "12345",
                }
            ),
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Casey Example")
        self.assertContains(response, "12345")

    def test_archive_and_restore_client(self) -> None:
        client = self.create_client_with_contact()
        self.client.force_login(self.user)

        self.client.post(reverse("clients:archive_item", args=[client.pk]))
        client.refresh_from_db()
        self.assertTrue(client.archived)
        self.assertNotContains(self.client.get(reverse("clients:list")), "Casey Example")
        self.assertContains(self.client.get(reverse("clients:archive")), "Casey Example")

        self.client.post(reverse("clients:restore", args=[client.pk]))
        client.refresh_from_db()
        self.assertFalse(client.archived)

    def test_search_by_name_raw_normalized_phone_and_telegram_case(self) -> None:
        self.create_client_with_contact()
        self.client.force_login(self.user)

        for query in ("Casey", "8 926", "89261234501", "+79261234501"):
            with self.subTest(query=query):
                response = self.client.get(reverse("clients:list"), {"q": query})
                self.assertContains(response, "Casey Example")

        telegram_client = Client.objects.create(display_name="Telegram User", created_by=self.user)
        ClientContact.objects.create(client=telegram_client, contact_type=ContactType.TELEGRAM, raw_value="@Crm_test_contact_3")
        response = self.client.get(reverse("clients:list"), {"q": "@CRM_TEST_CONTACT_3"})
        self.assertContains(response, "Telegram User")

    def test_client_detail_shows_contacts_source_text_and_orders(self) -> None:
        client = self.create_client_with_contact()
        client.source_text = "8 926 123 45-01 Casey Example Tg"
        client.preferred_channel = ContactType.TELEGRAM
        client.save()
        self.create_order(client=client, contacts="снимок")
        self.client.force_login(self.user)

        response = self.client.get(client.get_absolute_url())

        self.assertContains(response, "Telegram")
        self.assertContains(response, "8 926 123 45-01")
        self.assertContains(response, "Заказ")
        self.assertContains(response, "8 926 123 45-01 Casey Example Tg")

    def test_parse_preview_does_not_create_client_until_confirmation(self) -> None:
        self.client.force_login(self.user)

        response = self.client.post(reverse("clients:parse"), {"source_text": "+7-916-123-45-05 макс ДЕМО"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "ДЕМО")
        self.assertEqual(Client.objects.count(), 0)

    def test_confirm_parse_creates_client(self) -> None:
        self.client.force_login(self.user)
        data = self.client_form_data(
            display_name="ДЕМО",
            preferred_channel=ContactType.MAX,
            source_text="+7-916-123-45-05 макс ДЕМО",
            **{
                "contacts-0-contact_type": ContactType.MAX,
                "contacts-0-raw_value": "+7-916-123-45-05",
                "contacts-1-contact_type": "",
                "contacts-1-raw_value": "",
            },
        )

        response = self.client.post(reverse("clients:parse_confirm"), data=data)

        client = Client.objects.get(display_name="ДЕМО")
        self.assertRedirects(response, client.get_absolute_url())
        self.assertEqual(client.contacts.get().normalized_value, "+79161234505")

    def test_order_client_can_be_null(self) -> None:
        order = self.create_order(client=None)

        self.assertIsNone(order.client)

    def test_order_creation_from_client_prefills_contact_snapshot(self) -> None:
        client = self.create_client_with_contact()
        self.client.force_login(self.user)

        response = self.client.get(reverse("orders:create"), {"client": client.pk})

        self.assertContains(response, "8 926 123 45-01")

    def test_order_create_with_client_and_empty_contacts_uses_snapshot(self) -> None:
        client = self.create_client_with_contact()
        self.client.force_login(self.user)
        data = {
            "order_date": timezone.localdate().isoformat(),
            "status": OrderStatus.ACCEPTED,
            "client": client.pk,
            "order_number": "",
            "work_information": "Фото",
            "contacts": "",
            "total_amount": "100.00",
            "advance_amount": "0.00",
            "additional_payment": "0.00",
            "comment": "",
        }

        response = self.client.post(reverse("orders:create"), data=data)

        order = Order.objects.get(client=client)
        self.assertRedirects(response, reverse("orders:list"))
        self.assertEqual(order.contacts, "Casey Example\n8 926 123 45-01")

    def test_new_order_with_concrete_contact_creates_client_automatically(self) -> None:
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("orders:create"),
            data=self.order_form_data(contacts="Erina @Crm_test_contact_3"),
        )

        order = Order.objects.get(contacts="Erina @Crm_test_contact_3")
        self.assertRedirects(response, reverse("orders:list"))
        self.assertIsNotNone(order.client)
        self.assertEqual(Client.objects.count(), 1)
        self.assertEqual(order.client.contacts.get().normalized_value, "crm_test_contact_3")

    def test_new_order_with_existing_contact_links_existing_client_automatically(self) -> None:
        client = Client.objects.create(display_name="Erina", created_by=self.user)
        ClientContact.objects.create(
            client=client,
            contact_type=ContactType.TELEGRAM,
            raw_value="@crm_test_contact_3",
        )
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("orders:create"),
            data=self.order_form_data(contacts="Erina https://t.me/CRM_TEST_CONTACT_3"),
        )

        order = Order.objects.get(original_contacts="Erina https://t.me/CRM_TEST_CONTACT_3")
        self.assertRedirects(response, reverse("orders:list"))
        self.assertEqual(order.client, client)
        self.assertEqual(order.contacts, "Erina\n@crm_test_contact_3")
        self.assertEqual(order.original_contacts, "Erina https://t.me/CRM_TEST_CONTACT_3")
        self.assertEqual(client.contacts.count(), 1)

    def test_new_order_with_existing_contact_uses_full_client_snapshot(self) -> None:
        client = Client.objects.create(
            display_name="ДЕМО",
            preferred_channel=ContactType.TELEGRAM,
            created_by=self.user,
        )
        ClientContact.objects.create(
            client=client,
            contact_type=ContactType.PHONE,
            raw_value="+7-916-123-45-05",
        )
        ClientContact.objects.create(
            client=client,
            contact_type=ContactType.TELEGRAM,
            raw_value="@crm_test_contact_4",
        )
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("orders:create"),
            data=self.order_form_data(contacts="ДЕМО 89161234505"),
        )

        order = Order.objects.get(original_contacts="ДЕМО 89161234505")
        self.assertRedirects(response, reverse("orders:list"))
        self.assertEqual(order.client, client)
        self.assertEqual(order.original_contacts, "ДЕМО 89161234505")
        self.assertIn("ДЕМО", order.contacts)
        self.assertIn("+7-916-123-45-05", order.contacts)
        self.assertIn("@crm_test_contact_4", order.contacts)

    def test_new_order_with_only_unique_existing_phone_links_client(self) -> None:
        client = Client.objects.create(display_name="ДЕМО", created_by=self.user)
        ClientContact.objects.create(
            client=client,
            contact_type=ContactType.PHONE,
            raw_value="+7-916-123-45-05",
        )
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("orders:create"),
            data=self.order_form_data(contacts="89161234505"),
        )

        order = Order.objects.get(original_contacts="89161234505")
        self.assertRedirects(response, reverse("orders:list"))
        self.assertEqual(order.client, client)
        self.assertEqual(order.contacts, "ДЕМО\n+7-916-123-45-05")
        self.assertEqual(Client.objects.count(), 1)

    def test_new_order_with_only_phone_without_existing_client_does_not_create_client(self) -> None:
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("orders:create"),
            data=self.order_form_data(contacts="89161234505"),
        )

        order = Order.objects.get(contacts="89161234505")
        self.assertRedirects(response, reverse("orders:list"))
        self.assertIsNone(order.client)
        self.assertEqual(Client.objects.count(), 0)

    def test_new_order_with_unique_existing_name_links_client(self) -> None:
        client = Client.objects.create(display_name="Михаил", created_by=self.user)
        ClientContact.objects.create(client=client, contact_type=ContactType.TELEGRAM, raw_value="@crm_test_contact_5")
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("orders:create"),
            data=self.order_form_data(contacts="Михаил"),
        )

        order = Order.objects.get(original_contacts="Михаил")
        self.assertRedirects(response, reverse("orders:list"))
        self.assertEqual(order.client, client)
        self.assertEqual(order.contacts, "Михаил\n@crm_test_contact_5")

    def test_new_order_with_existing_contact_and_extra_contact_updates_client(self) -> None:
        client = Client.objects.create(display_name="crm_test_name", created_by=self.user)
        ClientContact.objects.create(client=client, contact_type=ContactType.TELEGRAM, raw_value="@crm_test_contact_6")
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("orders:create"),
            data=self.order_form_data(contacts="@crm_test_contact_6 +7 916 123-45-05"),
        )

        order = Order.objects.get(original_contacts="@crm_test_contact_6 +7 916 123-45-05")
        self.assertRedirects(response, reverse("orders:list"))
        self.assertEqual(order.client, client)
        self.assertEqual(client.contacts.count(), 2)
        self.assertTrue(client.contacts.filter(normalized_value="crm_test_contact_6").exists())
        self.assertTrue(client.contacts.filter(normalized_value="+79161234505").exists())
        self.assertIn("@crm_test_contact_6", order.contacts)
        self.assertIn("+7 916 123-45-05", order.contacts)

    def test_new_order_with_existing_contact_and_invalid_extra_phone_warns_without_adding_contact(self) -> None:
        client = Client.objects.create(display_name="crm_test_contact_2", created_by=self.user)
        ClientContact.objects.create(client=client, contact_type=ContactType.TELEGRAM, raw_value="@crm_test_contact_2")
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("orders:create"),
            data=self.order_form_data(contacts="@crm_test_contact_2 +7-123-123-45-06"),
        )

        order = Order.objects.get(original_contacts="@crm_test_contact_2 +7-123-123-45-06")
        message_texts = [str(message) for message in get_messages(response.wsgi_request)]
        self.assertRedirects(response, reverse("orders:list"))
        self.assertEqual(order.client, client)
        self.assertEqual(client.contacts.count(), 1)
        self.assertFalse(client.contacts.filter(normalized_value="+71231234506").exists())
        self.assertEqual(order.contacts, "crm_test_contact_2\n@crm_test_contact_2")
        self.assertTrue(any("Телефон не является корректным номером" in message for message in message_texts))

    def test_new_order_with_only_name_match_does_not_add_new_contact_to_client(self) -> None:
        client = Client.objects.create(display_name="crm_test_name", created_by=self.user)
        ClientContact.objects.create(client=client, contact_type=ContactType.TELEGRAM, raw_value="@crm_test_contact_6")
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("orders:create"),
            data=self.order_form_data(contacts="crm_test_name +7 916 123-45-05"),
        )

        order = Order.objects.get(original_contacts="crm_test_name +7 916 123-45-05")
        self.assertRedirects(response, reverse("orders:list"))
        self.assertEqual(order.client, client)
        self.assertEqual(client.contacts.count(), 1)
        self.assertFalse(client.contacts.filter(normalized_value="+79161234505").exists())
        self.assertEqual(order.contacts, "crm_test_name\n@crm_test_contact_6")

    def test_new_order_with_ambiguous_name_does_not_link_client(self) -> None:
        Client.objects.create(display_name="Михаил", created_by=self.user)
        Client.objects.create(display_name="Михаил", created_by=self.user)
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("orders:create"),
            data=self.order_form_data(contacts="Михаил"),
        )

        order = Order.objects.get(contacts="Михаил")
        self.assertRedirects(response, reverse("orders:list"))
        self.assertIsNone(order.client)
        self.assertEqual(Client.objects.count(), 2)

    def test_new_order_with_phone_and_telegram_without_name_creates_client(self) -> None:
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("orders:create"),
            data=self.order_form_data(contacts="+7 916 123-45-05 @crm_test_contact_7"),
        )

        order = Order.objects.get(contacts="+7 916 123-45-05 @crm_test_contact_7")
        self.assertRedirects(response, reverse("orders:list"))
        self.assertIsNotNone(order.client)
        self.assertEqual(order.client.contacts.count(), 2)
        self.assertTrue(order.client.contacts.filter(normalized_value="+79161234505").exists())
        self.assertTrue(order.client.contacts.filter(normalized_value="crm_test_contact_7").exists())

    def test_new_order_with_only_telegram_without_existing_client_does_not_create_client(self) -> None:
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("orders:create"),
            data=self.order_form_data(contacts="@crm_test_contact_8"),
        )

        order = Order.objects.get(contacts="@crm_test_contact_8")
        self.assertRedirects(response, reverse("orders:list"))
        self.assertIsNone(order.client)
        self.assertEqual(Client.objects.count(), 0)

    def test_new_order_without_concrete_contact_does_not_create_client(self) -> None:
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("orders:create"),
            data=self.order_form_data(contacts="Индира мах"),
        )

        order = Order.objects.get(contacts="Индира мах")
        self.assertRedirects(response, reverse("orders:list"))
        self.assertIsNone(order.client)
        self.assertEqual(Client.objects.count(), 0)

    def test_order_contacts_snapshot_is_independent_from_client_contact_changes(self) -> None:
        client = self.create_client_with_contact()
        order = self.create_order(client=client, contacts="старый снимок")
        contact = client.contacts.get()
        contact.raw_value = "8 916 123 45-02"
        contact.save()
        order.refresh_from_db()

        self.assertEqual(order.contacts, "старый снимок")

    def test_order_detail_shows_client_link_snapshot_and_actual_contacts(self) -> None:
        client = self.create_client_with_contact()
        order = self.create_order(client=client, contacts="снимок заказа")
        self.client.force_login(self.user)

        response = self.client.get(order.get_absolute_url())

        self.assertContains(response, client.get_absolute_url())
        self.assertContains(response, "снимок заказа")
        self.assertContains(response, "+7 926 123-45-01")

    def test_order_detail_shows_resolve_client_button_when_client_is_missing(self) -> None:
        order = self.create_order(contacts="+7-916-123-45-05 макс ДЕМО")
        self.client.force_login(self.user)

        response = self.client.get(order.get_absolute_url())

        self.assertContains(response, "Создать/определить клиента")

    def test_resolve_client_from_order_creates_new_client_when_no_contact_matches(self) -> None:
        order = self.create_order(contacts="+7-916-123-45-05 макс ДЕМО")
        self.client.force_login(self.user)

        response = self.client.post(reverse("orders:resolve_client", args=[order.pk]))

        order.refresh_from_db()
        client = order.client
        self.assertRedirects(response, order.get_absolute_url())
        self.assertIsNotNone(client)
        self.assertEqual(client.display_name, "ДЕМО")
        self.assertEqual(client.preferred_channel, ContactType.MAX)
        self.assertEqual(client.source_text, "+7-916-123-45-05 макс ДЕМО")
        self.assertEqual(client.contacts.get().contact_type, ContactType.MAX)
        self.assertEqual(client.contacts.get().normalized_value, "+79161234505")

    def test_resolve_client_from_order_links_existing_client_by_normalized_phone(self) -> None:
        client = Client.objects.create(display_name="", created_by=self.user)
        ClientContact.objects.create(
            client=client,
            contact_type=ContactType.PHONE,
            raw_value="8 916 123 45 05",
            is_primary=True,
        )
        order = self.create_order(contacts="+7-916-123-45-05 макс ДЕМО")
        self.client.force_login(self.user)

        self.client.post(reverse("orders:resolve_client", args=[order.pk]))

        order.refresh_from_db()
        client.refresh_from_db()
        self.assertEqual(order.client, client)
        self.assertEqual(order.original_contacts, "+7-916-123-45-05 макс ДЕМО")
        self.assertIn("ДЕМО", order.contacts)
        self.assertEqual(client.display_name, "ДЕМО")
        self.assertEqual(client.preferred_channel, ContactType.MAX)
        self.assertEqual(client.contacts.count(), 1)

    def test_resolve_client_from_order_adds_missing_contact_to_existing_client(self) -> None:
        client = Client.objects.create(display_name="Ирина", created_by=self.user)
        ClientContact.objects.create(client=client, contact_type=ContactType.PHONE, raw_value="8 926 123 45-01")
        order = self.create_order(contacts="Ирина 8 926 123 45-01 irina@example.com")
        self.client.force_login(self.user)

        self.client.post(reverse("orders:resolve_client", args=[order.pk]))

        order.refresh_from_db()
        self.assertEqual(order.client, client)
        self.assertEqual(order.original_contacts, "Ирина 8 926 123 45-01 irina@example.com")
        self.assertIn("Ирина", order.contacts)
        self.assertIn("irina@example.com", order.contacts)
        self.assertTrue(client.contacts.filter(contact_type=ContactType.EMAIL, normalized_value="irina@example.com").exists())

    def test_resolve_client_from_order_does_not_choose_between_ambiguous_clients(self) -> None:
        first = Client.objects.create(display_name="Первый", created_by=self.user)
        second = Client.objects.create(display_name="Второй", created_by=self.user)
        ClientContact.objects.create(client=first, contact_type=ContactType.PHONE, raw_value="8 926 123 45-01")
        ClientContact.objects.create(client=second, contact_type=ContactType.WHATSAPP, raw_value="8 926 123 45-01")
        order = self.create_order(contacts="8 926 123 45-01")
        self.client.force_login(self.user)

        self.client.post(reverse("orders:resolve_client", args=[order.pk]))

        order.refresh_from_db()
        self.assertIsNone(order.client)
        self.assertEqual(Client.objects.count(), 2)

    def test_archived_client_is_not_available_for_new_order_choice(self) -> None:
        client = self.create_client_with_contact()
        client.archive()
        client.save()
        order = self.create_order(client=client)
        self.client.force_login(self.user)

        create_response = self.client.get(reverse("orders:create"))
        detail_response = self.client.get(order.get_absolute_url())

        self.assertNotContains(create_response, "Casey Example")
        self.assertContains(detail_response, "Casey Example")

    def test_analyze_order_contacts_is_safe_and_can_write_csv(self) -> None:
        client = self.create_client_with_contact()
        order = self.create_order(contacts="8 926 123 45-01 Casey Example Tg")
        with TemporaryDirectory() as temp_dir:
            csv_path = Path(temp_dir) / "report.csv"
            call_command("analyze_order_contacts", "--csv", csv_path, stdout=StringIO())
            order.refresh_from_db()
            self.assertIsNone(order.client)
            self.assertTrue(csv_path.exists())
            self.assertIn("order_id", csv_path.read_text(encoding="utf-8-sig"))

            call_command("analyze_order_contacts", "--csv", csv_path, "--apply-safe", stdout=StringIO())
            order.refresh_from_db()
            self.assertEqual(order.client, client)

        self.assertEqual(Client.objects.filter(pk=client.pk).count(), 1)

    def test_resolve_order_clients_command_creates_links_and_skips_non_concrete_contacts(self) -> None:
        existing_client = Client.objects.create(display_name="", created_by=self.user)
        ClientContact.objects.create(
            client=existing_client,
            contact_type=ContactType.PHONE,
            raw_value="8 916 123 45 05",
        )
        order_for_existing = self.create_order(contacts="+7-916-123-45-05 макс ДЕМО")
        order_for_new_client = self.create_order(contacts="Erina @Crm_test_contact_3")
        order_without_concrete_contact = self.create_order(contacts="Индира мах")
        order_with_only_phone = self.create_order(contacts="89161234505")

        call_command("resolve_order_clients", "--created-by", self.user.username, stdout=StringIO())

        order_for_existing.refresh_from_db()
        order_for_new_client.refresh_from_db()
        order_without_concrete_contact.refresh_from_db()
        order_with_only_phone.refresh_from_db()
        existing_client.refresh_from_db()

        self.assertEqual(order_for_existing.client, existing_client)
        self.assertEqual(existing_client.display_name, "ДЕМО")
        self.assertEqual(existing_client.preferred_channel, ContactType.MAX)
        self.assertEqual(existing_client.contacts.count(), 1)
        self.assertIsNotNone(order_for_new_client.client)
        self.assertEqual(order_for_new_client.client.contacts.get().normalized_value, "crm_test_contact_3")
        self.assertIsNone(order_without_concrete_contact.client)
        self.assertEqual(order_with_only_phone.client, existing_client)

    def test_resolve_order_clients_dry_run_does_not_change_database(self) -> None:
        order = self.create_order(contacts="Erina @Crm_test_contact_3")

        call_command("resolve_order_clients", "--created-by", self.user.username, "--dry-run", stdout=StringIO())

        order.refresh_from_db()
        self.assertIsNone(order.client)
        self.assertEqual(Client.objects.count(), 0)
