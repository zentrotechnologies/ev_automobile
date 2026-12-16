from django.urls import path

from .views import Account, Auth, Members

urlpatterns = [
    path("login", Auth.as_view({"post": "login"})),
    path("register", Auth.as_view({"post": "register"})),
    path("forgotpassword", Auth.as_view({"post": "forgot_password"})),
    path("resetpassword", Auth.as_view({"post": "reset_password"})),
    path("logout", Account.as_view({"post": "logout"})),
    path("currentUserDetails", Account.as_view({"get": "profile"})),
    path("currentUserDetails/update", Account.as_view({"post": "profile"})),
    path("photo", Account.as_view({"get": "photo"})),
    path("changepassword", Account.as_view({"post": "password"})),
    path("userlist", Members.as_view({"get": "list"})),
    path("createuser", Members.as_view({"post": "create"})),
    path(
        "members/<uuid:pk>",
        Members.as_view({"get": "retrieve"}),
    ),
    path(
        "members/<uuid:pk>/update",
        Members.as_view({"post": "partial_update"}),
    ),
]
