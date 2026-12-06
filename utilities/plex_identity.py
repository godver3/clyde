"""A stable identity for Clyde's connection to Plex.

plexapi identifies a client by X-Plex-Client-Identifier, which it defaults to
the MAC address (uuid.getnode()), and names it after the hostname. In a Docker
container on a bridge network both change whenever the container is recreated
(an image update, `docker compose up` after a change): the hostname is the new
container ID and the MAC follows the new address. Plex then sees a new device
each time and sends the server owner a "used a new device to access your
server: a7f476ca3afc (Linux)" notification.

apply() gives plexapi an identifier generated once and kept in the config
folder, and the device name "Clyde". The first start after this ships is one
last new device; after that Plex sees the same one.
"""
import logging
import os
import uuid

from utilities.paths import config_dir

IDENTIFIER_FILE = 'plex_client_identifier'
DEVICE_NAME = 'Clyde'
PRODUCT = 'Clyde'


def _load_or_create_identifier() -> str:
    path = config_dir(IDENTIFIER_FILE)
    try:
        with open(path) as f:
            value = f.read().strip()
        if value:
            return value
    except FileNotFoundError:
        pass
    except OSError as e:
        logging.warning(f"Plex identity: could not read {path}: {e}")
    value = f'clyde-{uuid.uuid4().hex}'
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f'{path}.tmp'
        with open(tmp, 'w') as f:
            f.write(value + '\n')
        os.replace(tmp, path)
    except OSError as e:
        # Still use it for this run; the next start makes another.
        logging.warning(f"Plex identity: could not save {path}: {e}")
    return value


def apply() -> str:
    """Point plexapi at the stable identity. Safe to call more than once.

    plexapi builds BASE_HEADERS at import, and server.py/myplex.py import that
    dict (and myplex the identifier itself) by name, so the dict is updated in
    place and myplex's copy is replaced too."""
    identifier = _load_or_create_identifier()
    try:
        import plexapi
        import plexapi.myplex
        plexapi.X_PLEX_IDENTIFIER = identifier
        plexapi.X_PLEX_DEVICE_NAME = DEVICE_NAME
        plexapi.X_PLEX_PRODUCT = PRODUCT
        plexapi.myplex.X_PLEX_IDENTIFIER = identifier
        plexapi.BASE_HEADERS.update({
            'X-Plex-Client-Identifier': identifier,
            'X-Plex-Device-Name': DEVICE_NAME,
            'X-Plex-Product': PRODUCT,
        })
    except Exception as e:
        logging.warning(f"Plex identity: could not apply the stable client identifier: {e}")
    return identifier
