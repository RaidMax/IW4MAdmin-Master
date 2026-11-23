"""
IP geolocation service.

Looks an address up through a chain of third-party providers (first healthy one wins) and fills
any gaps, or covers a provider outage, from local MaxMind GeoLite2 City + ASN databases.
Results are returned in the flat ipwhois.app response format that IW4MAdmin consumes.
"""

import ipaddress
import logging
import os
import time
from datetime import datetime
from threading import Lock
from typing import Optional
from zoneinfo import ZoneInfo

import requests
from cachetools import TTLCache

from .config import config

logger = logging.getLogger(__name__)

# fields of the ipwhois.app response that are produced by this service
RESULT_FIELDS = (
    'continent', 'continent_code', 'country', 'country_code', 'region', 'city',
    'latitude', 'longitude', 'asn', 'org', 'isp', 'timezone', 'timezone_gmt', 'timezone_gmtOffset',
)

USER_AGENT = 'IW4MAdmin-Master'


class ProviderUnavailable(Exception):
    """The provider failed in a way that means it should be skipped for a while (outage, quota, auth)."""

    def __init__(self, message: str, retry_after: Optional[float] = None):
        super().__init__(message)
        # seconds the provider asked us to wait, when it said
        self.retry_after = retry_after


def _header_seconds(response: requests.Response, header: str) -> Optional[int]:
    """Integer seconds from a header such as Retry-After or X-Ttl (HTTP-date values are ignored)."""
    value = (response.headers.get(header) or '').strip()
    return int(value) if value.isdigit() else None


def _format_offset(seconds: int) -> str:
    """-18000 -> '-05:00'"""
    sign = '+' if seconds >= 0 else '-'
    hours, remainder = divmod(abs(int(seconds)), 3600)
    return f'{sign}{hours:02d}:{remainder // 60:02d}'


def _pick_name(names: Optional[dict], lang: str) -> Optional[str]:
    """Pick the best localized name from a MaxMind names dict ('en', 'de', 'pt-BR', ...)."""
    if not names:
        return None
    if lang in names:
        return names[lang]
    language = lang.split('-')[0].lower()
    for key, value in names.items():
        if key.split('-')[0].lower() == language:
            return value
    return names.get('en')


def _gmt_offset(timezone_id: Optional[str]) -> tuple:
    """Return ('+HH:MM', offset_seconds) for an IANA timezone id at the current time."""
    if not timezone_id:
        return None, None
    try:
        offset = datetime.now(ZoneInfo(timezone_id)).utcoffset()
    except Exception:
        return None, None
    if offset is None:
        return None, None
    seconds = int(offset.total_seconds())
    return _format_offset(seconds), seconds


def _format_asn(value) -> Optional[str]:
    if value in (None, ''):
        return None
    value = str(value)
    return value if value.upper().startswith('AS') else f'AS{value}'


# --------------------------------------------------------------------------------------------------
# Third-party providers
# --------------------------------------------------------------------------------------------------

class Provider:
    """Base class for an HTTP geolocation provider."""

    def __init__(self, settings: dict):
        self.name = settings.get('name') or settings.get('type')
        self.url = settings['url']
        self.api_key = settings.get('api_key') or ''
        self.timeout = config.geolocation_request_timeout
        self._down_until = 0.0

    @property
    def available(self) -> bool:
        return time.monotonic() >= self._down_until

    def mark_down(self, reason: str, seconds: Optional[float] = None):
        """Skip this provider for `seconds` (as told by the provider), or the configured default cooldown."""
        cooldown = seconds if seconds and seconds > 0 else config.geolocation_provider_cooldown
        # never shorten an existing back-off
        self._down_until = max(self._down_until, time.monotonic() + cooldown)
        logger.warning(f'Geolocation provider {self.name} unavailable ({reason}); skipping for {cooldown}s')

    def _request(self, url: str, params: dict) -> requests.Response:
        try:
            return requests.get(url, params=params, timeout=self.timeout,
                                headers={'User-Agent': USER_AGENT})
        except requests.RequestException as ex:
            raise ProviderUnavailable(f'request failed: {ex}') from ex

    @staticmethod
    def _raise_for_status(response: requests.Response):
        if response.status_code in (401, 402, 403, 429) or response.status_code >= 500:
            raise ProviderUnavailable(f'HTTP {response.status_code}',
                                      retry_after=_header_seconds(response, 'Retry-After'))

    @staticmethod
    def _json(response: requests.Response) -> dict:
        try:
            return response.json()
        except ValueError as ex:
            raise ProviderUnavailable('invalid JSON response') from ex

    def _get_json(self, url: str, params: dict) -> dict:
        response = self._request(url, params)
        self._raise_for_status(response)
        return self._json(response)

    def lookup(self, ip: str, lang: str) -> Optional[dict]:
        """Return a partial result dict, None when the provider has no data for the address,
        or raise ProviderUnavailable."""
        raise NotImplementedError


