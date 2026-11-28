"""BizHub Market - application entrypoint.

The original single-file app.py (25,481 lines) is split into:

    core.py          Flask app object, config, state, helpers, hooks, filters
    routes_admin.py  admin + super-admin console
    routes_api.py    JSON API endpoints
    routes_vendor.py vendor storefront, sparks, promotions
    routes_orders.py cart, checkout, orders, coupons
    routes_delivery.py delivery, dispatch, BizRides
    routes_social.py notifications, live streaming, YouTube
    routes_payments.py Paystack, subscriptions, sponsorships
    routes_misc.py   public pages, auth, account settings

Every module registers on the same `app` object, so endpoint names and
url_for() calls are unchanged. Run with:  python app.py
"""
import os

from core import (  # noqa: F401
    app,
    logger,
    _inject_csrf_into_forms,
    _migrate_business_hours_to_structured,
)

import routes_admin  # noqa: F401
import routes_api  # noqa: F401
import routes_delivery  # noqa: F401
import routes_misc  # noqa: F401
import routes_orders  # noqa: F401
import routes_payments  # noqa: F401
import routes_social  # noqa: F401
import routes_vendor  # noqa: F401

# Registered last on purpose: Flask runs after_request handlers in reverse
# registration order, so this makes the CSRF injector run BEFORE _gzip_response.
# Previously gzip packed the HTML first and the injector saw compressed bytes,
# so no token was added and every form without an explicit hidden input
# (e.g. the /delivery-area picker) was rejected with 400.
app.after_request(_inject_csrf_into_forms)


# Legacy free-text opening hours are converted once the whole module (and
# therefore query_db) is available.
try:
    _migrate_business_hours_to_structured()
except Exception:
    logger.exception("Working-hours migration failed")


if __name__ == "__main__":
    ssl_context = "adhoc" if os.environ.get("BIZHUB_HTTPS") == "1" else None
    app.run(
        debug=os.environ.get("FLASK_DEBUG", "0") == "1",
        host="0.0.0.0",
        ssl_context=ssl_context,
    )
