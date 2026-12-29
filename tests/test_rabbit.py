import json
from unittest.mock import MagicMock, patch

import pytest
from pika.exceptions import AMQPConnectionError, ChannelClosedByBroker, ConnectionClosedByBroker

from exabgp_process import rabbit


class Done(Exception):
    """Ends the endless loop of the process"""


def run(connections):
    """Run the process with the given results of connection attempts, then stop it."""
    logger = MagicMock()
    with patch.object(rabbit.pika, "BlockingConnection", side_effect=[*connections, Done]) as connect, patch.object(
        rabbit, "sleep"
    ) as sleep, patch.object(rabbit.signal, "signal") as on_signal:
        with pytest.raises((Done, SystemExit)) as result:
            rabbit.api("user", "pass", "exa_api", "localhost", 5672, "/", logger)
    return MagicMock(connect=connect, sleep=sleep, on_signal=on_signal, logger=logger, result=result)


def get_callback():
    connection = MagicMock()
    run([connection])
    return connection.channel.return_value.basic_consume.call_args.kwargs["on_message_callback"]


def deliver(body):
    channel, method = MagicMock(), MagicMock(delivery_tag=7)
    get_callback()(channel, method, None, body)
    return channel


def test_command_is_passed_to_exabgp_and_acknowledged(capsys):
    channel = deliver(json.dumps({"author": "a", "source": "UI", "command": "announce route x"}).encode())
    assert capsys.readouterr().out == "announce route x\n"
    channel.basic_ack.assert_called_once_with(delivery_tag=7)
    channel.basic_nack.assert_not_called()


@pytest.mark.parametrize("body", [b"", b"not json", b"\xff", b"[]", b"null", b'"x"', b"{}", b'{"command": null}'])
def test_malformed_message_is_dropped_and_not_requeued(body, capsys):
    channel = deliver(body)
    assert capsys.readouterr().out == ""
    channel.basic_nack.assert_called_once_with(delivery_tag=7, requeue=False)
    channel.basic_ack.assert_not_called()


def test_closed_stdout_ends_the_process_without_acknowledging():
    channel = MagicMock()
    callback = get_callback()
    with patch.object(rabbit.sys, "stdout") as stdout:
        stdout.flush.side_effect = BrokenPipeError
        with pytest.raises(SystemExit) as result:
            callback(channel, MagicMock(), None, b'{"command": "x"}')
    assert result.value.code == 1
    channel.basic_ack.assert_not_called()
    channel.basic_nack.assert_not_called()


def test_queue_is_never_created():
    connection = MagicMock()
    run([connection])
    connection.channel.return_value.queue_declare.assert_called_once_with(queue="exa_api", passive=True)


def test_waits_until_the_queue_exists():
    missing = [MagicMock(), MagicMock()]
    for connection in missing:
        connection.channel.return_value.queue_declare.side_effect = ChannelClosedByBroker(404, "NOT_FOUND")
    ready = MagicMock()
    process = run([*missing, ready])
    assert [c.args[0] for c in process.sleep.call_args_list[:2]] == [rabbit.QUEUE_CHECK_DELAY] * 2
    ready.channel.return_value.start_consuming.assert_called_once()
    # Pika raises the error of the closed channel again, the connection must not be reused
    for connection in missing:
        connection.channel.assert_called_once()
        connection.close.assert_called_once()
    # one message in the log, not one for each check
    messages = [c.args[0] for c in process.logger.warning.call_args_list]
    assert sum("does not exist yet" in m for m in messages) == 1


@pytest.mark.parametrize("error", [AMQPConnectionError(), OSError("name resolution failed")])
def test_unavailable_rabbitmq_is_retried(error):
    connection = MagicMock()
    process = run([error, connection])
    assert process.sleep.call_args_list[0].args == (rabbit.RECONNECT_DELAY,)
    connection.channel.return_value.start_consuming.assert_called_once()


@pytest.mark.parametrize("error", [ChannelClosedByBroker(403, "ACCESS_REFUSED"), ConnectionClosedByBroker(541, "ERR")])
def test_error_of_queue_check_does_not_end_the_process(error):
    broken, connection = MagicMock(), MagicMock()
    broken.channel.return_value.queue_declare.side_effect = error
    process = run([broken, connection])
    assert process.sleep.call_args_list[0].args == (rabbit.RECONNECT_DELAY,)
    broken.close.assert_called_once()
    connection.channel.return_value.start_consuming.assert_called_once()


def test_lost_connection_is_retried_even_if_close_fails():
    broken, connection = MagicMock(), MagicMock()
    broken.channel.return_value.start_consuming.side_effect = AMQPConnectionError()
    broken.close.side_effect = AMQPConnectionError()
    run([broken, connection])
    connection.channel.return_value.start_consuming.assert_called_once()


def test_signal_ends_the_process_and_closes_the_connection():
    connection = MagicMock()
    connection.channel.return_value.start_consuming.side_effect = SystemExit(0)
    process = run([connection])
    assert process.result.type is SystemExit
    connection.close.assert_called_once()
    handlers = {c.args[0]: c.args[1] for c in process.on_signal.call_args_list}
    with pytest.raises(SystemExit) as result:
        handlers[rabbit.signal.SIGTERM](None, None)
    assert result.value.code == 0
