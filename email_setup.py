"""
Turn on email alerts. Run via email_setup.bat.

- Asks which Gmail account sends the alerts, its app password (hidden), and
  where to send them (default: the same address).
- Sends a test email, and only saves the settings if that works.
- Settings are encrypted with your Windows login, like the Rivian session.

Turn email alerts off again:  email_setup.bat off
"""

import getpass
import smtplib
import sys

from app.notify import GMAIL_SMTP, send_email
from app.token_store import clear_email_settings, save_email_settings

APP_PASSWORDS_URL = "https://myaccount.google.com/apppasswords"


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1].lower() == "off":
        clear_email_settings()
        print("Email alerts turned off. Windows notifications still work.")
        return 0

    print("Route Garage - email alerts setup\n")
    print("You need a Gmail APP PASSWORD (not your normal Gmail password):")
    print(f"  1. Open {APP_PASSWORDS_URL}")
    print("     (Google 2-Step Verification has to be on for this page to work.)")
    print('  2. Create one named "Route Garage" and copy the 16 letters.\n')

    sender = input("Gmail address that sends the alerts: ").strip()
    if "@" not in sender:
        print("That doesn't look like an email address.")
        return 1
    password = getpass.getpass("App password (hidden, 16 letters): ")
    password = password.replace(" ", "").strip()
    to = input(f"Send alerts to [{sender}]: ").strip() or sender

    host, port = GMAIL_SMTP
    if not sender.lower().endswith(("@gmail.com", "@googlemail.com")):
        print("\nNot a Gmail address, so I need your provider's outgoing (SMTP) server.")
        host = input("SMTP server (e.g. smtp.mail.yahoo.com): ").strip()
        port = int(input("SMTP port [465]: ").strip() or 465)

    settings = {"from": sender, "to": to, "password": password, "host": host, "port": port}

    print("\nSending a test email...")
    try:
        send_email(
            settings,
            "Route Garage: test alert",
            "Email alerts are working. Car alerts will arrive like this.",
        )
    except smtplib.SMTPAuthenticationError:
        print(
            "The login was rejected. Check the address, and use an app password "
            f"from {APP_PASSWORDS_URL}, not your normal password."
        )
        return 1
    except (smtplib.SMTPException, OSError) as e:
        print(f"Could not send ({type(e).__name__}). Check the address and your internet.")
        return 1

    path = save_email_settings(settings)
    print(f"\nTest email sent to {to}.")
    print(f"Settings saved (encrypted) to:\n  {path}")
    print("\nCar alerts now go to email too. No server restart needed.")
    print("Make sure notifications are on for this inbox in your phone's mail app.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
