"""Who the caller is: the principal, the user behind it, and the guards.

The principal is JSON with the user beside it, so the server's default task
binding (which reads `sub`) works unchanged, a guard or handler in the web
process reads `who.user`, and a queued job gets `{"sub": ...}` alone."""

from __future__ import annotations

from collections.abc import Mapping


class UserPrincipal(dict):
    """`{"sub": str(user.pk)}`, with the Django user as the attribute `user`.
    Only the dict crosses a queue; `.user` stays in the process that made it."""

    __slots__ = ("user",)

    def __init__(self, user):
        super().__init__(sub=str(user.pk))
        self.user = user


def principal_for(user):
    """The principal for a resolved user: None unless it is authenticated."""
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    return UserPrincipal(user)


def _pk(who):
    if not isinstance(who, Mapping) or not isinstance(who.get("sub"), str):
        raise TypeError("get_user takes a principal from micromcp.django: a dict with a str "
                        "'sub', or None")
    return who["sub"]


def get_user(who):
    """The user behind a principal: `who.user` in the web process, else a
    query by primary key (in a queue worker, where the principal is a plain
    dict). None for None. A user deleted since raises the model's
    `DoesNotExist`. `is_active` is not checked: the call was authorized when
    it was made, and a job that must check again does so."""
    if who is None:
        return None
    if isinstance(who, UserPrincipal):
        return who.user
    from django.contrib.auth import get_user_model
    return get_user_model()._default_manager.get(pk=_pk(who))


async def aget_user(who):
    """`get_user` for async code."""
    if who is None:
        return None
    if isinstance(who, UserPrincipal):
        return who.user
    from django.contrib.auth import get_user_model
    return await get_user_model()._default_manager.aget(pk=_pk(who))


# -- guards ---------------------------------------------------------------------
# A guard is called with the principal in the web process, where it is a
# UserPrincipal or None; anything else (a project's own principal) is denied.

def _user(who):
    return who.user if isinstance(who, UserPrincipal) else None


def login_required(who) -> bool:
    """Guard: the caller is logged in."""
    return _user(who) is not None


def staff_required(who) -> bool:
    """Guard: the caller is logged in and `is_staff`."""
    user = _user(who)
    return user is not None and bool(getattr(user, "is_staff", False))


def superuser_required(who) -> bool:
    """Guard: the caller is logged in and `is_superuser`."""
    user = _user(who)
    return user is not None and bool(getattr(user, "is_superuser", False))


def permission_required(*perms):
    """Guard factory: the caller is logged in and has every permission named
    (`"app_label.codename"`), as `user.has_perms` judges it. An async guard,
    so the permission query runs as Django's async ORM expects."""
    if not perms:
        raise TypeError("permission_required needs at least one permission")
    for perm in perms:
        if not isinstance(perm, str):
            raise TypeError(f"permission_required takes permission names as strs, not "
                            f"{type(perm).__name__}")

    async def guard(who) -> bool:
        user = _user(who)
        if user is None:
            return False
        if hasattr(user, "ahas_perms"):
            return bool(await user.ahas_perms(perms))
        from asgiref.sync import sync_to_async
        return bool(await sync_to_async(user.has_perms)(perms))

    guard.__name__ = guard.__qualname__ = f"permission_required{perms!r}"
    return guard
