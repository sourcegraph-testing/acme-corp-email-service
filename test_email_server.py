import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import grpc
from google.api_core.exceptions import GoogleAPICallError
from jinja2 import TemplateError

import demo_pb2
import email_client
import email_server
from logger import getJSONLogger, redact_emails


class DummyEmailServiceTest(unittest.TestCase):
  def test_logs_order_confirmation_request(self):
    request = demo_pb2.SendOrderConfirmationRequest(email="customer@example.invalid")
    service = email_server.DummyEmailService()
    output = io.StringIO()

    with redirect_stdout(output), redirect_stderr(output):
      with self.assertLogs(email_server.logger, level="INFO") as logs:
        response = service.SendOrderConfirmation(request, None)

    self.assertEqual(response, demo_pb2.Empty())
    self.assertEqual(len(logs.records), 1)
    self.assertEqual(logs.records[0].getMessage(), 'confirmation_requested')
    self.assertEqual(logs.records[0].args, ())
    self.assertNotIn(request.email, '\n'.join(logs.output) + output.getvalue())


class EmailRedactionTest(unittest.TestCase):
  def setUp(self):
    self.output = io.StringIO()
    with redirect_stdout(self.output):
      self.logger = getJSONLogger(self.id())
    self.addCleanup(self.cleanup_logger)

  def cleanup_logger(self):
    for handler in self.logger.handlers[:]:
      self.logger.removeHandler(handler)
      handler.close()
    for log_filter in self.logger.filters[:]:
      self.logger.removeFilter(log_filter)

  def formatted_record(self):
    output = self.output.getvalue()
    self.assertNotIn('customer@example.invalid', output)
    self.assertIn('[REDACTED_EMAIL]', output)
    return json.loads(output)

  def test_redacts_every_email(self):
    self.assertEqual(
      redact_emails('To: customer@example.invalid, Other.User+tag@sub.example.com'),
      'To: [REDACTED_EMAIL], [REDACTED_EMAIL]')
    self.assertEqual(redact_emails('confirmation_requested'), 'confirmation_requested')

  def test_redacts_message(self):
    self.logger.info('Recipient: customer@example.invalid')
    self.assertEqual(self.formatted_record()['message'], 'Recipient: [REDACTED_EMAIL]')

  def test_redacts_percent_args_and_clears_record_args(self):
    with self.assertLogs(self.logger, level='INFO') as logs:
      self.logger.info('Recipient: %s', 'customer@example.invalid')
    self.assertEqual(logs.records[0].msg, 'Recipient: [REDACTED_EMAIL]')
    self.assertEqual(logs.records[0].args, ())
    self.assertNotIn('customer@example.invalid', '\n'.join(logs.output))

    self.logger.info('Recipient: %(email)s', {'email': 'customer@example.invalid'})
    self.assertEqual(self.formatted_record()['message'], 'Recipient: [REDACTED_EMAIL]')

  def test_redacts_exception_traceback(self):
    try:
      raise ValueError('Provider echoed customer@example.invalid')
    except ValueError:
      self.logger.exception('Sending failed')
    record = self.formatted_record()
    self.assertIn('Traceback', record['exc_info'])
    self.assertIn('ValueError: Provider echoed [REDACTED_EMAIL]', record['exc_info'])

  def test_redacts_extra_fields(self):
    self.logger.info('Sending failed', extra={
      'recipient': 'customer@example.invalid',
      'provider': {'details': 'Rejected customer@example.invalid'},
    })
    record = self.formatted_record()
    self.assertEqual(record['recipient'], '[REDACTED_EMAIL]')
    self.assertEqual(record['provider']['details'], 'Rejected [REDACTED_EMAIL]')

  def test_confirmation_requested_unchanged(self):
    self.logger.info('confirmation_requested')
    self.assertEqual(json.loads(self.output.getvalue())['message'], 'confirmation_requested')


class EmailErrorPrivacyTest(unittest.TestCase):
  def test_server_errors_do_not_expose_provider_messages(self):
    request = demo_pb2.SendOrderConfirmationRequest(email='customer@example.invalid')
    service = object.__new__(email_server.EmailService)
    service.client = mock.Mock()
    for error in (GoogleAPICallError('Provider echoed customer@example.invalid'),
                  TemplateError('Template echoed customer@example.invalid')):
      with self.subTest(error=type(error).__name__):
        context = mock.Mock()
        output = io.StringIO()
        with mock.patch.object(email_server, 'template') as template:
          template.render.return_value = 'confirmation'
          if isinstance(error, TemplateError):
            template.render.side_effect = error
          with mock.patch.object(email_server.EmailService, 'send_email', side_effect=error):
            with redirect_stdout(output), redirect_stderr(output):
              with self.assertLogs(email_server.logger, level='ERROR') as logs:
                response = service.SendOrderConfirmation(request, context)
        self.assertEqual(response, demo_pb2.Empty())
        context.set_code.assert_called_once_with(grpc.StatusCode.INTERNAL)
        details = context.set_details.call_args.args[0]
        combined = details + '\n'.join(logs.output) + output.getvalue()
        self.assertNotIn(request.email, combined)
        self.assertNotIn(str(error), combined)
        self.assertIn(type(error).__name__, '\n'.join(logs.output))

  def test_client_logs_status_not_server_details(self):
    error = grpc.RpcError()
    error.code = mock.Mock(return_value=grpc.StatusCode.INTERNAL)
    error.details = mock.Mock(return_value='Server echoed customer@example.invalid')
    with mock.patch.object(email_client.demo_pb2_grpc, 'EmailServiceStub') as stub:
      stub.return_value.SendOrderConfirmation.side_effect = error
      with mock.patch.object(email_client.grpc, 'insecure_channel'):
        with self.assertLogs(email_client.logger, level='ERROR') as logs:
          email_client.send_confirmation_email('customer@example.invalid', demo_pb2.OrderResult())
    self.assertIn('INTERNAL', '\n'.join(logs.output))
    self.assertNotIn('customer@example.invalid', '\n'.join(logs.output))
    error.details.assert_not_called()