class IpApiProvider(Provider):
    """
    ip-api.com. The free endpoint (http://ip-api.com/json/{ip}) allows 45 requests/minute per caller IP,
    is HTTP only and non-commercial; an IP that keeps exceeding the limit is banned for an hour, so the
    X-Rl (requests left) / X-Ttl (seconds until reset) headers are honored and the provider is paused
    before the window runs out. The Pro endpoint (https://pro.ip-api.com/json/{ip}) takes a key.
    """

    FIELDS = ('status,message,continent,continentCode,country,countryCode,regionName,city,'
              'lat,lon,timezone,offset,isp,org,as,query')
    LANGUAGES = ('en', 'de', 'es', 'pt-BR', 'fr', 'ja', 'zh-CN', 'ru')

    @classmethod
    def _language(cls, lang: str) -> str:
        if lang in cls.LANGUAGES:
            return lang
        language = lang.split('-')[0].lower()
        return next((l for l in cls.LANGUAGES if l.split('-')[0].lower() == language), 'en')

    def lookup(self, ip: str, lang: str) -> Optional[dict]:
        params = {'fields': self.FIELDS}
        language = self._language(lang)
        if language != 'en':
            params['lang'] = language
        if self.api_key:
            params['key'] = self.api_key

        response = self._request(self.url.format(ip=ip), params)
        remaining = _header_seconds(response, 'X-Rl')
        reset = _header_seconds(response, 'X-Ttl')

        if response.status_code == 429:
            raise ProviderUnavailable('rate limit exceeded', retry_after=reset)
        self._raise_for_status(response)
        data = self._json(response)

        # this response is still good; just don't send another until the window resets
        if remaining is not None and remaining <= 0:
            self.mark_down('rate limit window used up', max(reset, 1) if reset is not None else None)

        if data.get('status') != 'success':
            # "private range", "reserved range", "invalid query"
            return None

        asn = None
        if data.get('as'):
            first = data['as'].split(' ', 1)[0]
            asn = first if first.upper().startswith('AS') else None

        offset = data.get('offset')

        return {
            'continent': data.get('continent'),
            'continent_code': data.get('continentCode'),
            'country': data.get('country'),
            'country_code': data.get('countryCode'),
            'region': data.get('regionName'),
            'city': data.get('city'),
            'latitude': data.get('lat'),
            'longitude': data.get('lon'),
            'asn': asn,
            'org': data.get('org'),
            'isp': data.get('isp'),
            'timezone': data.get('timezone'),
            'timezone_gmt': _format_offset(offset) if isinstance(offset, int) else None,
            'timezone_gmtOffset': offset if isinstance(offset, int) else None,
        }


class IpWhoisProvider(Provider):
    """ipwhois.io family: ipwho.is (free), ipwhois.pro (paid, key) and the legacy flat ipwhois.app format."""

    def lookup(self, ip: str, lang: str) -> Optional[dict]:
        params = {'lang': lang.split('-')[0] if lang not in ('pt-BR', 'zh-CN') else lang}
        if self.api_key:
            params['key'] = self.api_key

        data = self._get_json(self.url.format(ip=ip), params)

        if not data.get('success', True):
            message = str(data.get('message', ''))
            # quota/key problems mean the provider is unusable for now; anything else is "no data"
            if any(word in message.lower() for word in ('limit', 'key', 'upgrade', 'plan')):
                raise ProviderUnavailable(message)
            return None

        connection = data.get('connection') or {}
        timezone = data.get('timezone')

        if isinstance(timezone, dict):  # ipwho.is nested format
            timezone_id = timezone.get('id')
            gmt = timezone.get('utc')
            gmt_offset = timezone.get('offset')
        else:  # legacy flat ipwhois.app format
            timezone_id = timezone
            gmt = data.get('timezone_gmt')
            gmt_offset = data.get('timezone_gmtOffset')

        return {
            'continent': data.get('continent'),
            'continent_code': data.get('continent_code'),
            'country': data.get('country'),
            'country_code': data.get('country_code'),
            'region': data.get('region'),
            'city': data.get('city'),
            'latitude': data.get('latitude'),
            'longitude': data.get('longitude'),
            'asn': _format_asn(connection.get('asn') or data.get('asn')),
            'org': connection.get('org') or data.get('org'),
            'isp': connection.get('isp') or data.get('isp'),
            'timezone': timezone_id,
            'timezone_gmt': gmt,
            'timezone_gmtOffset': int(gmt_offset)
            if gmt_offset is not None and str(gmt_offset).lstrip('-').isdigit() else None,
        }


