import contextlib
from concurrent import futures
from functools import wraps
import io
import logging
import os
import runpy
from types import SimpleNamespace
import unittest
from unittest import mock

import grpc
from google.api_core.exceptions import GoogleAPICallError
from jinja2 import TemplateError

import demo_pb2
import email_client
import email_server
from logger import CustomJsonFormatter


SENTINEL = 'privacy-sentinel+customer@example.invalid'


def private_failure(test):
  # Even an unexpected exception (including chained exceptions or mock assertion
  # diagnostics) must not dump the sentinel or captured output on test failure.
  @wraps(test)
  def wrapped(*args, **kwargs):
    try:
      return test(*args, **kwargs)
    except Exception:
      raise AssertionError('Privacy regression test failed; details suppressed.') from None
  return wrapped


@contextlib.contextmanager
def capture_output():
  output = io.StringIO()
  handler = logging.StreamHandler(output)
  handler.setFormatter(CustomJsonFormatter('%(severity)s %(message)s'))
  with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output), \
       mock.patch.object(email_server.logger, 'handlers', [handler]), \
       mock.patch.object(email_client.logger, 'handlers', [handler]):
    yield output


class EmailPrivacyTest(unittest.TestCase):
  def request(self):
    return demo_pb2.SendOrderConfirmationRequest(
      email=SENTINEL,
      order=demo_pb2.OrderResult(order_id=SENTINEL))

  def assert_private(self, *outputs):
    self.assertTrue(all(SENTINEL not in str(output) for output in outputs),
                    'Private data appeared at an output boundary.')

  @private_failure
  def test_dummy_message_is_exact_and_response_is_unchanged(self):
    with capture_output() as output, \
         mock.patch.object(email_server.logger, 'info', wraps=email_server.logger.info) as log:
      response = email_server.DummyEmailService().SendOrderConfirmation(self.request(), None)
    self.assertTrue(response == demo_pb2.Empty())
    self.assertTrue(log.call_args_list == [mock.call('confirmation_requested')])
    self.assert_private(output.getvalue())

  def check_handler(self, render_error=None, send_error=None, expected_code=None):
    # The real mail client is intentionally unimplemented, so bypass only init.
    service = object.__new__(email_server.EmailService)
    service.client = object()
    context = mock.Mock()
    request = self.request()
    with capture_output() as output, \
         mock.patch.object(email_server.template, 'render', return_value='mail',
                           side_effect=render_error) as render, \
         mock.patch.object(email_server.EmailService, 'send_email',
                           side_effect=send_error) as send:
      response = service.SendOrderConfirmation(request, context)
    self.assertTrue(response == demo_pb2.Empty())
    self.assertTrue(render.call_args == mock.call(order=request.order))
    if render_error is None:
      self.assertTrue(send.call_args == mock.call(service.client, SENTINEL, 'mail'))
    else:
      self.assertTrue(not send.called)
    if expected_code is None:
      self.assertTrue(not context.set_code.called)
      self.assertTrue(not context.set_details.called)
    else:
      self.assertTrue(context.set_code.call_args == mock.call(expected_code))
      self.assertTrue(context.set_details.called)
    self.assert_private(output.getvalue(), context.set_details.call_args_list)

  @private_failure
  def test_real_handler_preserves_delivery(self):
    self.check_handler()

  @private_failure
  def test_template_error_is_private_and_internal(self):
    self.check_handler(render_error=TemplateError(SENTINEL),
                       expected_code=grpc.StatusCode.INTERNAL)

  @private_failure
  def test_downstream_error_is_private_and_internal(self):
    self.check_handler(send_error=GoogleAPICallError(SENTINEL),
                       expected_code=grpc.StatusCode.INTERNAL)

  @private_failure
  def test_unexpected_template_error_is_private_and_unknown(self):
    self.check_handler(render_error=RuntimeError(SENTINEL),
                       expected_code=grpc.StatusCode.UNKNOWN)

  @private_failure
  def test_unexpected_downstream_error_is_private_and_unknown(self):
    self.check_handler(send_error=RuntimeError(SENTINEL),
                       expected_code=grpc.StatusCode.UNKNOWN)

  @private_failure
  def test_wire_rpc_errors_preserve_status_without_private_details(self):
    for error, code in [(GoogleAPICallError(SENTINEL), grpc.StatusCode.INTERNAL),
                        (RuntimeError(SENTINEL), grpc.StatusCode.UNKNOWN)]:
      service = object.__new__(email_server.EmailService)
      service.client = object()
      with capture_output() as output, futures.ThreadPoolExecutor(max_workers=1) as pool, \
           mock.patch.object(email_server.template, 'render', return_value='mail'), \
           mock.patch.object(email_server.EmailService, 'send_email', side_effect=error):
        server = grpc.server(pool)
        email_server.demo_pb2_grpc.add_EmailServiceServicer_to_server(service, server)
        port = server.add_insecure_port('127.0.0.1:0')
        server.start()
        try:
          with grpc.insecure_channel('127.0.0.1:' + str(port)) as channel:
            stub = email_server.demo_pb2_grpc.EmailServiceStub(channel)
            try:
              stub.SendOrderConfirmation(self.request(), timeout=5)
            except grpc.RpcError as rpc_error:
              self.assertTrue(rpc_error.code() == code)
              self.assert_private(str(rpc_error), rpc_error.details())
            else:
              self.fail('Expected an RPC error status.')
        finally:
          server.stop(0).wait()
      self.assert_private(output.getvalue())

  @private_failure
  def test_test_failure_diagnostics_are_private(self):
    @private_failure
    def failing():
      raise RuntimeError(SENTINEL)

    diagnostics = io.StringIO()
    result = unittest.TextTestRunner(stream=diagnostics).run(unittest.FunctionTestCase(failing))
    self.assertTrue(len(result.failures) == 1)
    self.assert_private(diagnostics.getvalue())

  @private_failure
  def test_downstream_message_identifier_is_not_logged(self):
    client = mock.Mock()
    client.send_message.return_value = SimpleNamespace(rfc822_message_id=SENTINEL)
    # These configuration globals belong to the unimplemented cloud mail client.
    with capture_output() as output, \
         mock.patch.multiple(email_server, project_id='project', region='region',
                             sender_id='sender', from_address='sender', create=True):
      email_server.EmailService.send_email(client, SENTINEL, 'mail')
    self.assertTrue(client.send_message.call_count == 1)
    self.assertTrue(client.send_message.call_args.kwargs['simple_message']['to'] ==
                    [{'address_spec': SENTINEL}])
    self.assert_private(output.getvalue())

  @private_failure
  def test_client_does_not_log_arbitrary_rpc_details(self):
    error = grpc.RpcError()
    error.details = lambda: SENTINEL
    error.code = lambda: grpc.StatusCode.INTERNAL
    with capture_output() as output, \
         mock.patch.object(email_client.grpc, 'insecure_channel'), \
         mock.patch.object(email_client.demo_pb2_grpc, 'EmailServiceStub') as stub:
      stub.return_value.SendOrderConfirmation.side_effect = error
      email_client.send_confirmation_email(SENTINEL, self.request().order)
    self.assertTrue(bool(output.getvalue()))
    self.assert_private(output.getvalue())

  @private_failure
  def test_tracing_setup_exception_is_not_logged(self):
    # Run the entry point without starting a network listener or a background
    # exporter, and force setup to raise arbitrary downstream exception text.
    with capture_output() as output, \
         mock.patch.dict(os.environ, ENABLE_TRACING='1', DISABLE_PROFILER='1'), \
         mock.patch('opentelemetry.exporter.otlp.proto.grpc.trace_exporter.OTLPSpanExporter',
                    side_effect=RuntimeError(SENTINEL)), \
         mock.patch('opentelemetry.trace.set_tracer_provider'), \
         mock.patch('grpc.server'), \
         mock.patch('time.sleep', side_effect=KeyboardInterrupt):
      runpy.run_module('email_server', run_name='__main__')
    self.assertTrue('tracing disabled' in output.getvalue())
    self.assert_private(output.getvalue())
