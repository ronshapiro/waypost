"""Sender name/phone resolution (getSenderName / getSenderPhone from handler.go)."""

from fakes import FakeBackend
from waypost.whatsapp.backend import ContactDetails
from waypost.whatsapp.contacts import ContactResolver

PHONE_JID = "972501234567@s.whatsapp.net"
LID_JID = "99887766@lid"


def resolver(backend: FakeBackend) -> ContactResolver:
  return ContactResolver(backend)


async def test_saved_contact_name_beats_push_name():
  backend = FakeBackend(contacts={PHONE_JID: ContactDetails(full_name="Alice Cohen")})
  assert await resolver(backend).sender_name(PHONE_JID, "alice-push") == "Alice Cohen"


async def test_contact_name_order_is_full_first_business():
  backend = FakeBackend(contacts={PHONE_JID: ContactDetails(first_name="Al", business_name="Biz")})
  assert await resolver(backend).sender_name(PHONE_JID, "") == "Al"
  backend.contacts[PHONE_JID] = ContactDetails(business_name=" Biz ")
  assert await resolver(backend).sender_name(PHONE_JID, "") == "Biz"


async def test_push_name_used_when_contact_has_no_name():
  backend = FakeBackend()
  assert await resolver(backend).sender_name(PHONE_JID, "  Pat  ") == "Pat"


async def test_contact_push_name_used_when_message_has_none():
  backend = FakeBackend(contacts={PHONE_JID: ContactDetails(push_name="From Store")})
  assert await resolver(backend).sender_name(PHONE_JID, "") == "From Store"


async def test_falls_back_to_formatted_phone_then_unknown():
  backend = FakeBackend()
  assert await resolver(backend).sender_name(PHONE_JID, "") == "+972501234567"
  assert await resolver(backend).sender_name("@s.whatsapp.net", "") == "Unknown"


async def test_device_suffix_is_ignored():
  backend = FakeBackend(contacts={PHONE_JID: ContactDetails(full_name="Alice")})
  assert await resolver(backend).sender_name("972501234567:12@s.whatsapp.net", "") == "Alice"


async def test_lid_resolves_through_alternate_jid_first():
  backend = FakeBackend(contacts={PHONE_JID: ContactDetails(full_name="Alice")})
  assert await resolver(backend).sender_name(LID_JID, "", PHONE_JID) == "Alice"
  assert await resolver(backend).sender_phone(LID_JID, PHONE_JID) == "972501234567"


async def test_lid_resolves_through_the_store_when_no_alternate():
  backend = FakeBackend(lid_to_phone={LID_JID: PHONE_JID})
  assert await resolver(backend).sender_phone(LID_JID) == "972501234567"
  assert await resolver(backend).sender_name(LID_JID, "") == "+972501234567"


async def test_unresolvable_lid_has_no_phone():
  backend = FakeBackend()
  assert await resolver(backend).sender_phone(LID_JID) == ""
  assert await resolver(backend).sender_name(LID_JID, "") == "+99887766"


async def test_lookup_errors_are_treated_as_not_found():
  class Broken(FakeBackend):
    async def contact(self, jid: str) -> ContactDetails | None:
      raise RuntimeError("store down")

    async def phone_jid_for_lid(self, lid_jid: str) -> str | None:
      raise RuntimeError("store down")

  assert await resolver(Broken()).sender_name(LID_JID, "Pat") == "Pat"