class IpInfoProvider(Provider):
    """ipinfo.io: the core API (city, region, timezone, org) or IPinfo Lite (country + ASN only, unlimited)."""

    def lookup(self, ip: str, lang: str) -> Optional[dict]:
        params = {'token': self.api_key} if self.api_key else {}
        data = self._get_json(self.url.format(ip=ip), params)

        if data.get('bogon') or 'error' in data:
            return None

        # core API: "org": "AS15169 Google LLC", "loc": "37.4,-122.0", "country": "US"
        asn, org = None, None
        if data.get('org'):
            parts = data['org'].split(' ', 1)
            if parts[0].upper().startswith('AS'):
                asn, org = parts[0], (parts[1] if len(parts) > 1 else None)
            else:
                org = data['org']

        latitude = longitude = None
        if data.get('loc') and ',' in data['loc']:
            latitude, longitude = (float(v) for v in data['loc'].split(',', 1))

        country_code = data.get('country_code') or (data.get('country') if 'country_code' not in data else None)

        return {
            'continent': data.get('continent') if isinstance(data.get('continent'), str) else None,
            'continent_code': data.get('continent_code'),
            # Lite returns a country name in "country"; the core API returns the code there
            'country': data.get('country') if 'country_code' in data else None,
            'country_code': country_code,
            'region': data.get('region'),
            'city': data.get('city'),
            'latitude': latitude,
            'longitude': longitude,
            'asn': _format_asn(data.get('asn') or asn),
            'org': data.get('as_name') or org,
            'isp': data.get('as_name') or org,
            'timezone': data.get('timezone'),
        }


PROVIDER_TYPES = {
    'ip-api': IpApiProvider,
    'ipwhois': IpWhoisProvider,
    'ipinfo': IpInfoProvider,
}


# --------------------------------------------------------------------------------------------------
# MaxMind fallback
# --------------------------------------------------------------------------------------------------

class MaxMindDatabase:
    """Lazily opened GeoLite2 reader that reloads when the file is replaced (e.g. by geoipupdate)."""

    RELOAD_CHECK_SECONDS = 60

    def __init__(self, path: str):
        self.path = path
        self._reader = None
        self._mtime = None
        self._next_check = 0.0
        self._lock = Lock()

    def reader(self):
        now = time.monotonic()
        if now < self._next_check:
            return self._reader

        with self._lock:
            self._next_check = now + self.RELOAD_CHECK_SECONDS
            try:
                mtime = os.path.getmtime(self.path)
            except OSError:
                if self._reader is None:
                    logger.warning(f'MaxMind database not found at {self.path}')
                return self._reader

            if mtime != self._mtime:
                import geoip2.database
                old_reader = self._reader
                self._reader = geoip2.database.Reader(self.path)
                self._mtime = mtime
                logger.info(f'Loaded MaxMind database {self.path}')
                if old_reader is not None:
                    old_reader.close()

        return self._reader


