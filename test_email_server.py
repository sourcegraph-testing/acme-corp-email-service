import unittest

import demo_pb2
import email_server


class DummyEmailServiceTest(unittest.TestCase):
  def test_logs_order_confirmation_request(self):
    request = demo_pb2.SendOrderConfirmationRequest(email="customer@example.invalid")
    service = email_server.DummyEmailService()

    with self.assertLogs(email_server.logger, level="INFO") as logs:
      response = service.SendOrderConfirmation(request, None)

    self.assertEqual(response, demo_pb2.Empty())
    self.assertEqual(
        [(record.levelname, record.getMessage()) for record in logs.records],
        [('INFO', 'confirmation_requested')])
