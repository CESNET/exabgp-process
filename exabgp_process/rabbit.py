#!/usr/bin/env python
"""
ExaBGP RabbitMQ API process
This module is process for ExaBGP
https://github.com/Exa-Networks/exabgp/wiki/Controlling-ExaBGP-:-possible-options-for-process

Each command received from the queue is send to stdout and captured by ExaBGP.

ExaBGP restarts this process when it ends, but terminates itself (and all BGP sessions)
when that happens too often. Problems with RabbitMQ therefore must not end the process.
"""

import json
import signal
import sys
from time import sleep

import pika
from pika.exceptions import AMQPError, ChannelClosedByBroker

# seconds to wait before a new connection attempt
RECONNECT_DELAY = 15
# seconds between checks whether the queue has been created
QUEUE_CHECK_DELAY = 5

NOT_FOUND = 404


def parse_command(body):
    """
    Get ExaBGP command from the message
    :param body: bytes, JSON object with key command
    :return: tuple decoded body, command
    :raises ValueError: when the message is malformed
    """
    # JSONDecodeError and UnicodeDecodeError are subclasses of ValueError
    text = body.decode("utf-8")
    route = json.loads(text)
    if not isinstance(route, dict) or not isinstance(route.get("command"), str):
        raise ValueError("message must be a JSON object with a text value of 'command'")
    return text, route["command"]


def close(connection):
    """Close the connection, if there is any. It may be already broken."""
    if connection is None:
        return
    try:
        connection.close()
    except (AMQPError, OSError):
        pass


def api(user, passwd, queue, host, port, vhost, logger):

    def callback(ch, method, properties, body):
        try:
            text, command = parse_command(body)
        except ValueError as e:
            logger.error("Malformed message rejected: {} - {}", type(e).__name__, e)
            ch.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
            return

        logger.info(text)
        try:
            sys.stdout.write("%s\n" % command)
            sys.stdout.flush()
        except OSError as e:
            # The message is not acknowledged, RabbitMQ will deliver it again
            logger.error("ExaBGP does not read commands, exiting: {}", e)
            sys.exit(1)
        ch.basic_ack(delivery_tag=method.delivery_tag)

    def shutdown(signum, frame):
        logger.info("Shutting down gracefully")
        sys.exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    parameters = pika.ConnectionParameters(host, port, vhost, pika.PlainCredentials(user, passwd))

    waiting = False
    while True:
        connection = None
        delay = RECONNECT_DELAY
        try:
            connection = pika.BlockingConnection(parameters)
            channel = connection.channel()
            # The queue is created by the sender. It is only checked here (passive), so its
            # parameters, such as durable, are up to the sender and can never be in conflict.
            channel.queue_declare(queue=queue, passive=True)
            channel.basic_consume(queue=queue, on_message_callback=callback, auto_ack=False)
            logger.info("Consuming queue {}", queue)
            waiting = False
            # returns when the queue is deleted
            channel.start_consuming()
            logger.warning("Queue {} is no longer available", queue)
            delay = QUEUE_CHECK_DELAY
        except (AMQPError, OSError) as e:
            if isinstance(e, ChannelClosedByBroker) and e.reply_code == NOT_FOUND:
                delay = QUEUE_CHECK_DELAY
                if not waiting:
                    logger.warning("Queue {} does not exist yet, waiting for the sender to create it", queue)
                    waiting = True
            else:
                # repr, because str of AMQPConnectionError is empty
                logger.warning("RabbitMQ error, retrying in {} seconds: {!r}", delay, e)
        finally:
            # Always start with a new connection. Pika raises the error of a closed channel
            # again on the next use of the same connection.
            close(connection)
        sleep(delay)
