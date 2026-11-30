import configparser
import logging

import httpx
import paho.mqtt.client as mqtt

logger = logging.getLogger(__name__)
# Like the daemon modules, report MQTT connections above the root logger's default WARNING level.
logger.setLevel(logging.INFO)

CONFIG_PATH = '/etc/boilerio/config.ini'

# Options renamed in 0.5.0, as (section, old name): new name. Configuration
# files using the old names are rejected with a message naming the new ones,
# rather than failing later with a less helpful missing-option error.
RENAMED_OPTIONS = {
    ('heating', 'scheduler_url'): 'backend_url',
    ('heating', 'scheduler_username'): 'api_key_id',
    ('heating', 'scheduler_password'): 'api_key_secret',
}


def load_config(path=CONFIG_PATH):
    cfg = configparser.RawConfigParser()
    with open(path, 'r') as f:
        cfg.read_file(f)
    check_renamed_options(cfg)
    return cfg


def check_renamed_options(cfg):
    renamed = [f"[{section}] {old} is now {new}"
               for (section, old), new in RENAMED_OPTIONS.items()
               if cfg.has_option(section, old)]
    if renamed:
        raise ValueError("Configuration uses renamed options: " + "; ".join(renamed))


def api_key_credentials(cfg):
    """Return the (API key ID, secret) pair for the server, or None if the
    configuration doesn't set both."""
    if cfg.has_option('heating', 'api_key_id') and \
       cfg.has_option('heating', 'api_key_secret'):
        return cfg.get('heating', 'api_key_id'), cfg.get('heating', 'api_key_secret')
    return None


def backend_client(cfg):
    """Return an HTTP client for the configured BoilerIO server, authenticated if an API key is configured."""
    return httpx.AsyncClient(base_url=cfg.get('heating', 'backend_url'), auth=api_key_credentials(cfg),
                             timeout=10, headers={'X-Requested-With': 'device'})


def mqtt_client(cfg, subscribe):
    """Return an MQTT client for the configured broker, calling subscribe(client) on each connection.

    The client connects and reconnects once its network loop starts, retrying
    at most every 10 seconds, so a broker outage delays control only briefly.
    """
    def on_connect(client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            logger.error("Error connecting to MQTT: %s", reason_code)
            return
        logger.info("Connected to MQTT broker")
        subscribe(client)

    def on_disconnect(client, userdata, flags, reason_code, properties):
        logger.warning("Disconnected from MQTT broker: %s", reason_code)

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.username_pw_set(cfg.get('mqtt', 'user'), cfg.get('mqtt', 'password'))
    client.reconnect_delay_set(max_delay=10)
    client.on_connect, client.on_disconnect = on_connect, on_disconnect
    client.connect_async(cfg.get('mqtt', 'host'), 1883, 60)
    return client
