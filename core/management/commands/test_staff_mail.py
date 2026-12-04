"""
python manage.py test_staff_mail [--to someone@example.com]

Sends one real message through the configured SMTP server and prints the
result, so mail delivery can be checked from the production host itself.
Without --to it goes to the staff recipients (admin + sellers).
"""
from django.conf import settings
from django.core.management.base import BaseCommand

from core.emails import send_branded_email, staff_recipients


class Command(BaseCommand):
    help = "Send a test notification through the real SMTP settings."

    def add_arguments(self, parser):
        parser.add_argument("--to", help="Single recipient (default: all staff recipients)")

    def handle(self, *args, **opts):
        to = opts["to"] or staff_recipients()
        self.stdout.write(f"Backend: {settings.EMAIL_BACKEND}")
        self.stdout.write(f"SMTP: {settings.EMAIL_HOST}:{settings.EMAIL_PORT} as {settings.EMAIL_HOST_USER}")
        self.stdout.write(f"To: {to}")
        ok = send_branded_email(
            to=to, subject="Test notification", template_name="customer_registered_admin",
            context={"customer_name": "Test Customer", "customer_email": "test@example.com",
                     "customer_url": settings.SITE_URL, "user": None},
        )
        self.stdout.write(self.style.SUCCESS("Sent.") if ok else self.style.ERROR("FAILED - see logs/notifications.log"))
