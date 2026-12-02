"""Who the caller is: the principal, the user behind it, and the guards.

The principal is JSON with the user beside it, so the server's default task
binding (which reads `sub`) works unchanged, a guard or handler in the web
process reads `who.user`, and a queued job gets `{"sub": ...}` alone."""

from __future__ import annotations

import inspect
import logging
from collections.abc import Mapping

log = logging.getLogger("micromcp.django")
_warned_unsaved = False             # principal_for has logged an unsaved user


class UserPrincipal(dict):
    """`{"sub": str(user.pk)}`, with the Django user as the attribute `user`.
    Only the dict crosses a queue; `.user` stays in the process that made it."""

    __slots__ = ("user",)

    def __init__(self, user):
        super().__init__(sub=str(user.pk))
        self.user = user


def principal_for(user):
    """The principal for a resolved user: None unless it is authenticated,
    active, and saved. A user with `is_active` false is not a caller, as
    Django's `ModelBackend` refuses it, however it was resolved (a token that
    has not expired yet, an `AUTHENTICATE` callable); a user object without
    the attribute counts as active, as Django's `ModelBackend` reads it. A
    user whose `pk` is None (an `AUTHENTICATE` that builds `User(...)` without
    saving it) is not a caller either: its `sub` would be "None", one identity
    shared by every such user, each able to read the others' tasks. That is a
    bug in the callable, so it is logged, once per process (a client could
    otherwise flood the log)."""
    global _warned_unsaved
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    if not getattr(user, "is_active", True):
        return None
    if getattr(user, "pk", None) is None:
        if not _warned_unsaved:
            _warned_unsaved = True
            log.warning("AUTHENTICATE returned an unsaved user (no primary key), which cannot "
                        "be a caller: the request is anonymous. Return a saved user. (Logged "
                        "once per process.)")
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


def db_guard(fn):
    """A sync guard that queries the database, as a guard the server can
    run: `db_guard(lambda who: who is not None
    and who.user.groups.filter(name="editors").exists())`.
    Guards run on the event loop, where Django refuses a sync query (the
    guard raises, and so denies everyone); this runs `fn` through
    `sync_to_async`, as Django runs sync code for an async view. A guard
    that reads attributes only does not need it, and an `async def` guard
    is the other way to write one.

    `fn` returns a bool, or None for no (`who is not None and ...` gives
    None for an anonymous caller). Anything else (a QuerySet, a coroutine,
    a generator) is refused when the guard runs: it raises, so it denies,
    and the server logs it.

    It relies on Django's request handling for connection hygiene: under
    the app's view, `fn` runs on the request's own thread, whose connection
    Django closes when the request ends. On a server driven outside a Django
    view (`get_server()` or a view's `.server` mounted as a raw ASGI app),
    `fn` runs on asgiref's one shared thread and nothing closes its
    connection. The async ORM runs there too (it is `sync_to_async` with
    the same default), so an `async def` guard does not avoid it: serve the
    server through the app's view."""
    if not callable(fn) or any(pred(fn) for pred in (
            inspect.iscoroutinefunction, inspect.isasyncgenfunction, inspect.isgeneratorfunction)):
        raise TypeError("db_guard takes a sync guard: (who) -> bool; an async guard needs "
                        "no wrapper, and a generator is not a guard")
    name = f"db_guard({getattr(fn, '__name__', 'guard')})"

    def judged(who):
        out = fn(who)
        if out is None:
            return False
        if type(out) is not bool:
            if inspect.iscoroutine(out):
                out.close()                     # it will never be awaited
            kind = type(out)
            raise TypeError(f"{name} returned {kind.__module__}.{kind.__qualname__}, "
                            f"not a bool")
        return out

    async def guard(who) -> bool:
        from asgiref.sync import sync_to_async
        return await sync_to_async(judged, thread_sensitive=True)(who)

    guard.__name__ = guard.__qualname__ = name
    return guard


def permission_required(*perms):
    """Guard factory: the caller is logged in and has every permission named
    (`"app_label.codename"`), as `user.has_perms` judges it, run through
    `sync_to_async`. Not `ahas_perms`: Django's async check skips an
    authentication backend that has no `ahas_perm`, so a sync-only backend
    that refuses (raising PermissionDenied) would be passed over; and a
    custom user model may have no `ahas_perms` at all."""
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
        from asgiref.sync import sync_to_async
        return bool(await sync_to_async(user.has_perms, thread_sensitive=True)(perms))

    guard.__name__ = guard.__qualname__ = f"permission_required{perms!r}"
    return guard
