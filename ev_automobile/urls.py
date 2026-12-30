from clinic import views
from clinic.bookings import Bookings
from clinic.referrals import Referrals
from clinic.sales import Leads, Sales
from django.conf import settings
from django.contrib import admin
from django.urls import include, path, re_path
from rest_framework.routers import SimpleRouter


class MobileRouter(SimpleRouter):
    def get_method_map(self, viewset, method_map):
        allowed = {
            k: v for k, v in method_map.items() if k in viewset.http_method_names
        }
        return super().get_method_map(viewset, allowed)


router = MobileRouter(trailing_slash=False)
for name, cls in {
    "referrals": Referrals,
    "leads": Leads,
    "sales": Sales,
    "brands": views.Brands,
    "scooters": views.Scooters,
    "problems": views.Problems,
    "slots": views.Slots,
    "vehicles": views.Vehicles,
    "addresses": views.Addresses,
    "bookings": Bookings,
    "notifications": views.Notices,
}.items():
    router.register(name, cls, basename=name)

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/user/", include("User.urls")),
    path("api/", include(router.urls)),
    path("api/business", views.Screens.as_view({"get": "config"})),
    path("api/business/update", views.Screens.as_view({"post": "config"})),
    path("api/home", views.Screens.as_view({"get": "dashboard"})),
    path("api/customers", views.Screens.as_view({"get": "directory"})),
    path("api/customers/<uuid:pk>", views.Screens.as_view({"get": "directory"})),
    path("api/reports", views.Screens.as_view({"get": "reports"})),
    re_path(
        r"^media/(?P<folder>brands|scooters|business)/(?P<filename>[\w.-]+)$",
        views.Screens.as_view({"get": "asset"}),
    ),
]


if settings.EV_DEMO:
    from clinic.demo import Demo

    urlpatterns.append(path("api/demo/reset", Demo.as_view({"post": "reset"})))
