import asyncio

from unittest.mock import Mock

from boilerio.background import KeyedJobs, add_message_callback


async def test_busy_key_runs_only_the_latest_queued_job_afterwards():
    jobs = KeyedJobs()
    release = asyncio.Event()
    ran = []

    async def record(name, wait=False):
        if wait:
            await release.wait()
        ran.append(name)

    jobs.submit('reading', lambda: record('first', wait=True))
    jobs.submit('other', lambda: record('other'))
    jobs.submit('reading', lambda: record('replaced'))
    jobs.submit('reading', lambda: record('latest'))
    await asyncio.sleep(0)
    release.set()
    await jobs.wait_idle()
    assert ran == ['other', 'first', 'latest']


async def test_failed_job_is_logged_and_key_is_released(caplog):
    jobs = KeyedJobs()

    async def fail():
        raise RuntimeError('boom')

    jobs.submit('key', fail)
    await jobs.wait_idle()
    assert 'Unexpected error in background work' in caplog.text
    ran = []

    async def succeed():
        ran.append(True)

    jobs.submit('key', succeed)
    await jobs.wait_idle()
    assert ran == [True]


async def test_message_callbacks_run_on_the_event_loop_from_paho_thread():
    received = asyncio.Event()
    messages = []

    def callback(message):
        messages.append(message)
        received.set()

    mqttc = Mock()
    add_message_callback(mqttc, 'sensors/living', callback)
    topic, paho_callback = mqttc.message_callback_add.call_args.args
    assert topic == 'sensors/living'
    await asyncio.to_thread(paho_callback, 'client', 'userdata', 'msg')
    await asyncio.wait_for(received.wait(), 1)
    assert messages == ['msg']
