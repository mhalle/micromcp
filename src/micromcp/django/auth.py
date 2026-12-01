"""Who the caller is: the principal, the user behind it, and the guards.

The principal is JSON with the user beside it, so the server's default task
binding (which reads `sub`) works unchanged, a guard or handler in the web
process reads `who.user`, and a queued job gets `{"sub": ...}` alone."""

from __future__ import annotations

import functools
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


def _not_sync_fn(fn) -> bool:
    # An `async def` function, an async generator function, a generator
    # function, or an object whose `__call__` is one (the inspect predicates
    # miss the latter), through any functools.partial around it.
    while isinstance(fn, functools.partial):
        fn = fn.func
    call = getattr(fn, "__call__", None)  # noqa: B004
    return any(pred(f) for f in (fn, call)
               for pred in (inspect.iscoroutinefunction, inspect.isasyncgenfunction,
                            inspect.isgeneratorfunction))


def db_guard(fn):
    """A sync guard that queries the database, as a guard the server can
    run: `db_guard(lambda who: who is not None
    and who.user.groups.filter(name="editors").exists())`.
    Guards run on the event loop, where Django refuses a sync query (the
    guard raises, and so denies everyone); this runs `fn` through
    `sync_to_async`, as Django runs sync code for an async view. A guard
    that reads attributes only does not need it, and an `async def` guard
    with the async ORM is the other way to write one.

    It relies on Django's request handling for connection hygiene: under
    the app's view, `fn` runs on the request's own thread, whose connection
    Django closes when the request ends. On a server driven outside a Django
    view (`get_server()` or a view's `.server` mounted as a raw ASGI app),
    `fn` runs on asgiref's one shared thread and its connection is never
    closed: use an `async def` guard with the async ORM there."""
    if not callable(fn) or _not_sync_fn(fn):
        raise TypeError("db_guard takes a sync guard: (who) -> bool; an async guard needs "
                        "no wrapper, and a generator is not a guard")
    name = getattr(fn, "__name__", "guard")

    def judged(who):
        # Truth is taken here, on the thread: a lazy QuerySet queries when
        # asked. An awaitable or an async generator goes back as it is; it is
        # truthy, and judging it here would allow everyone.
        out = fn(who)
        if inspect.isgenerator(out):
            # Found by the fourth review (after 0.5.2): a generator was truthy
            # and allowed everyone. As an async generator below: closed, and
            # the guard raises (so denies, and the server logs it).
            out.close()
            raise TypeError(f"db_guard({name}) returned a generator, not a bool")
        return out if inspect.isawaitable(out) or inspect.isasyncgen(out) else bool(out)

    async def guard(who) -> bool:
        from asgiref.sync import sync_to_async
        out = await sync_to_async(judged, thread_sensitive=True)(who)
        if inspect.isasyncgen(out):
            # Found by the third review (after 0.5.2): an async generator
            # (a guard written `async def ...: yield`) was truthy and allowed
            # everyone. It has no answer to give: the guard raises, and so
            # denies, and the server logs it.
            await out.aclose()
            raise TypeError(f"db_guard({getattr(fn, '__name__', 'guard')}) returned an async "
                            f"generator, not a bool")
        if inspect.isawaitable(out):
            out = await sync_to_async(bool, thread_sensitive=True)(await out)
        return out

    guard.__name__ = guard.__qualname__ = f"db_guard({getattr(fn, '__name__', 'guard')})"
    return guard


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
