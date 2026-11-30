"""
Ways to deliver an alert: a Windows notification on this PC, and email.

No extra dependencies: the notification goes through PowerShell, email
through Python's own smtplib.
"""

from __future__ import annotations

import base64
import os
import smtplib
import ssl
import subprocess
import sys
import urllib.request
from email.message import EmailMessage
from email.utils import formataddr

GMAIL_SMTP = ("smtp.gmail.com", 465)


# --- Windows notification ------------------------------------------------------
# Shown under PowerShell's app identity, which Windows always allows.
_TOAST_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml('<toast><visual><binding template="ToastGeneric"><text/><text/></binding></visual></toast>')
$t = $xml.GetElementsByTagName('text')
$t.Item(0).AppendChild($xml.CreateTextNode($env:RG_TITLE)) | Out-Null
$t.Item(1).AppendChild($xml.CreateTextNode($env:RG_BODY)) | Out-Null
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show(
    [Windows.UI.Notifications.ToastNotification]::new($xml))
"""
_TOAST_ENCODED = base64.b64encode(_TOAST_SCRIPT.encode("utf-16-le")).decode()


def show_toast(title: str, body: str) -> None:
    if sys.platform == "win32":
        # Text goes in through environment variables and CreateTextNode, so it
        # can never be run as code or break the notification's XML.
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", _TOAST_ENCODED],
            env={**os.environ, "RG_TITLE": title, "RG_BODY": body},
            capture_output=True,
            timeout=30,
            check=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    elif sys.platform == "darwin":
        script = 'display notification (system attribute "RG_BODY") with title (system attribute "RG_TITLE")'
        subprocess.run(
            ["/usr/bin/osascript", "-e", script],
            env={**os.environ, "RG_TITLE": title, "RG_BODY": body},
            capture_output=True,
            timeout=15,
            check=True,
        )


# --- Email -----------------------------------------------------------------------
def send_email(settings: dict, subject: str, body: str) -> None:
    """
    Send one email. `settings` is what email_setup.py saved:
    {"from", "to", "password", "host", "port"}. Raises on failure.
    """
    msg = EmailMessage()
    msg["From"] = formataddr(("Route Garage", settings["from"]))
    msg["To"] = settings["to"]
    msg["Subject"] = subject
    msg.set_content(f"{body}\n\n-- \nSent by Route Garage on your PC.\n")

    host = settings.get("host") or GMAIL_SMTP[0]
    port = int(settings.get("port") or GMAIL_SMTP[1])
    context = ssl.create_default_context()
    if port == 465:
        server = smtplib.SMTP_SSL(host, port, context=context, timeout=30)
    else:
        server = smtplib.SMTP(host, port, timeout=30)
    with server:
        if port != 465:
            server.starttls(context=context)
        server.login(settings["from"], settings["password"])
        server.send_message(msg)


# --- Mobile Push via ntfy.sh / Webhook ------------------------------------------
def send_webhook_push(target: str, title: str, body: str) -> None:
    """
    Send a mobile push notification via `ntfy.sh/<topic>` or a custom HTTPS URL.
    Accepts either a plain topic name (e.g. `my-r2-alerts`) or a full `https://...` URL.
    """
    clean = (target or "").strip()
    if not clean:
        return
    if clean.startswith(("http://", "https://")):
        url = clean
    else:
        url = f"https://ntfy.sh/{clean.lstrip('/')}"

    safe_title = title.replace("\n", " ").replace("\r", " ")
    req = urllib.request.Request(
        url,
        data=body.encode("utf-8"),
        method="POST",
        headers={
            "Title": safe_title,
            "Tags": "car,zap",
            "User-Agent": "RouteGarage/0.4",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        resp.read()
