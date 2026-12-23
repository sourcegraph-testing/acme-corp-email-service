import json
import logging
import sys
import unittest

import demo_pb2
import email_server
from logger import CustomJsonFormatter, redact_emails


class DummyEmailServiceTest(unittest.TestCase):
  def test_logs_order_confirmation_request(self):
    request = demo_pb2.SendOrderConfirmationRequest(email="customer@example.invalid")
    service = email_server.DummyEmailService()

    with self.assertLogs(email_server.logger, level="INFO") as logs:
      response = service.SendOrderConfirmation(request, None)

    self.assertEqual(response, demo_pb2.Empty())
    self.assertEqual(len(logs.records), 1)
    self.assertEqual(logs.records[0].levelno, logging.INFO)
    self.assertEqual(logs.records[0].getMessage(), 'confirmation_requested')
    self.assertEqual(logs.records[0].args, ())
    self.assertNotIn(request.email, '\n'.join(logs.output))


class EmailRedactionTest(unittest.TestCase):
  def setUp(self):
    self.email = 'customer+orders@example.invalid'
    self.formatter = CustomJsonFormatter()

  def format_record(self, message, args=(), extra=None, exc_info=None):
    record = logging.getLogger(__name__).makeRecord(
      __name__, logging.INFO, __file__, 1, message, args, exc_info,
      extra=extra)
    output = self.formatter.format(record)
    self.assertNotIn(self.email, output)
    self.assertIn('[REDACTED_EMAIL]', output)
    return json.loads(output)

  def test_redact_emails(self):
    self.assertEqual(
      redact_emails('To: Customer.Name+tag@example.co.uk, cc: user_2@test.io!'),
      'To: [REDACTED_EMAIL], cc: [REDACTED_EMAIL]!')
    self.assertEqual(redact_emails('confirmation_requested'), 'confirmation_requested')
    self.assertEqual(redact_emails(''), '')

  def test_formatter_redacts_message_args(self):
    output = self.format_record('Request for %s', (self.email,))
    self.assertEqual(output['message'], 'Request for [REDACTED_EMAIL]')

  def test_formatter_redacts_extra(self):
    output = self.format_record('Request failed', extra={'customer': self.email})
    self.assertEqual(output['customer'], '[REDACTED_EMAIL]')

  def test_formatter_redacts_exception_text(self):
    try:
      raise ValueError('Request failed for ' + self.email)
    except ValueError:
      output = self.format_record('Request failed', exc_info=sys.exc_info())
    self.assertIn('ValueError: Request failed for [REDACTED_EMAIL]',
                  output['exc_info'])
