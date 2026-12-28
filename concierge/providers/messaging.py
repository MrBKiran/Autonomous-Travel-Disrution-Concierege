"""Delivery channels. Each returns normally or raises."""

import smtplib
import ssl
from email.message import EmailMessage

import httpx

from ..models import Member


class InApp:
    name = "app"

    def address(self, member: Member) -> str:
        return member.id

    def send(self, member: Member, title: str, body: str) -> None:
        pass  # the store is the inbox


class SimulatedSms(InApp):
    name = "sms"

    def address(self, member: Member) -> str:
        return member.phone


class TwilioSms(SimulatedSms):
    def __init__(self, account_sid: str, auth_token: str, from_number: str, client: httpx.Client | None = None):
        self.url = f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Messages.json"
        self.auth, self.from_number = (account_sid, auth_token), from_number
        self.client = client or httpx.Client(timeout=15)

    def send(self, member: Member, title: str, body: str) -> None:
        response = self.client.post(self.url, auth=self.auth,
                                    data={"To": member.phone, "From": self.from_number, "Body": body})
        response.raise_for_status()


class SmtpEmail:
    name = "email"

    def __init__(self, host: str, port: int, user: str, password: str, sender: str):
        self.host, self.port, self.user, self.password, self.sender = host, port, user, password, sender

    def address(self, member: Member) -> str:
        return member.email

    def send(self, member: Member, title: str, body: str) -> None:
        message = EmailMessage()
        message["From"], message["To"], message["Subject"] = self.sender, member.email, title
        message.set_content(body)
        with smtplib.SMTP(self.host, self.port, timeout=15) as smtp:
            smtp.starttls(context=ssl.create_default_context())  # verify the server
            if self.user:
                smtp.login(self.user, self.password)
            smtp.send_message(message)
