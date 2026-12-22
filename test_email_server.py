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
    self.assertEqual(len(logs.records), 1, logs.output)
    record = logs.records[0]
    self.assertEqual(record.levelname, "INFO")
    self.assertEqual(record.getMessage(), "confirmation_requested")
    for line in logs.output:
      self.assertNotIn(request.email, line)
