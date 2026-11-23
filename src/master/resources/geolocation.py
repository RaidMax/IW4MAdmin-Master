"""
IP geolocation resource used by the IW4MAdmin webfront.
Returns an ipwhois.app-format response so the provider behind it can change without client updates.

Callers must identify themselves with their IW4MAdmin instance id in the X-Instance-Id header;
requests are rate limited per instance, with a looser per-address limit as a backstop against
callers that rotate instance ids.
"""

import logging
import re
from functools import wraps

from flask import request
from flask_restful import Resource

from .. import limiter
from ..config import config
from ..geolocation import geolocation_service

logger = logging.getLogger(__name__)

INSTANCE_ID_HEADER = 'X-Instance-Id'
# IW4MAdmin instance ids are GUIDs; allow any reasonable token of that shape
_INSTANCE_ID_PATTERN = re.compile(r'^[A-Za-z0-9-]{8,64}$')


def _instance_id() -> str:
    return (request.headers.get(INSTANCE_ID_HEADER) or '').strip()


def _instance_key() -> str:
    return f'instance:{_instance_id().lower()}'


def _client_address_key() -> str:
    """Real client address when behind Cloudflare / a reverse proxy."""
    address = (
        request.headers.get('CF-Connecting-IP') or
        request.headers.get('X-Real-IP') or
        request.remote_addr
    )
    return f'address:{address}'


def _require_instance_id(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        if not _INSTANCE_ID_PATTERN.match(_instance_id()):
            return {'success': False, 'message': f'{INSTANCE_ID_HEADER} header is required'}, 401
        return func(*args, **kwargs)

    return wrapper


class GeoLocation(Resource):
    # Flask-RESTful applies these in order, so the last one runs first:
    # reject requests without an instance id before they count against any limit
    decorators = [
        limiter.limit(config.geolocation_rate_limit, key_func=_instance_key),
        limiter.limit(config.geolocation_address_rate_limit, key_func=_client_address_key),
        _require_instance_id,
    ]

    def get(self, ip: str):
        lang = (request.args.get('lang') or 'en').strip()[:10] or 'en'

        try:
            return geolocation_service.locate(ip, lang), 200
        except ValueError:
            return {'ip': ip, 'success': False, 'message': 'invalid IP address'}, 400
