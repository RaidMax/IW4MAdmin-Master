from .. import api
from ..resources.health import Health
from ..resources.instance import Instance
from ..resources.authenticate import Authenticate
from ..resources.version import Version
from ..resources.history_graph import HistoryGraph
from ..resources.localization import Localization
from ..resources.analytics import Analytics
from ..resources.geolocation import GeoLocation

api.add_resource(Health, '/health')
api.add_resource(Instance, '/instance/', '/instance/<string:id>')
api.add_resource(Version, '/version', '/version/<int:api_version>')
api.add_resource(Authenticate, '/authenticate')
api.add_resource(HistoryGraph, '/history/', '/history/<int:history_count>')
api.add_resource(Localization, '/localization/', '/localization/<string:language_tag>')
api.add_resource(Analytics, '/analytics/', '/analytics/<string:trend_type>')
api.add_resource(GeoLocation, '/geolocation/<string:ip>')