class MaxMindSource:
    def __init__(self, city_path: str, asn_path: str):
        self.city = MaxMindDatabase(city_path)
        self.asn = MaxMindDatabase(asn_path)

    def lookup(self, ip: str, lang: str) -> Optional[dict]:
        from geoip2.errors import AddressNotFoundError

        result = {}

        city_reader = self.city.reader()
        if city_reader is not None:
            try:
                city = city_reader.city(ip)
                result.update({
                    'continent': _pick_name(city.continent.names, lang),
                    'continent_code': city.continent.code,
                    'country': _pick_name(city.country.names, lang),
                    'country_code': city.country.iso_code,
                    'region': _pick_name(city.subdivisions.most_specific.names, lang),
                    'city': _pick_name(city.city.names, lang),
                    'latitude': city.location.latitude,
                    'longitude': city.location.longitude,
                    'timezone': city.location.time_zone,
                })
            except AddressNotFoundError:
                pass
            except Exception as ex:
                logger.warning(f'MaxMind city lookup failed for {ip}: {ex}')

        asn_reader = self.asn.reader()
        if asn_reader is not None:
            try:
                asn = asn_reader.asn(ip)
                result.update({
                    'asn': _format_asn(asn.autonomous_system_number),
                    # GeoLite has no ISP data; the network owner is the closest equivalent.
                    # org is left empty so the webfront doesn't show the same name twice.
                    'isp': asn.autonomous_system_organization,
                })
            except AddressNotFoundError:
                pass
            except Exception as ex:
                logger.warning(f'MaxMind ASN lookup failed for {ip}: {ex}')

        return result or None


# --------------------------------------------------------------------------------------------------
# Service
# --------------------------------------------------------------------------------------------------

class GeoLocationService:
    def __init__(self):
        self.providers = []
        for settings in config.geolocation_providers:
            provider_type = PROVIDER_TYPES.get(settings.get('type'))
            if provider_type is None:
                logger.error(f"Unknown geolocation provider type '{settings.get('type')}'")
                continue
            if settings.get('enabled', True):
                self.providers.append(provider_type(settings))

        self.maxmind = MaxMindSource(config.geolocation_city_db, config.geolocation_asn_db)
        self._cache = TTLCache(maxsize=config.geolocation_cache_max_entries,
                               ttl=config.geolocation_cache_ttl)
        # fallback-only results are cached briefly so full provider data returns once it recovers
        self._fallback_cache = TTLCache(maxsize=config.geolocation_cache_max_entries,
                                        ttl=config.geolocation_fallback_cache_ttl)
        self._lock = Lock()

    @staticmethod
    def parse_address(value: str):
        """Return an ip_address or raise ValueError."""
        return ipaddress.ip_address(value.strip())

    def locate(self, ip: str, lang: str = 'en', max_providers: Optional[int] = None) -> dict:
        """
        :param max_providers: only consider the first N configured providers before falling back to
            MaxMind; background callers use this to keep from spending a secondary provider's
            smaller quota that the /geolocation endpoint depends on
        """
        address = self.parse_address(ip)
        ip = str(address)
        response = {'ip': ip, 'success': False, 'type': f'IPv{address.version}'}

        if not address.is_global:
            response['message'] = 'reserved range'
            return response

        cache_key = (ip, lang)
        with self._lock:
            cached = self._cache.get(cache_key) or self._fallback_cache.get(cache_key)
        if cached is not None:
            return cached

        provider_result, source = None, None
        for provider in self.providers[:max_providers]:
            if not provider.available:
                continue
            try:
                provider_result = provider.lookup(ip, lang)
                source = provider.name
                break
            except ProviderUnavailable as ex:
                provider.mark_down(str(ex), ex.retry_after)
            except Exception as ex:
                logger.exception(f'Geolocation provider {provider.name} error for {ip}')
                provider.mark_down(type(ex).__name__)

        fallback_result = self.maxmind.lookup(ip, lang)

        # provider data wins; MaxMind fills fields the provider didn't return
        merged = dict(fallback_result or {})
        for key, value in (provider_result or {}).items():
            if value not in (None, ''):
                merged[key] = value

        if not merged:
            response['message'] = 'no geolocation data available'
            return response

        if not merged.get('timezone_gmt'):
            merged['timezone_gmt'], merged['timezone_gmtOffset'] = _gmt_offset(merged.get('timezone'))

        response.update({field: merged.get(field) for field in RESULT_FIELDS})
        response['success'] = True
        response['source'] = source if provider_result else 'maxmind'

        with self._lock:
            if provider_result:
                self._cache[cache_key] = response
            elif max_providers is None:
                # a restricted lookup's MaxMind-only answer shouldn't stand in for a full lookup
                self._fallback_cache[cache_key] = response

        return response


geolocation_service = GeoLocationService()
