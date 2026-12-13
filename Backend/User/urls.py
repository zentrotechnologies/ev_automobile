from django.urls import path

from .serializers import Registration
from .views import Account, Auth, Members

urlpatterns = [
    path("login", Auth.as_view({"post": "login"})),
    path("register", Auth.as_view({"post": "register"}, serializer_class=Registration)),
    path("logout", Account.as_view({"post": "logout"})),
    path("currentUserDetails", Account.as_view({"get": "profile", "patch": "profile"})),
    path("photo", Account.as_view({"get": "photo"})),
    path("changepassword", Account.as_view({"post": "password"})),
    path("userlist", Members.as_view({"get": "list"})),
    path("createuser", Members.as_view({"post": "create"})),
    path(
        "members/<uuid:pk>",
        Members.as_view({"get": "retrieve", "patch": "partial_update"}),
    ),
]
