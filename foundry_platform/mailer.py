"""One e-mail over an encrypted, checked connection (v0.181.407): the router's alerts and the
Foundry Client's "the router does not answer".

There is no unencrypted way and no switch for one: a server that offers no encryption, or whose
certificate is not good, gets nothing, and no password either. What went wrong is told by its step
in fixed words: a server's own answer can quote what was sent to it."""

from __future__ import annotations

import re
import smtplib
import socket
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Optional

TIMEOUT_S = 20.0
SECURITY = ("tls", "starttls")
PORTS = {"tls": 465, "starttls": 587}
# a plain address: no name, no list, nothing a header could be made of
_ADDRESS = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
_HOST = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")


class MailError(Exception):
    """step: settings | connection | encryption | certificate | sign_in | address | message.
    `final`: trying again with the same settings does not help."""

    def __init__(self, step: str, text: str, final: bool = False):
        super().__init__(text)
        self.step, self.final = step, final


def check_address(v: str, what: str = "address") -> str:
    v = str(v or "")
    if not _ADDRESS.fullmatch(v) or v != v.strip():
        raise ValueError(f"the {what} must be one plain e-mail address, like name@example.com")
    return v


def check_host(v: str) -> str:
    v = str(v or "")
    if not _HOST.fullmatch(v) or v != v.strip():
        raise ValueError("the mail server is a name like smtp.example.com, without https:// or a port")
    return v


def one_line(text: str, most: int = 200) -> str:
    """A subject: no line break can come through, so nobody adds a header."""
    return " ".join("".join(c if c.isprintable() else " " for c in str(text or "")).split())[:most]


def message(sender: str, to: str, subject: str, body: str) -> EmailMessage:
    m = EmailMessage()
    m["From"] = check_address(sender, "sender's address")
    m["To"] = check_address(to, "receiver's address")
    m["Subject"] = one_line(subject)
    m["Date"] = formatdate()                          # UTC: the mail names no place
    m["Message-ID"] = make_msgid(domain=sender.rpartition("@")[2])
    m["Auto-Submitted"] = "auto-generated"            # no holiday answer comes back
    m.set_content(str(body or ""))
    return m


def send(*, server: str, port: int, security: str, user: str, password: str, sender: str, to: str,
         subject: str, body: str, timeout: float = TIMEOUT_S,
         context: Optional[ssl.SSLContext] = None) -> None:
    """Raises MailError. `context` is for the tests' own certificate."""
    try:
        host = check_host(server)
        if security not in SECURITY:
            raise ValueError("the encryption is tls or starttls")
        msg = message(sender, to, subject, body)
    except ValueError as e:
        raise MailError("settings", str(e), True) from None
    ctx = context or ssl.create_default_context()
    smtp = None
    # the machine's own name is nobody's business: the greeting says "foundry"
    kw = {"local_hostname": "foundry", "timeout": timeout}
    try:
        try:
            if security == "tls":
                smtp = smtplib.SMTP_SSL(host, port, context=ctx, **kw)
            else:
                smtp = smtplib.SMTP(host, port, **kw)
                smtp.ehlo()
                if not smtp.has_extn("starttls"):
                    raise MailError("encryption", f"{host} offers no encryption on port {port}: "
                                    "nothing was sent, and no password either", True)
                smtp.starttls(context=ctx)
            smtp.ehlo()
        except ssl.SSLCertVerificationError:
            raise MailError("certificate", f"the certificate of {host} is not good for that name, or "
                            "nobody known signed it: nothing was sent", True) from None
        except ssl.SSLError:
            raise MailError("encryption", f"no encrypted connection to {host} on port {port}: is it the "
                            "port for this kind of encryption?") from None
        except smtplib.SMTPException:
            raise MailError("connection", f"{host} answers on port {port}, but not as a mail server "
                            "does") from None
        except (TimeoutError, socket.timeout):
            raise MailError("connection", f"{host} did not answer in time on port {port}") from None
        except OSError as e:
            raise MailError("connection", f"no connection to {host} on port {port} "
                            f"({type(e).__name__})") from None
        if user or password:
            try:
                smtp.login(user, password)
            except smtplib.SMTPNotSupportedError:
                raise MailError("sign_in", f"{host} takes no sign-in with a password there", True) from None
            except smtplib.SMTPAuthenticationError as e:
                raise MailError("sign_in", f"{host} refused the sign-in: is the user or the (app) password "
                                "right?", 500 <= int(e.smtp_code or 0) < 600) from None
            except (smtplib.SMTPException, OSError):
                raise MailError("sign_in", f"the connection to {host} ended at the sign-in") from None
            except UnicodeError:
                raise MailError("sign_in", "the user or the password holds characters the mail server "
                                "cannot take", True) from None
        try:
            smtp.send_message(msg)
        except smtplib.SMTPSenderRefused as e:
            raise MailError("address", f"{host} refused the sender's address",
                            int(e.smtp_code or 0) >= 500) from None
        except smtplib.SMTPRecipientsRefused as e:
            codes = [int(v[0]) for v in (e.recipients or {}).values() if v]
            raise MailError("address", f"{host} refused the receiver's address",
                            bool(codes) and min(codes) >= 500) from None
        except (smtplib.SMTPException, OSError):
            raise MailError("message", f"{host} did not take the message") from None
    finally:
        if smtp is not None:
            try:
                smtp.quit()                            # sent is sent, whatever comes back here
            except (smtplib.SMTPException, OSError):
                smtp.close()
