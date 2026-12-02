"""The storage an application uses is chosen by settings, in one place.

# hyper-test: unit

What was wrong
--------------
Nothing in the platform chose a storage from configuration. ``get_storage()``
/ ``set_storage()`` was a single process slot that application code filled by
hand, and nothing filled it: hyperticket kept its attachments in a
``MemoryStorage()`` it constructed at import, and forms_demo built two of its
own (one with a hard-coded ``/files/`` URL prefix). A deployment could not move
those files to disk or anywhere else without editing the service, and every
restart of hyperticket silently lost every attachment its rows still pointed
at. ``MEDIA_ROOT``/``MEDIA_URL`` were read only by a bare
``FileSystemStorage()``, which no service used.

What the fix is
---------------
``DEFAULT_FILE_STORAGE`` names the backend (``filesystem`` by default,
``memory``, or a name added with ``register_storage_backend``) and
``default_storage()`` builds it from ``MEDIA_ROOT``/``MEDIA_URL``. The backends
are an ``extensions.Registry`` (a different factory under a bound name is
refused), a built storage is kept per configuration so the same settings answer
the same object, and a name no backend is registered under is refused by name.
hyperticket and forms_demo hold ``default_storage()``; their e2e tests set
``memory`` through the environment, and ``hyper service run`` roots them in the
service's gitignored scratch directory.

What this proves
----------------
By default the storage is a ``FileSystemStorage`` rooted at ``MEDIA_ROOT`` and
serving under ``MEDIA_URL``, and it stores and reads back bytes there. With the
setting at ``memory`` it is a ``MemoryStorage``; two calls answer one store, so
what one holder saves another reads. A changed ``MEDIA_ROOT`` answers a storage
rooted at the new path. An unregistered name and a malformed one are refused by
name. A registered backend's factory receives the settings' configuration and
is used; a second factory under the same name, a coroutine factory, a malformed
name and a factory that builds no ``Storage`` are refused. (That the bundled
services run on the configured storage is proved end to end by their e2e
files, which set ``HYPER_DEFAULT_FILE_STORAGE=memory`` and upload, list,
download and delete through it.)

Measured peak RSS: well under 200 MB; every input is a few bytes.
"""

import asyncio
import tempfile
from pathlib import Path

from hyperdjango.conf import SETTING_DEFINITIONS
from hyperdjango.storage import (
    FileSystemStorage,
    MemoryStorage,
    Storage,
    StorageConfig,
    default_storage,
    register_storage_backend,
)
from hyperdjango.testkit import check, finish, override_setting, run_main


def refused(action, kind: type[Exception]) -> str:
    try:
        action()
    except kind as exc:
        return str(exc)
    return ""


async def filesystem_by_default() -> None:
    print("\n── The default backend ──")
    check(
        "DEFAULT_FILE_STORAGE is declared with the filesystem default",
        SETTING_DEFINITIONS["DEFAULT_FILE_STORAGE"].default == "filesystem",
    )
    with (
        tempfile.TemporaryDirectory() as root,
        override_setting("DEFAULT_FILE_STORAGE", "filesystem"),
        override_setting("MEDIA_ROOT", root),
        override_setting("MEDIA_URL", "/uploads/"),
    ):
        storage = default_storage()
        check(
            "it is a FileSystemStorage rooted at MEDIA_ROOT",
            isinstance(storage, FileSystemStorage)
            and storage.location == str(Path(root).resolve()),
            repr(storage),
        )
        name = await storage.save("docs/a.txt", b"on disk")
        check(
            "it writes under MEDIA_ROOT",
            (Path(root) / "docs" / "a.txt").read_bytes() == b"on disk",
        )
        check(
            "its URLs carry MEDIA_URL",
            storage.url(name) == "/uploads/docs/a.txt",
            storage.url(name),
        )
        check("the same settings answer the same storage", default_storage() is storage)
        with (
            tempfile.TemporaryDirectory() as other,
            override_setting("MEDIA_ROOT", other),
        ):
            moved = default_storage()
            check(
                "a changed MEDIA_ROOT answers a storage rooted there",
                isinstance(moved, FileSystemStorage)
                and moved.location == str(Path(other).resolve()),
            )


async def memory_by_setting() -> None:
    print("\n── The memory backend ──")
    with override_setting("DEFAULT_FILE_STORAGE", "memory"):
        first = default_storage()
        second = default_storage()
        check("the setting selects a MemoryStorage", isinstance(first, MemoryStorage))
        name = await first.save("shared.txt", b"one store")
        check(
            "two holders share one store",
            second is first and await second.open(name) == b"one store",
        )


def refusals() -> None:
    print("\n── Names that are not backends ──")
    with override_setting("DEFAULT_FILE_STORAGE", "nowhere"):
        message = refused(default_storage, ValueError)
    check(
        "an unregistered backend name is refused by name, listing the registered",
        "'nowhere'" in message and "filesystem" in message and "memory" in message,
        message,
    )
    validator = SETTING_DEFINITIONS["DEFAULT_FILE_STORAGE"].validator
    check(
        "a malformed backend name is refused when settings validate",
        "not a storage backend name"
        in refused(lambda: validator("../etc/Storage"), ValueError),
    )


class TaggedStorage(MemoryStorage):
    """A MemoryStorage that remembers the configuration it was built from."""

    def __init__(self, config: StorageConfig):
        MemoryStorage.__init__(self, base_url=config.base_url)
        self.config = config


def tagged_factory(config: StorageConfig) -> Storage:
    return TaggedStorage(config)


def other_factory(config: StorageConfig) -> Storage:
    return MemoryStorage(base_url=config.base_url)


async def async_factory(config: StorageConfig) -> Storage:
    return MemoryStorage(base_url=config.base_url)


def not_a_storage(config: StorageConfig) -> Storage:
    # Deliberately wrong: the refusal below is what this proves.
    return config  # type: ignore[return-value]


def registered_backends() -> None:
    print("\n── A registered backend ──")
    register_storage_backend("tagged_test", tagged_factory)
    with (
        override_setting("DEFAULT_FILE_STORAGE", "tagged_test"),
        override_setting("MEDIA_ROOT", "/srv/media"),
        override_setting("MEDIA_URL", "/m/"),
    ):
        built = default_storage()
    check(
        "the factory is used and receives the settings' configuration",
        isinstance(built, TaggedStorage)
        and built.config == StorageConfig(root="/srv/media", base_url="/m/"),
        repr(built),
    )
    check(
        "registering the same factory again is a no-op",
        register_storage_backend("tagged_test", tagged_factory) is tagged_factory,
    )
    check(
        "a different factory under a bound name is refused",
        "already bound"
        in refused(
            lambda: register_storage_backend("tagged_test", other_factory), ValueError
        ),
    )
    check(
        "a coroutine factory is refused",
        "coroutine"
        in refused(
            lambda: register_storage_backend("async_test", async_factory), TypeError
        ),
    )
    check(
        "a malformed backend name is refused at registration",
        "not a backend name"
        in refused(
            lambda: register_storage_backend("Bad-Name", other_factory), ValueError
        ),
    )
    register_storage_backend("broken_test", not_a_storage)
    with override_setting("DEFAULT_FILE_STORAGE", "broken_test"):
        message = refused(default_storage, TypeError)
    check(
        "a factory that builds no Storage is refused by name",
        "broken_test" in message and "not a Storage" in message,
        message,
    )


def main() -> int:
    asyncio.run(filesystem_by_default())
    asyncio.run(memory_by_setting())
    refusals()
    registered_backends()
    return finish()


if __name__ == "__main__":
    run_main(main)
