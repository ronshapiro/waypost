"""Who sent a message: contact name, push name, phone number. Port of `getSenderName` & co.

Name priority: saved contact name > WhatsApp profile (push) name > `+phone` > "Unknown".
A sender may be a LID (a privacy-preserving ID with no phone number); the phone JID is then
found from the message's alternate sender JID, or from the store.
"""

from __future__ import annotations

import logging

from waypost.api import (
  extract_digits,
  format_phone_number,
  is_lid,
  split_jid,
  to_non_agent_device,
)
from waypost.whatsapp.backend import ContactDetails, WhatsAppBackend

log = logging.getLogger(__name__)


def contact_display_name(contact: ContactDetails) -> str:
  """First non-empty of full name, first name, business name."""
  for name in (contact.full_name, contact.first_name, contact.business_name):
    if name.strip():
      return name.strip()
  return ""


class ContactResolver:
  def __init__(self, backend: WhatsAppBackend) -> None:
    self._backend = backend

  async def phone_jid(self, sender_jid: str, sender_alt_jid: str = "") -> str:
    """The sender's phone-number JID if known, otherwise the plain sender JID."""
    clean = to_non_agent_device(sender_jid)
    if not is_lid(clean):
      return clean
    if sender_alt_jid and not is_lid(sender_alt_jid):
      return to_non_agent_device(sender_alt_jid)
    try:
      found = await self._backend.phone_jid_for_lid(clean)
    except Exception as error:
      log.debug("[Contacts] LID lookup failed for %s: %s", clean, error)
      return clean
    return to_non_agent_device(found) if found else clean

  async def _contact(self, jid: str) -> ContactDetails | None:
    try:
      return await self._backend.contact(to_non_agent_device(jid))
    except Exception as error:
      log.debug("[Contacts] contact lookup failed for %s: %s", jid, error)
      return None

  async def sender_name(self, sender_jid: str, push_name: str, sender_alt_jid: str = "") -> str:
    clean = to_non_agent_device(sender_jid)
    phone_jid = await self.phone_jid(clean, sender_alt_jid)

    for jid in dict.fromkeys((clean, phone_jid)):
      contact = await self._contact(jid)
      if contact is None:
        continue
      if name := contact_display_name(contact):
        return name
      if not push_name and contact.push_name.strip():
        push_name = contact.push_name.strip()

    if push_name.strip():
      return push_name.strip()

    phone_user, phone_server = split_jid(phone_jid)
    if phone_user and not is_lid(phone_jid) and phone_server:
      return format_phone_number(phone_user)
    clean_user = split_jid(clean)[0]
    if clean_user:
      return format_phone_number(clean_user)
    return "Unknown"

  async def sender_phone(self, sender_jid: str, sender_alt_jid: str = "") -> str:
    """Digits of the sender's phone number, or "" for a LID that cannot be resolved."""
    phone_jid = await self.phone_jid(sender_jid, sender_alt_jid)
    user = split_jid(phone_jid)[0]
    if user and not is_lid(phone_jid):
      return extract_digits(user)
    return ""
