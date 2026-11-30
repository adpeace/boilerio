from unittest.mock import Mock

import pytest

from .. import config


def write(tmp_path, text):
    path = tmp_path / 'config.ini'
    path.write_text(text)
    return path


def test_default_path():
    assert config.CONFIG_PATH == '/etc/boilerio/config.ini'


def test_loads_current_option_names(tmp_path):
    cfg = config.load_config(write(tmp_path, """
[heating]
backend_url = https://heating.example.com/api
api_key_id = 3
api_key_secret = s3cret
"""))
    assert cfg.get('heating', 'backend_url') == 'https://heating.example.com/api'
    assert config.api_key_credentials(cfg) == ('3', 's3cret')


@pytest.mark.parametrize('old,new', [
    ('scheduler_url', 'backend_url'),
    ('scheduler_username', 'api_key_id'),
    ('scheduler_password', 'api_key_secret'),
])
def test_renamed_options_are_rejected_with_the_new_name(tmp_path, old, new):
    with pytest.raises(ValueError, match=rf"\[heating\] {old} is now {new}"):
        config.load_config(write(tmp_path, f"[heating]\n{old} = x\n"))


def test_api_key_credentials_need_both_values(tmp_path):
    only_id = config.load_config(write(tmp_path, "[heating]\napi_key_id = 3\n"))
    assert config.api_key_credentials(only_id) is None
    no_heating = config.load_config(write(tmp_path, "[mqtt]\nhost = broker\n"))
    assert config.api_key_credentials(no_heating) is None


@pytest.mark.parametrize('options, authorization', [
    ({'api_key_id': '3', 'api_key_secret': 'secret'}, 'Basic MzpzZWNyZXQ='),
    ({}, None),
])
async def test_backend_client_sends_device_header_and_configured_auth(options, authorization):
    cfg = config.configparser.RawConfigParser()
    cfg.read_dict({'heating': {'backend_url': 'https://heating.example.com/api', **options}})
    async with config.backend_client(cfg) as client:
        request = client.build_request('POST', '/zones/1/reported_state')
        request = next(client.auth.sync_auth_flow(request)) if client.auth else request
    assert str(request.url) == 'https://heating.example.com/api/zones/1/reported_state'
    assert request.headers['X-Requested-With'] == 'device'
    assert request.headers.get('Authorization') == authorization


def test_mqtt_client_reconnects_quickly_and_subscribes_on_each_successful_connection(monkeypatch):
    client = Mock()
    monkeypatch.setattr(config.mqtt, 'Client', Mock(return_value=client))
    cfg = config.configparser.RawConfigParser()
    cfg.read_dict({'mqtt': {'host': 'broker', 'user': 'user', 'password': 'secret'}})
    subscribe = Mock()

    assert config.mqtt_client(cfg, subscribe) is client
    client.username_pw_set.assert_called_once_with('user', 'secret')
    client.reconnect_delay_set.assert_called_once_with(max_delay=10)
    client.connect_async.assert_called_once_with('broker', 1883, 60)
    client.on_connect(client, None, None, Mock(is_failure=True), None)
    subscribe.assert_not_called()
    client.on_connect(client, None, None, Mock(is_failure=False), None)
    subscribe.assert_called_once_with(client)
