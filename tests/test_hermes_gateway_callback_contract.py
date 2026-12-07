"""Synthetic fixture for a proposed gateway callback, not a supported host API."""

import hashlib
import unittest
from dataclasses import dataclass, field, replace


@dataclass(frozen=True, slots=True)
class ReceiptV1:
    """Proposed host-issued receipt for the original human DM at ingress."""

    version: int
    platform: str
    sender_id: str
    chat_id: str
    message_id: str
    update_id: int
    text_sha256: str


@dataclass(frozen=True, slots=True)
class CompletionV1:
    version: int
    profile_id: str
    admission_id: str
    receipt: ReceiptV1
    delivery_confirmed: bool
    original_input: str = field(repr=False)


def _identifier(value: object) -> bool:
    return type(value) is str and bool(value.strip())


def validate_completion(
    completion: object, *, owner_profile: str, admission_id: str, enabled: bool = False,
) -> tuple[str, str, ReceiptV1] | None:
    """Model the replay identity check, not provenance or write authorization.

    The proposal assumes trusted host attestation and independently supplied
    owner and admission state. This fixture cannot establish that trust.
    """
    if (enabled is not True or type(completion) is not CompletionV1
            or type(completion.version) is not int or completion.version != 1
            or completion.delivery_confirmed is not True
            or not _identifier(owner_profile) or not _identifier(admission_id)
            or not _identifier(completion.profile_id) or completion.profile_id != owner_profile
            or not _identifier(completion.admission_id) or completion.admission_id != admission_id):
        return None

    receipt = completion.receipt
    if (type(receipt) is not ReceiptV1 or type(receipt.version) is not int or receipt.version != 1
            or not all(_identifier(value) for value in
                       (receipt.platform, receipt.sender_id, receipt.chat_id, receipt.message_id))
            or type(receipt.update_id) is not int or receipt.update_id < 0
            or type(receipt.text_sha256) is not str):
        return None

    text = completion.original_input
    prefix = 'remember that '
    if type(text) is not str or len(text) > 4_000 + len(prefix):
        return None
    try:
        digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
    except UnicodeEncodeError:
        return None
    if (digest != receipt.text_sha256 or not text.isprintable()
            or text[:len(prefix)].lower() != prefix or not text[len(prefix):].strip()):
        return None
    return owner_profile, admission_id, receipt


class GatewayCallbackContractTests(unittest.TestCase):
    def setUp(self):
        text = 'Remember that I prefer café.'
        receipt = ReceiptV1(1, 'telegram', 'sender', 'chat', 'message', 42,
                            '84b70eabbdca17bbe135dbb8bbb03ff0bb090fdc789950e579d8bdfd9e330485')
        self.completion = CompletionV1(1, 'owner', 'admitted', receipt, True, text)

    def validate(self, completion, **overrides):
        controls = {'owner_profile': 'owner', 'admission_id': 'admitted', 'enabled': True}
        return validate_completion(completion, **(controls | overrides))

    def test_exact_replay_identity_is_stable(self):
        receipt = self.completion.receipt
        expected = ('owner', 'admitted', receipt)
        self.assertEqual(self.validate(self.completion), expected)
        self.assertEqual(self.validate(self.completion), expected)
        self.assertEqual(self.validate(replace(self.completion, receipt=replace(receipt))), expected)

    def test_different_admission_or_receipt_changes_identity(self):
        receipt = self.completion.receipt
        original = self.validate(self.completion)
        other_admission = replace(self.completion, admission_id='another')
        self.assertIsNone(self.validate(other_admission))
        self.assertIsNone(self.validate(self.completion, admission_id='another'))
        other_key = self.validate(other_admission, admission_id='another')
        self.assertEqual(other_key, ('owner', 'another', receipt))
        self.assertNotEqual(other_key, original)
        other_receipt = replace(receipt, message_id='another')
        other_key = self.validate(replace(self.completion, receipt=other_receipt))
        self.assertEqual(other_key, ('owner', 'admitted', other_receipt))
        self.assertNotEqual(other_key, original)

    def test_default_off_and_strict_opt_in(self):
        self.assertIsNone(validate_completion(self.completion, owner_profile='owner',
                                              admission_id='admitted'))
        for enabled in (False, None, 1, 'true'):
            self.assertIsNone(self.validate(self.completion, enabled=enabled))

    def test_rejects_unsupported_or_unbound_completion(self):
        for fields in ({'version': 2}, {'version': True}, {'profile_id': 'other'},
                       {'admission_id': 'stale'}, {'delivery_confirmed': False},
                       {'delivery_confirmed': 1}, {'original_input': None},
                       {'receipt': None}, {'receipt': replace(self.completion.receipt, version=2)},
                       {'receipt': replace(self.completion.receipt, update_id=True)}):
            with self.subTest(fields=fields):
                self.assertIsNone(self.validate(replace(self.completion, **fields)))
        self.assertIsNone(self.validate(self.completion.receipt))

    def test_checks_exact_utf8_input_digest(self):
        receipt = self.completion.receipt
        self.assertEqual(hashlib.sha256(self.completion.original_input.encode('utf-8')).hexdigest(),
                         receipt.text_sha256)
        wrong_digest = replace(receipt, text_sha256='0' * 64)
        self.assertIsNone(self.validate(replace(self.completion, receipt=wrong_digest)))
        for text in ('Remember that I prefer cafe\u0301.', self.completion.original_input + ' ',
                     'Remember that a different input.', '\ud800'):
            self.assertIsNone(self.validate(replace(self.completion, original_input=text)))

    def test_valid_digest_does_not_supply_intent(self):
        for text in ('I prefer tea.', 'Do not remember that I prefer tea.',
                     ' Remember that I prefer tea.', 'Remember that   ',
                     'Remember that I prefer tea.\nAnother line'):
            receipt = replace(self.completion.receipt,
                              text_sha256=hashlib.sha256(text.encode('utf-8')).hexdigest())
            self.assertIsNone(self.validate(replace(self.completion, receipt=receipt,
                                                   original_input=text)))
