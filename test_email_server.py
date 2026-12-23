import contextlib
import io
import json
import unittest
from unittest import mock

import grpc
from google.api_core.exceptions import GoogleAPICallError
from jinja2 import TemplateError

import demo_pb2
import email_client
import email_server


EMAIL = "customer@example.invalid"


class EmailPrivacyTest(unittest.TestCase):
  def assert_safe_logs(self, logs, logger, messages):
    self.assertEqual([record.getMessage() for record in logs.records], messages)
    for record in logs.records:
      # Check the whole record, not just the formatted message (e.g. exc_info).
      self.assertNotIn(EMAIL, repr(record.__dict__))
      self.assertIsNone(record.exc_info)
      envelope = json.loads(logger.handlers[0].formatter.format(record))
      self.assertEqual(envelope['message'], record.getMessage())
      self.assertEqual(envelope['name'], logger.name)
      self.assertEqual(envelope['severity'], record.levelname)
      self.assertIsInstance(envelope['timestamp'], (int, float))
      self.assertNotIn(EMAIL, json.dumps(envelope))

  def test_dummy_logs_exactly_one_safe_json_message(self):
    request = demo_pb2.SendOrderConfirmationRequest(email=EMAIL)
    output = io.StringIO()
    logger = email_server.logger
    # Exercise the real JSON handler as well as inspecting the emitted record.
    with contextlib.ExitStack() as stack:
      for handler in logger.handlers:
        stack.enter_context(mock.patch.object(handler, 'stream', output))
      handle = stack.enter_context(mock.patch.object(logger, 'handle', wraps=logger.handle))
      response = email_server.DummyEmailService().SendOrderConfirmation(request, None)

    self.assertEqual(response, demo_pb2.Empty())
    self.assertEqual(handle.call_count, 1)
    record = handle.call_args.args[0]
    self.assertEqual(record.msg, 'confirmation_requested')
    self.assertEqual(record.getMessage(), 'confirmation_requested')
    self.assertNotIn(EMAIL, repr(record.__dict__))
    lines = output.getvalue().splitlines()
    self.assertEqual(len(lines), 1)
    envelope = json.loads(lines[0])
    self.assertEqual(envelope['message'], 'confirmation_requested')
    self.assertEqual(envelope['severity'], 'INFO')
    self.assertEqual(envelope['name'], logger.name)
    self.assertIn('timestamp', envelope)
    self.assertNotIn(EMAIL, output.getvalue())

  def check_server_failure(self, preparing, exception):
    # The production constructor is intentionally unimplemented.
    service = object.__new__(email_server.EmailService)
    service.client = mock.Mock()
    request = demo_pb2.SendOrderConfirmationRequest(email=EMAIL)
    request.order.order_id = EMAIL
    context = mock.Mock()
    stdout, stderr = io.StringIO(), io.StringIO()
    with mock.patch.object(email_server, 'template') as template, \
         mock.patch.object(email_server.EmailService, 'send_email') as send, \
         contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
      template.render.return_value = '<html>confirmation</html>'
      if preparing:
        template.render.side_effect = exception
      else:
        send.side_effect = exception
      with self.assertLogs(email_server.logger, level='INFO') as logs:
        response = service.SendOrderConfirmation(request, context)
      if preparing:
        send.assert_not_called()
      else:
        send.assert_called_once_with(service.client, EMAIL, template.render.return_value)

    self.assertEqual(response, demo_pb2.Empty())
    context.set_code.assert_called_once_with(grpc.StatusCode.INTERNAL)
    expected_details = (
      'An error occurred when preparing the confirmation mail.' if preparing else
      'An error occurred when sending the confirmation email.')
    context.set_details.assert_called_once_with(expected_details)
    self.assertNotIn(EMAIL, repr(context.mock_calls))
    self.assertEqual(stdout.getvalue(), '')
    self.assertEqual(stderr.getvalue(), '')
    message = 'confirmation_preparation_failed' if preparing else 'confirmation_send_failed'
    self.assert_safe_logs(logs, email_server.logger, [message])

  def test_failing_server_send_does_not_expose_api_exception(self):
    self.check_server_failure(False, GoogleAPICallError('Rejected recipient: ' + EMAIL))

  def test_failing_template_does_not_expose_order_data(self):
    self.check_server_failure(True, TemplateError('Invalid order: ' + EMAIL))

  def test_unexpected_server_exceptions_are_also_sanitized(self):
    for preparing in (True, False):
      with self.subTest(preparing=preparing):
        self.check_server_failure(preparing, ValueError('Invalid data: ' + EMAIL))

  def test_successful_send_does_not_log_provider_message_id(self):
    client = mock.Mock()
    client.send_message.return_value.rfc822_message_id = EMAIL
    # These configuration globals belong to the unfinished cloud-mail adapter.
    with mock.patch.multiple(email_server, create=True, project_id='project',
                             region='region', sender_id='sender', from_address='sender'), \
         self.assertLogs(email_server.logger, level='INFO') as logs:
      email_server.EmailService.send_email(client, EMAIL, '<html></html>')
    self.assert_safe_logs(logs, email_server.logger, ['confirmation_sent'])

  def test_client_does_not_log_malicious_upstream_details(self):
    for code, status in ((grpc.StatusCode.INTERNAL, 'INTERNAL'),
                         (mock.Mock(name=EMAIL), 'UNKNOWN')):
      with self.subTest(status=status):
        error = grpc.RpcError(EMAIL)
        error.details = mock.Mock(return_value='Failed to send to ' + EMAIL)
        error.code = mock.Mock(return_value=code)
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(email_client.grpc, 'insecure_channel'), \
             mock.patch.object(email_client.demo_pb2_grpc, 'EmailServiceStub') as stub, \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
          stub.return_value.SendOrderConfirmation.side_effect = error
          with self.assertLogs(email_client.logger, level='INFO') as logs:
            email_client.send_confirmation_email(EMAIL, demo_pb2.OrderResult())
        error.details.assert_not_called()
        self.assertEqual(stdout.getvalue(), '')
        self.assertEqual(stderr.getvalue(), '')
        self.assert_safe_logs(logs, email_client.logger,
                              ['confirmation_request_failed status=' + status])


if __name__ == '__main__':
  unittest.main()
